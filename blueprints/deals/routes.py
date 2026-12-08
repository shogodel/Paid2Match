"""Deal routes (Phase 0: Protected Deals).

Board, detail, draft-first posting, and the lifecycle actions
(fund / take / mark done / confirm / dispute / cancel), all built
on utils/deals.py. Only publicly visible deals appear on the board
— funded/held or later, never drafts, cancelled or refunded.
"""
import json
import os
import uuid
from decimal import Decimal

from flask import (
    Blueprint, abort, current_app, flash, redirect, render_template,
    request, session, url_for,
)
from flask_babel import gettext as _
from flask_login import current_user, login_required
from sqlalchemy import or_
from sqlalchemy.orm import selectinload
from werkzeug.utils import secure_filename

from extensions import db, get_or_404
from blueprints.deals.forms import (
    DealContributionForm, DealDisputeForm, DealForm, DealMessageForm,
    MAX_DEAL_PHOTOS, allowed_deal_photo,
)
from models.deal import (
    Deal, MIN_COLLECTION_TARGET_CAD, MIN_EVENT_PRICE_CAD,
    MIN_GROUP_BUY_PRICE_CAD, MIN_MILESTONE_PRICE_CAD,
    MIN_SALE_PRICE_CAD,
)
from models.deal_contribution import DealContribution
from models.deal_milestone import DealMilestone
from models.deal_photo import DealPhoto
from models.deal_dispute import DealDispute
from models.message import Message
from models.user import User
from utils import deals as deal_engine
from utils.notifications import notify
from utils.payments import stripe_enabled
from utils.slugs import parse_slug_code

deals_bp = Blueprint('deals', __name__)


#: Stored photo filenames stay well under the 255-byte filesystem
#: limit: {user_id}_{uuid8}_{original} is 46 bytes of prefix, so
#: the stored name is capped at 200 bytes total.
_MAX_STORED_PHOTO_NAME_BYTES = 200


def _truncate_bytes(text, max_bytes):
    """Truncate text to at most max_bytes of UTF-8, never splitting
    a multi-byte character."""
    encoded = text.encode('utf-8')[:max_bytes]
    return encoded.decode('utf-8', errors='ignore')


def _deal_photo_filename(user_id, original_filename):
    """The stored filename for an uploaded listing photo:
    {user_id}_{uuid8}_{original}, with the original name truncated
    (extension kept) so the stored name stays under 255 bytes —
    secure_filename does not truncate, and a 240-char original
    name used to build a 290-char stored name and fail the post
    with OSError Errno 36 (file name too long)."""
    base = secure_filename(original_filename) or 'photo'
    stem, ext = os.path.splitext(base)
    prefix = f"{user_id}_{uuid.uuid4().hex[:8]}_"
    budget = (
        _MAX_STORED_PHOTO_NAME_BYTES
        - len(prefix.encode('utf-8'))
        - len(ext.encode('utf-8'))
    )
    if budget < 1:
        budget = 1
    stem = _truncate_bytes(stem, budget)
    return f"{prefix}{stem}{ext}"


def _save_deal_photo(file, user_id):
    """Save one uploaded listing photo under the configured
    post-photo folder and return (public URL, filesystem path),
    or (None, None) when the file is missing or has an unsupported
    extension. Same storage, same serving, same extension check as
    post photos (blueprints/social/routes.py _save_post_photo) —
    the URL is served by the app's /uploads/ route (app.py)."""
    if file and file.filename and allowed_deal_photo(file.filename):
        filename = _deal_photo_filename(user_id, file.filename)
        folder = current_app.config['POST_UPLOAD_FOLDER']
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, filename)
        file.save(path)
        return f"/uploads/posts/{filename}", path
    return None, None


def _save_deal_photos(deal, files):
    """Save the uploaded listing photos as DealPhoto rows, in
    upload order (position 0, 1, ... — the board card is
    photos[0]). At most MAX_DEAL_PHOTOS are saved, even if the
    form check was bypassed. Returns (saved, saved_paths).
    Raises on a save failure — and removes any files already
    written in this call first, so a partial failure never
    orphans a file on disk with no DB row. Does not commit."""
    saved = 0
    saved_paths = []
    try:
        for file in list(files or [])[:MAX_DEAL_PHOTOS]:
            url, path = _save_deal_photo(file, deal.poster_id)
            if url:
                db.session.add(DealPhoto(
                    deal_id=deal.id, photo_url=url, position=saved))
                saved_paths.append(path)
                saved += 1
    except Exception:
        for path in saved_paths:
            try:
                os.remove(path)
            except OSError:
                pass
        raise
    return saved, saved_paths


def _remove_deal_photo_files(deal):
    """Delete the on-disk files behind a deal's photos (used when
    a deal row that already saved photos is removed again)."""
    folder = current_app.config.get('POST_UPLOAD_FOLDER')
    if not folder:
        return
    for photo in list(deal.photos or []):
        name = (photo.photo_url or '').rsplit('/', 1)[-1]
        if not name:
            continue
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            pass

#: Fields carried through the sign-in round-trip when an anonymous
#: visitor drafts a deal (draft-first posting, like /needs/post).
#: Plain strings only, so the draft fits in the signed-cookie
#: session. Milestone jobs carry their step list too — titles +
#: amounts survive the draft.
_DEAL_DRAFT_FIELDS = (
    'kind', 'category', 'title', 'description', 'price',
    'referral_reward', 'currency', 'location', 'pickup_location',
    'event_date', 'event_time', 'deadline', 'max_participants',
    'milestone_title_1', 'milestone_amount_1',
    'milestone_title_2', 'milestone_amount_2',
    'milestone_title_3', 'milestone_amount_3',
    'milestone_title_4', 'milestone_amount_4',
    'milestone_title_5', 'milestone_amount_5',
)

#: Session key carrying a gig referral from a share link
#: (?ref=<signed token>) across sign-in — the same stash pattern
#: as the ?g= group code (see auth/routes.py). A dict so the ref
#: is scoped to one deal: {'deal_id': ..., 'token': ...}. The
#: SIGNED token is stored, never a raw user id — a raw id in
#: ?ref= is forgeable, so it is rejected outright.
_DEAL_REF_SESSION_KEY = 'deal_ref'

#: Cookie ceiling, same as the need draft (see bounties/routes.py).
_DEAL_DRAFT_MAX_BYTES = 3200


def _deal_draft_from_form(form):
    """Snapshot the submitted deal form as plain strings for the
    session. Returns (draft, trimmed)."""
    draft = {}
    for name in _DEAL_DRAFT_FIELDS:
        value = getattr(form, name).data
        if value is None:
            draft[name] = ''
        elif hasattr(value, 'isoformat'):
            draft[name] = value.isoformat()
        else:
            draft[name] = str(value)
    trimmed = False
    if len(json.dumps(draft)) > _DEAL_DRAFT_MAX_BYTES:
        draft['description'] = draft.get('description', '')[:2000]
        trimmed = True
    if len(json.dumps(draft)) > _DEAL_DRAFT_MAX_BYTES:
        draft['description'] = draft.get('description', '')[:500]
        trimmed = True
    return draft, trimmed


def _apply_deal_draft(form, draft):
    """Pre-fill a blank deal form from a session draft."""
    from datetime import date, time
    from decimal import Decimal, InvalidOperation
    for name, value in draft.items():
        if value in ('', None):
            continue
        field = getattr(form, name, None)
        if field is None:
            continue
        if name in ('deadline', 'event_date'):
            try:
                field.data = date.fromisoformat(value)
            except ValueError:
                pass
        elif name == 'event_time':
            try:
                field.data = time.fromisoformat(value)
            except ValueError:
                pass
        elif name in ('price', 'referral_reward') or name.startswith(
                'milestone_amount_'):
            try:
                field.data = Decimal(value)
            except InvalidOperation:
                pass
        elif name == 'max_participants':
            try:
                field.data = int(value)
            except ValueError:
                pass
        else:
            field.data = value


def _verified_deal_ref(deal):
    """(token, referrer_id) for this take from the most direct
    verified source first: the ?ref= query string, the take
    form's hidden field, then the session stash (a visitor who
    followed a share link and signed in afterwards). Only a stash
    scoped to THIS deal counts — a ref for another deal never
    leaks across. A raw user id fails the signature check and is
    ignored; a stale/poisoned stash is dropped on the spot so it
    can never block a later take. Returns (None, None) when no
    verified ref exists."""
    for source in (request.args.get('ref'), request.form.get('ref')):
        token = (source or '').strip()
        if not token:
            continue
        referrer_id = deal_engine.verify_deal_referral_token(token, deal)
        if referrer_id is not None:
            return token, referrer_id
    stashed = session.get(_DEAL_REF_SESSION_KEY) or {}
    if stashed.get('deal_id') == deal.id:
        token = (stashed.get('token') or '').strip()
        if token:
            referrer_id = deal_engine.verify_deal_referral_token(
                token, deal)
            if referrer_id is not None:
                return token, referrer_id
        # Stale/poisoned stash (bad signature, wrong deal, or a
        # pre-signing {'referrer_id': ...} entry) — drop it.
        session.pop(_DEAL_REF_SESSION_KEY, None)
    return None, None


def _stash_deal_referrer(deal):
    """Stash a signed ?ref=<token> from a gig share link in the
    session so it survives the sign-in round-trip (like the ?g=
    group code). Only a token that verifies for THIS deal is
    stashed — a bogus or raw-id ref is ignored outright. The
    take route validates it again (poster / taker /
    already-attached checks live in the engine)."""
    token = (request.args.get('ref') or '').strip()
    if not token:
        return
    if deal_engine.verify_deal_referral_token(token, deal) is None:
        return
    session[_DEAL_REF_SESSION_KEY] = {
        'deal_id': deal.id, 'token': token,
    }


def _resolve_take_referrer(deal):
    """The referrer id for this take, from the most direct
    verified source first (see _verified_deal_ref)."""
    _token, referrer_id = _verified_deal_ref(deal)
    return referrer_id


def _clear_deal_referrer(deal):
    """Drop the session stash for this deal (after a successful
    take — the referrer is on the deal now)."""
    stashed = session.get(_DEAL_REF_SESSION_KEY) or {}
    if stashed.get('deal_id') == deal.id:
        session.pop(_DEAL_REF_SESSION_KEY, None)


def _resolve_deal(slug_code):
    """Look up a deal by '<slug>-<shortcode>' (or a bare UUID).
    Returns (deal, stale)."""
    import uuid
    deal = None
    stale = False
    try:
        uuid.UUID(slug_code)
        is_uuid = True
    except ValueError:
        is_uuid = False
    if is_uuid:
        deal = db.session.get(Deal, slug_code)
        if deal is not None:
            stale = True
    else:
        slug_part, shortcode = parse_slug_code(slug_code)
        if shortcode:
            deal = Deal.query.filter_by(shortcode=shortcode).first()
            if deal is not None and slug_part != deal.slug:
                stale = True
    return deal, stale


@deals_bp.route('/')
def board():
    """GET /deals — public deal board with filters. Only publicly
    visible deals (funded/held or later, never drafts/cancelled/
    refunded)."""
    page = max(1, request.args.get('page', 1, type=int))
    per_page = 12
    query = Deal.query.filter(Deal.publicly_visible_filter())

    kind = request.args.get('kind')
    if kind:
        query = query.filter_by(kind=kind)
    category = request.args.get('category')
    if category:
        query = query.filter_by(category=category)
    place = request.args.get('place')
    if place:
        query = query.filter(or_(
            Deal.location.ilike(f'%{place}%'),
            Deal.pickup_location.ilike(f'%{place}%'),
        ))
    min_price = request.args.get('min_price', type=float)
    if min_price is not None:
        query = query.filter(Deal.price >= min_price)
    max_price = request.args.get('max_price', type=float)
    if max_price is not None:
        query = query.filter(Deal.price <= max_price)
    search_q = (request.args.get('q') or '').strip()
    if search_q:
        query = query.filter(or_(
            Deal.title.ilike(f'%{search_q}%'),
            Deal.description.ilike(f'%{search_q}%'),
        ))

    deals = query.order_by(Deal.created_at.desc()).options(
        selectinload(Deal.photos))
    pagination = deals.paginate(
        page=page, per_page=per_page, error_out=False)
    # Pooled deals on this page: how many participants have paid
    # in (one cheap count per pooled-deal card, not per deal on
    # the whole board) — and, for collections, how much has been
    # raised so far (the progress bar is raised vs the target).
    participant_counts = {}
    raised_totals = {}
    for item in pagination.items:
        if item.kind in ('group_buy', 'event', 'collection'):
            participant_counts[item.id] = DealContribution.query.filter_by(
                deal_id=item.id, status='held').count()
        if item.kind == 'collection':
            raised_totals[item.id] = sum(
                (Decimal(str(c.amount)) for c in
                 DealContribution.query.filter_by(
                     deal_id=item.id, status='held').all()),
                Decimal('0'))
    return render_template(
        'deals/board.html', deals=pagination.items, pagination=pagination,
        kind=kind, category=category, place=place,
        min_price=min_price, max_price=max_price, search_q=search_q,
        kinds=Deal.VALID_KINDS, kind_labels=Deal.KIND_LABELS,
        categories=Deal.CATEGORIES,
        participant_counts=participant_counts,
        raised_totals=raised_totals,
    )


@deals_bp.route('/<slug_code>')
def detail(slug_code):
    """GET /deals/<slug>-<shortcode> — deal detail: protection
    explainer, status timeline, deal thread, role-based actions."""
    deal, stale = _resolve_deal(slug_code)
    if deal is None:
        abort(404)
    if stale:
        return redirect(url_for('deals.detail', slug_code=deal.url_slug), 301)
    # A share link (?ref=<signed token>) stashes the referrer in
    # the session so it survives sign-in — the take route reads it.
    _stash_deal_referrer(deal)
    # Draft / cancelled / refunded deals are not publicly visible:
    # only the two sides, the referrer and a site admin may open
    # them by URL — everyone else gets a 404.
    is_participant = (
        current_user.is_authenticated and (
            current_user.id in (
                deal.poster_id, deal.fulfiller_id, deal.referrer_id)
            or getattr(current_user, 'role', None) == 'admin'
        )
    )
    if (not is_participant and deal.kind in (
            'group_buy', 'event', 'collection')
            and current_user.is_authenticated):
        # A participant may open a cancelled/refunded pooled deal
        # by URL, like the two sides of any other deal.
        is_participant = DealContribution.query.filter_by(
            deal_id=deal.id,
            contributor_id=current_user.id).first() is not None
    if not deal.is_publicly_visible and not is_participant:
        abort(404)
    thread = Message.query.filter_by(deal_id=deal.id).order_by(
        Message.created_at.asc()).all()
    dispute_form = DealDisputeForm()
    message_form = DealMessageForm()
    open_dispute = DealDispute.query.filter_by(
        deal_id=deal.id
    ).filter(DealDispute.status.in_(['open', 'under_review'])).first()
    split = None
    referral_split = None
    if deal.price and deal.kind != 'collection':
        # A collection's price is its TARGET, not a per-share
        # amount — the per-ticket / per-share split card would
        # misread it, so collections show no split card (the
        # per-contribution split is the group-buy math, explained
        # in the protection alert instead).
        if deal.kind == 'referral':
            # The price IS the reward: referrer / admin / platform.
            referral_split = deal_engine.compute_deal_referral_split(
                deal, deal.price)
        else:
            split = deal_engine.compute_deal_split(deal.price)
    can_resolve = (
        open_dispute is not None
        and current_user.is_authenticated
        and deal_engine.can_resolve_deal_dispute(deal, current_user)
    )
    # Phase 1 share link: a logged-in visitor (not the poster) can
    # share a held gig that carries a referral reward — whoever
    # takes the gig through their link earns the reward.
    share_link = None
    if (deal.kind == 'gig' and deal.referral_reward
            and deal.status == 'held'
            and current_user.is_authenticated
            and current_user.id != deal.poster_id):
        share_link = url_for(
            'deals.detail', slug_code=deal.url_slug,
            ref=deal_engine.deal_referral_token(deal, current_user.id),
            _external=True)
    # The referrer this visitor arrived through (?ref= or the
    # session stash), for the reward-terms line — only while the
    # deal is still untaken and unattached. The take form carries
    # the signed token (pending_ref_token), never a raw user id.
    pending_referrer = None
    pending_ref_token = None
    if (deal.kind == 'gig' and deal.referral_reward
            and deal.referrer_id is None and deal.fulfiller_id is None):
        pending_ref_token, pending_ref_id = _verified_deal_ref(deal)
        if pending_ref_id:
            pending_referrer = db.session.get(User, pending_ref_id)
            if pending_referrer is not None and pending_referrer.id in (
                    deal.poster_id,
                    current_user.id if current_user.is_authenticated else None):
                pending_referrer = None
                pending_ref_token = None
    # Handoff controls: for a sale only the seller (poster) marks
    # "Handed over" — the buyer marking it makes no sense — and the
    # Confirm button shows to the side that has not confirmed yet
    # (the seller's confirmation is set by marking handed over, so
    # normally only the buyer sees it; after a dismissed dispute
    # resets both flags the seller sees it too). Gigs keep the old
    # rule: both sides see both buttons. Deposits split by role:
    # only the PROVIDER (fulfiller) marks the service done — or
    # marks the buyer a no-show — while the buyer confirms (or
    # disputes); the buyer never marks a deposit done.
    show_mark_done = (
        deal.status == 'active'
        and current_user.is_authenticated
        and current_user.id in (deal.poster_id, deal.fulfiller_id)
        and deal.kind not in ('group_buy', 'milestone', 'event',
                              'collection')
        and (deal.kind != 'sale'
             or current_user.id == deal.poster_id)
        and (deal.kind != 'deposit'
             or current_user.id == deal.fulfiller_id)
    )
    show_buyer_no_show = (
        deal.kind == 'deposit'
        and deal.status == 'active'
        and current_user.is_authenticated
        and current_user.id == deal.fulfiller_id
    )
    show_confirm = (
        deal.status == 'awaiting_confirmation'
        and current_user.is_authenticated
        and current_user.id in (deal.poster_id, deal.fulfiller_id)
        and deal.kind not in ('group_buy', 'milestone', 'event',
                              'collection')
        and (deal.kind != 'sale'
             or (current_user.id == deal.fulfiller_id
                 and not deal.buyer_confirmed)
             or (current_user.id == deal.poster_id
                 and not deal.seller_confirmed))
    )
    # Pooled deals (Phase 4 group buys, Phase 6 events and
    # collections): the participants, the caller's own share, and
    # the role-based actions (Join / Contribute / Pay your share /
    # Mark delivered / Mark event happened / Close collection).
    # The organizer never joins; a participant joins once;
    # joining closes once the buy is delivered, the event has
    # happened, or the collection has closed. A participant
    # disputes their own held share (not the deal), so the
    # dispute button is per-participant, not deal-wide.
    contributions = []
    user_contribution = None
    held_count = 0
    joined_count = 0
    pending_count = 0
    show_leave = False
    total_collected = Decimal('0')
    progress_pct = 0
    can_join = False
    window_closed = False
    show_mark_delivered = False
    show_mark_happened = False
    show_close_collection = False
    show_dispute = False
    open_disputes = []
    can_resolve_by_dispute = {}
    contribution_form = DealContributionForm()
    if deal.kind in ('group_buy', 'event', 'collection'):
        contributions = DealContribution.query.filter_by(
            deal_id=deal.id).order_by(
            DealContribution.created_at).all()
        held = [c for c in contributions if c.status == 'held']
        held_count = len(held)
        # The headline count is paid-in (held) participants — the
        # same number the board shows — with pending (joined but
        # unpaid) joins counted separately below, not folded in.
        joined_count = held_count
        pending_count = len([
            c for c in contributions if c.status == 'pending'])
        total_collected = sum(
            (Decimal(str(c.amount)) for c in held), Decimal('0'))
        if deal.kind == 'collection' and deal.price:
            # Raised vs the target, as a whole percent, capped at
            # 100% — a collection can over-raise, but the number
            # must match the bar (which the template caps).
            progress_pct = min(100, int(
                total_collected / Decimal(str(deal.price)) * 100))
        open_disputes = DealDispute.query.filter_by(
            deal_id=deal.id).filter(DealDispute.status.in_(
                ['open', 'under_review'])).all()
        # A pooled deal can carry several open share disputes at
        # once, each resolved by its own arbiter — resolve rights
        # are per dispute, not deal-wide.
        if current_user.is_authenticated:
            can_resolve_by_dispute = {
                d.id: deal_engine.can_resolve_deal_dispute(
                    deal, current_user)
                for d in open_disputes
            }
        if current_user.is_authenticated:
            user_contribution = next(
                (c for c in contributions
                 if c.contributor_id == current_user.id
                 and c.status in ('pending', 'held')),
                None)
            # The contribution window closes before the sweep
            # runs (an event whose date passed, a collection past
            # its deadline): the Join / Contribute button must go
            # away at once — the engine already refuses the join,
            # but showing the button invites a click that can only
            # fail. Group buys have no window.
            window_closed = deal_engine.contribution_window_closed(deal)
            can_join = (
                deal.status in ('held', 'active')
                and not window_closed
                and current_user.id != deal.poster_id
                and getattr(current_user, 'is_active', True)
                and user_contribution is None
                and (deal.max_participants is None
                     # The cap counts pending joins too (an unpaid
                     # join holds its slot until it is paid, left
                     # or cancelled) — only the headline display
                     # count is held-only.
                     or held_count + pending_count
                     < deal.max_participants)
            )
            # A participant who joined but has not paid yet can
            # leave, freeing their cap slot for someone else.
            show_leave = (
                user_contribution is not None
                and user_contribution.status == 'pending'
                and deal.status in ('held', 'active')
            )
            user_open_dispute = next(
                (d for d in open_disputes
                 if user_contribution is not None
                 and d.contribution_id == user_contribution.id),
                None)
            show_dispute = (
                deal.status in ('active', 'awaiting_confirmation')
                and user_contribution is not None
                and user_contribution.status == 'held'
                and user_open_dispute is None
            )
        show_mark_delivered = (
            deal.kind == 'group_buy'
            and deal.status == 'active'
            and current_user.is_authenticated
            and current_user.id == deal.poster_id
            and held_count > 0
        )
        # The organizer marks the event as happened once the
        # event datetime has passed (the engine gates on it too);
        # the button only shows while the event is still in
        # progress with tickets held.
        show_mark_happened = (
            deal.kind == 'event'
            and deal.status == 'active'
            and current_user.is_authenticated
            and current_user.id == deal.poster_id
            and held_count > 0
        )
        # The organizer closes a collection early; the deadline
        # sweep closes it the same way when the date passes.
        show_close_collection = (
            deal.kind == 'collection'
            and deal.status == 'active'
            and current_user.is_authenticated
            and current_user.id == deal.poster_id
            and held_count > 0
        )
    else:
        # Every other kind: the dispute button shows to the two
        # sides while the deal is in progress and no dispute is
        # open (the old inline template condition, moved here so
        # the group-buy rule above can differ).
        show_dispute = (
            deal.status in ('active', 'awaiting_confirmation')
            and current_user.is_authenticated
            and current_user.id in (deal.poster_id, deal.fulfiller_id)
            and not open_dispute
        )
    # Milestone jobs (Phase 5): the step checklist, the current
    # step, and how much has released so far. Steps are strictly
    # sequential — only the current step has action buttons: the
    # provider marks it done, the poster confirms it once it is
    # awaiting confirmation. The deal itself stays 'active' while
    # steps remain; the gig-style mark-done/confirm buttons never
    # show for milestone jobs (see show_mark_done/show_confirm).
    milestones = []
    current_step = None
    current_step_number = 0
    released_count = 0
    released_total = Decimal('0')
    show_mark_step_done = False
    show_confirm_step = False
    show_fund_step = False
    if deal.kind == 'milestone':
        milestones = DealMilestone.query.filter_by(
            deal_id=deal.id).order_by(
            DealMilestone.sort_order,
            DealMilestone.created_at).all()
        current_step = deal_engine.current_milestone(deal)
        released_total = deal_engine.milestone_released_total(deal)
        released_count = len([
            m for m in milestones if m.status == 'released'])
        current_step_number = (
            released_count + 1 if current_step is not None
            else len(milestones))
        if current_user.is_authenticated and current_step is not None:
            show_mark_step_done = (
                deal.status == 'active'
                and current_user.id == deal.fulfiller_id
                and current_step.status == 'pending'
            )
            show_confirm_step = (
                deal.status == 'active'
                and current_user.id == deal.poster_id
                and current_step.status == 'awaiting_confirmation'
            )
            # One hold per step: the poster funds the current
            # step while it is awaiting funding — only that step,
            # only the poster, only while the deal is active.
            show_fund_step = (
                deal.status == 'active'
                and current_user.id == deal.poster_id
                and current_step.status == 'awaiting_funding'
            )
    return render_template(
        'deals/detail.html', deal=deal, thread=thread,
        dispute_form=dispute_form, message_form=message_form,
        open_dispute=open_dispute, split=split,
        referral_split=referral_split, can_resolve=can_resolve,
        share_link=share_link, pending_referrer=pending_referrer,
        pending_ref_token=pending_ref_token,
        show_mark_done=show_mark_done, show_confirm=show_confirm,
        show_buyer_no_show=show_buyer_no_show,
        contributions=contributions,
        user_contribution=user_contribution,
        held_count=held_count, total_collected=total_collected,
        joined_count=joined_count, pending_count=pending_count,
        progress_pct=progress_pct,
        show_leave=show_leave,
        can_join=can_join, window_closed=window_closed,
        show_mark_delivered=show_mark_delivered,
        show_mark_happened=show_mark_happened,
        show_close_collection=show_close_collection,
        contribution_form=contribution_form,
        show_dispute=show_dispute, open_disputes=open_disputes,
        can_resolve_by_dispute=can_resolve_by_dispute,
        milestones=milestones, current_step=current_step,
        current_step_number=current_step_number,
        released_count=released_count,
        released_total=released_total,
        show_mark_step_done=show_mark_step_done,
        show_confirm_step=show_confirm_step,
        show_fund_step=show_fund_step,
    )


@deals_bp.route('/post', methods=['GET', 'POST'])
def post():
    """GET/POST /deals/post — draft-first posting, exactly like
    /needs/post: an anonymous visitor fills the form, submits, signs
    in, and the draft is restored. A signed-in poster creates the
    draft deal; a paid deal then goes to fund it, a free deal goes
    live at once. Referral, gig, sale, deposit and group_buy kinds
    are offered (sale since Phase 2 — pickup only; deposit since
    Phase 3 — a booking deposit, gig-shaped flow; group_buy since
    Phase 4 — a pooled purchase, pickup only; milestone since
    Phase 5 — a job paid in steps, one hold per step (each step
    funds its own hold when it becomes current) — posting
    DISABLED until the money-movement redesign is audited and
    re-audited green; event and collection since Phase 6 — a
    ticketed event and a pooled collection, both paid per
    contribution). A sale lists at once ('held'): the seller never funds it, the buyer pays when
    they buy. A group buy lists at once too: the organizer never
    funds it, the participants pay when they join. Events and
    collections are the same: the organizer never funds them. A
    milestone job lists at once too: the poster never funds the
    whole job, each step funds its own hold when it becomes
    current.
    """
    form = DealForm()
    if (current_user.is_authenticated
            and request.args.get('draft') == '1'):
        draft = session.pop('deal_draft', None)
        if draft:
            _apply_deal_draft(form, draft)
            flash(_('You are signed in — review your deal and publish it.'),
                  'success')
    elif request.method == 'GET':
        # /deals/post?kind=gig preselects the gig form (the gig
        # fields — service date, place — are labelled for gigs).
        # Milestone jobs are preselectable while posting them
        # is enabled (see utils.deals.MILESTONE_POSTING_ENABLED
        # — the flag is the kill-switch).
        kind_q = (request.args.get('kind') or '').strip()
        if kind_q in Deal.POSTABLE_KINDS and (
                kind_q != 'milestone'
                or deal_engine.MILESTONE_POSTING_ENABLED):
            form.kind.data = kind_q
    # The price / date labels adapt to the kind: a collection's
    # price is its TARGET amount and its date is its DEADLINE;
    # an event's price is its TICKET price and its date is the
    # EVENT date. (The kind is known by now — from the query
    # string, the restored draft, or the submitted POST.)
    if form.kind.data == 'collection':
        form.price.label.text = _('Target amount (CAD)')
        form.event_date.label.text = _('Collection deadline')
    elif form.kind.data == 'event':
        form.price.label.text = _('Ticket price (CAD)')
        form.event_date.label.text = _('Event date')
    elif form.kind.data == 'deposit':
        form.event_date.label.text = _('Booking date')

    post_group = (
        current_user.referred_by_group
        if current_user.is_authenticated else None
    )
    group_referrer_share = (
        post_group.referrer_share_pct if post_group is not None else None
    )

    if (request.method == 'POST' and form.kind.data == 'milestone'
            and not deal_engine.MILESTONE_POSTING_ENABLED):
        # Defense in depth behind the form (which no longer offers
        # 'milestone' as a choice while the flag is off): a forged
        # POST naming the kind is refused with a plain message
        # instead of creating the row.
        flash(_('Milestone jobs are paused while we rebuild how '
                'their payments move — please check back soon.'),
              'danger')
        return render_template(
            'deals/post.html', form=form,
            group_referrer_share=group_referrer_share)
    if request.method == 'POST' and form.validate_on_submit():
        if not current_user.is_authenticated:
            draft, trimmed = _deal_draft_from_form(form)
            session['deal_draft'] = draft
            if trimmed:
                flash(_('Sign in to publish your deal — your draft was '
                        'shortened to fit, you can expand it after signing in.'),
                      'warning')
            else:
                flash(_('Sign in to publish your deal — what you wrote is kept.'),
                      'info')
            if form.kind.data == 'sale':
                # Photos cannot ride in the session draft — the
                # seller adds them again after signing in.
                flash(_('Your photos were not kept — add them again after signing in.'),
                      'warning')
            return redirect(url_for('auth.login',
                                    next=url_for('deals.post', draft=1)))
        kind = form.kind.data
        category = (form.category.data or '').strip() or None
        if category and category not in Deal.CATEGORIES.get(kind, {}):
            flash(_('That category does not belong to the chosen kind.'), 'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        price = form.price.data or None
        referral_reward = form.referral_reward.data or None
        if kind == 'sale' and (not price or price < MIN_SALE_PRICE_CAD):
            # Defense in depth behind the form check: a sale with
            # no price (or under $5) has no payment to hold and
            # therefore no Buy flow — never create the row.
            flash(_('A sale needs a price of at least $%(floor)s.',
                    floor=MIN_SALE_PRICE_CAD), 'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        if ((not price or price <= 0) and referral_reward
                and referral_reward > 0):
            # Defense in depth behind the form check (the form
            # rejects a reward on a free deal first): a free deal
            # funds no Checkout hold, so a reward on it would
            # promise money that never exists — never create the
            # row in the first place.
            flash(_('A referral reward needs a paid deal — a free '
                    'deal cannot carry a referral reward.'), 'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        if kind == 'group_buy' and (not price or price < MIN_GROUP_BUY_PRICE_CAD):
            # Defense in depth behind the form check: a group buy
            # with no share (or under $5) has no payment to hold
            # and therefore no join flow — never create the row.
            flash(_('A group buy needs a per-person share of at '
                    'least $%(floor)s.',
                    floor=MIN_GROUP_BUY_PRICE_CAD), 'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        if kind == 'event' and (not price or price < MIN_EVENT_PRICE_CAD):
            # Defense in depth behind the form check: an event
            # with no ticket price (or under $5) has no payment
            # to hold and therefore no join flow — never create
            # the row.
            flash(_('An event needs a ticket price of at least '
                    '$%(floor)s.',
                    floor=MIN_EVENT_PRICE_CAD), 'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        if kind == 'collection' and (
                not price or price < MIN_COLLECTION_TARGET_CAD):
            # Defense in depth behind the form check: a collection
            # with no target (or under $20) is not a collection —
            # never create the row.
            flash(_('A collection needs a target amount of at '
                    'least $%(floor)s.',
                    floor=MIN_COLLECTION_TARGET_CAD), 'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        if kind == 'event' and not form.event_date.data:
            # Defense in depth behind the form check: an event
            # without a date cannot be marked as happened.
            flash(_('An event needs a date — pick the day it happens.'),
                  'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        if kind == 'collection' and not form.event_date.data:
            # Defense in depth behind the form check: a collection
            # without a deadline never closes.
            flash(_('A collection needs a deadline — pick the day it closes.'),
                  'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        if kind == 'milestone' and (not price or price < MIN_MILESTONE_PRICE_CAD):
            # Defense in depth behind the form check: a milestone
            # job with no total (or under $20) has no hold to
            # split — never create the row.
            flash(_('A milestone job needs a total price of at '
                    'least $%(floor)s.',
                    floor=MIN_MILESTONE_PRICE_CAD), 'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        if kind == 'milestone':
            # Defense in depth behind the form check: the steps
            # must add up to the total exactly — a mismatch is
            # refused, never silently adjusted.
            try:
                deal_engine.validate_milestone_set(
                    price, form.milestone_steps())
            except ValueError as exc:
                flash(str(exc), 'danger')
                return render_template(
                    'deals/post.html', form=form,
                    group_referrer_share=group_referrer_share)
        deal = Deal(
            kind=kind,
            poster_id=current_user.id,
            group_id=current_user.referred_by_group_id,
            referrer_share_pct=group_referrer_share,
            title=form.title.data,
            description=form.description.data,
            category=category,
            price=price,
            currency=form.currency.data or 'CAD',
            referral_reward=referral_reward,
            location=form.location.data or None,
            pickup_location=form.pickup_location.data or None,
            event_date=form.event_date.data or None,
            event_time=form.event_time.data or None,
            deadline=form.deadline.data or None,
            max_participants=form.max_participants.data or None,
            # A sale lists at once: the seller never funds it —
            # the buyer pays when they buy — so it goes straight
            # to 'held' (visible on the board, payment unsecured)
            # instead of sitting in 'draft' waiting for a fund
            # step that will never come. A group buy is the same:
            # the organizer never funds it, the participants pay
            # when they join. Events and collections are the same:
            # the organizer never funds them, the attendees /
            # contributors pay after posting. A milestone job is
            # the same: the poster never funds the whole job —
            # each step funds its own hold when it becomes
            # current — so it lists at once too.
            status='held' if kind in (
                'sale', 'group_buy', 'event', 'collection',
                'milestone') else 'draft',
            payment_status='unsecured',
        )
        db.session.add(deal)
        try:
            # Flush (not commit) so the id exists for the
            # DealPhoto rows, then save the photos BEFORE the
            # first commit: a save failure must never leave a
            # live photo-less listing behind, and a partial
            # failure must not orphan files on disk. Photos are
            # saved for every kind, not just sales (the
            # >=1-photo requirement stays sale-only).
            db.session.flush()
            if deal.kind == 'milestone':
                # The steps were validated by the form and the
                # backstop above — store them now, in order.
                for order, (title, amount) in enumerate(
                        form.milestone_steps()):
                    db.session.add(DealMilestone(
                        deal_id=deal.id, title=title, amount=amount,
                        sort_order=order))
            saved, _saved_paths = _save_deal_photos(
                deal, form.photos.data)
        except Exception:
            db.session.rollback()
            flash(_('Your photos could not be saved — please try posting again.'),
                  'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        if deal.kind == 'sale' and saved == 0:
            # The form requires a photo, so this means the upload
            # itself produced nothing usable — a photo-less
            # listing is a scam vector, so do not leave it live.
            db.session.rollback()
            flash(_('Your photos could not be saved — please try posting again.'),
                  'danger')
            return render_template(
                'deals/post.html', form=form,
                group_referrer_share=group_referrer_share)
        db.session.commit()
        deal_engine.notify_deal_change(
            deal, 'created', f'Deal posted: "{deal.title}"',
            'A new deal was posted.',
            actor_id=current_user.id,
        )
        db.session.commit()
        if deal.kind == 'sale':
            flash(_('Listing posted!'), 'success')
            return redirect(url_for('deals.detail', slug_code=deal.url_slug))
        if deal.kind == 'group_buy':
            # Like a sale, a group buy lists at once: the organizer
            # never funds it — the participants pay when they join
            # — so there is no fund step to redirect to.
            flash(_('Group buy posted!'), 'success')
            return redirect(url_for('deals.detail', slug_code=deal.url_slug))
        if deal.kind == 'event':
            # Like a group buy, an event lists at once: the
            # organizer never funds it — the attendees pay when
            # they join.
            flash(_('Event posted!'), 'success')
            return redirect(url_for('deals.detail', slug_code=deal.url_slug))
        if deal.kind == 'collection':
            # Like a group buy, a collection lists at once: the
            # organizer never funds it — the contributors pay
            # when they contribute.
            flash(_('Collection posted!'), 'success')
            return redirect(url_for('deals.detail', slug_code=deal.url_slug))
        if deal.kind == 'milestone':
            # Like a sale, a milestone job lists at once: the
            # poster never funds the whole job — each step funds
            # its own hold when it becomes current — so there is
            # no fund step to redirect to.
            flash(_('Milestone job posted!'), 'success')
            return redirect(url_for('deals.detail', slug_code=deal.url_slug))
        if deal.is_free:
            try:
                deal_engine.fund_deal(deal, None, None)
            except ValueError as exc:
                # Backstop (same as the fund route): a deal kind
                # with no referrer flow carrying an attached
                # referral reward cannot be funded. The deal was
                # already committed above, and an unfunded
                # rewarded deal must not persist — remove it
                # entirely instead of leaving it live as 'held',
                # including its photo files.
                _remove_deal_photo_files(deal)
                db.session.delete(deal)
                db.session.commit()
                flash(str(exc), 'danger')
                return redirect(url_for('deals.post'))
            db.session.commit()
            flash(_('Deal posted!'), 'success')
            return redirect(url_for('deals.detail', slug_code=deal.url_slug))
        flash(_('Deal created! Secure the payment to publish it.'), 'success')
        return redirect(url_for('deals.fund', id=deal.id))
    return render_template(
        'deals/post.html', form=form,
        group_referrer_share=group_referrer_share)


@deals_bp.route('/<id>/fund')
@login_required
def fund(id):
    """GET /deals/<id>/fund — create the escrow Checkout session
    for a paid deal (manual capture = hold). Who funds depends on
    the kind: the poster funds a gig/referral draft (the old flow,
    unchanged); the BUYER funds a sale — Buy IS the fund action,
    the seller never pays for their own listing, and the poster
    funding their own sale is refused. The Checkout metadata then
    carries buyer_id, so the webhook can set the buyer as
    fulfiller when the payment lands. A buyer who abandons
    checkout leaves nothing behind: no fulfiller is set and the
    listing stays open."""
    deal = get_or_404(Deal, id)
    if deal.kind == 'milestone':
        # One hold per step: a milestone job never funds at the
        # deal level — each step funds its own hold from its page
        # (see fund_milestone_step). The engine refuses too
        # (fund_deal backstop).
        flash(_('Milestone jobs fund one step at a time — fund the '
                'current step from its page.'), 'info')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if deal.kind in ('group_buy', 'event', 'collection'):
        # A pooled deal is never funded at the deal level: the
        # organizer is the seller side and never pays in — each
        # participant funds their own share through the Join /
        # Contribute button instead (see fund_contribution).
        _funded_by = {
            'group_buy': _(
                'Group buys are funded by the participants — use '
                'the Join button.'),
            'event': _(
                'Events are funded by the attendees — use the Join '
                'button.'),
            'collection': _(
                'Collections are funded by the contributors — use '
                'the Contribute button.'),
        }
        flash(_funded_by.get(deal.kind, _funded_by['group_buy']), 'info')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if deal.kind == 'sale':
        if deal.poster_id == current_user.id:
            flash(_('You cannot buy your own listing.'), 'danger')
            return redirect(url_for('deals.detail', slug_code=deal.url_slug))
        if deal.status != 'held':
            flash(_('This listing is no longer available.'), 'danger')
            return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    else:
        if deal.poster_id != current_user.id:
            flash(_('Access denied'), 'danger')
            return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if deal.payment_status == 'secured':
        flash(_('Payment already secured'), 'info')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if deal.is_free:
        flash(_('This deal is free — no payment needed'), 'info')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if not stripe_enabled():
        flash(_('Payments are currently unavailable — this deal cannot be secured right now.'), 'warning')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    base_url = request.host_url.rstrip('/')
    success_url = f'{base_url}{url_for("deals.detail", slug_code=deal.url_slug)}?paid=1'
    cancel_url = f'{base_url}{url_for("deals.detail", slug_code=deal.url_slug)}'
    try:
        checkout_url = deal_engine.fund_deal(
            deal, success_url, cancel_url,
            funder_id=current_user.id if deal.kind == 'sale' else None)
    except ValueError as exc:
        # Backstop: a deal kind with no referrer flow carrying an
        # attached referral reward cannot be funded.
        flash(str(exc), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if not checkout_url:
        flash(_('Could not start the payment — please try again.'), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    return redirect(checkout_url)


@deals_bp.route('/milestones/<milestone_id>/fund')
@login_required
def fund_milestone_step(milestone_id):
    """GET /deals/milestones/<id>/fund — create the escrow
    Checkout session for ONE step's hold (step amount + 3% fee,
    manual capture). Only the poster can fund, and only the
    current step while it is awaiting funding — a future step is
    never charged early, and a funded step never holds twice.
    The webhook secures the step from the metadata (see
    blueprints/bounties/routes.py)."""
    milestone = get_or_404(DealMilestone, milestone_id)
    deal = get_or_404(Deal, milestone.deal_id)
    if deal.poster_id != current_user.id:
        flash(_('Access denied'), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if (deal.status != 'active'
            or milestone.status != 'awaiting_funding'
            or deal_engine.current_milestone(deal) is None
            or deal_engine.current_milestone(deal).id != milestone.id):
        flash(_('This step cannot be funded right now.'), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if not stripe_enabled():
        flash(_('Payments are currently unavailable — this step '
                'cannot be secured right now.'), 'warning')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    base_url = request.host_url.rstrip('/')
    success_url = f'{base_url}{url_for("deals.detail", slug_code=deal.url_slug)}?paid=1'
    cancel_url = f'{base_url}{url_for("deals.detail", slug_code=deal.url_slug)}'
    try:
        checkout_url = deal_engine.fund_milestone_step(
            deal, milestone, success_url, cancel_url)
    except ValueError as exc:
        # Backstop: the step was funded or released between the
        # checks above and the fund call.
        flash(str(exc), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    db.session.commit()
    if not checkout_url:
        flash(_('Could not start the payment — please try again.'), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    return redirect(checkout_url)


@deals_bp.route('/<id>/take', methods=['POST'])
@login_required
def take(id):
    deal = get_or_404(Deal, id)
    # Phase 1: the referrer comes from the signed ?ref= share
    # link (query string, take-form hidden field, or the session
    # stash for a visitor who signed in after following the
    # link). The engine validates it (real user, not the poster,
    # not the taker) — fail-open, so a bad link never blocks the
    # take: it just earns no reward.
    referrer_id = _resolve_take_referrer(deal)
    ok, msg = deal_engine.take_deal(deal, current_user, referrer_id)
    if ok:
        _clear_deal_referrer(deal)
    db.session.commit()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/<id>/join', methods=['POST'])
@login_required
def join(id):
    """POST /deals/<id>/join — join a pooled deal (group buy,
    event, collection). The join itself takes no money: the
    contribution stays pending until the participant pays it
    through Checkout, so a join redirects straight to funding
    the share. A collection join carries the contributor's chosen
    amount (at least $5); an event / group-buy join is the fixed
    ticket / share price."""
    deal = get_or_404(Deal, id)
    amount = None
    if deal.kind == 'collection':
        form = DealContributionForm()
        if not form.validate_on_submit():
            db.session.rollback()
            flash(_('Enter a contribution of at least $5.'), 'danger')
            return redirect(url_for('deals.detail', slug_code=deal.url_slug))
        amount = form.amount.data
    contribution, error = deal_engine.join_group_buy(
        deal, current_user, amount=amount)
    if contribution is None:
        db.session.rollback()
        flash(_(error), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    db.session.commit()
    _joined_flash = {
        'group_buy': _('You joined the group buy — now pay your share to secure it.'),
        'event': _('You joined the event — now pay for your ticket to secure it.'),
        'collection': _('Thanks — now pay your contribution to secure it.'),
    }
    flash(_joined_flash.get(
        deal.kind,
        _('You joined the group buy — now pay your share to secure it.')),
        'success')
    return redirect(url_for(
        'deals.fund_contribution', contribution_id=contribution.id))


@deals_bp.route('/contributions/<contribution_id>/leave', methods=['POST'])
@login_required
def leave_contribution(contribution_id):
    """POST /deals/contributions/<id>/leave — a participant
    cancels their own unpaid (pending) join, freeing the cap slot
    for someone else. A paid share cannot be left (remedy: a
    dispute); leaving someone else's join is refused."""
    contribution = get_or_404(DealContribution, contribution_id)
    deal = get_or_404(Deal, contribution.deal_id)
    ok, msg = deal_engine.leave_group_buy(
        deal, contribution, current_user)
    if ok:
        db.session.commit()
    else:
        db.session.rollback()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/contributions/<contribution_id>/fund')
@login_required
def fund_contribution(contribution_id):
    """GET /deals/contributions/<id>/fund — create the escrow
    Checkout session for one group-buy share (share + 3% fee,
    manual capture = hold). Only the contributor can fund their
    own share, and only while it is pending and the buy is still
    open. The webhook secures the share from the metadata (see
    blueprints/bounties/routes.py)."""
    contribution = get_or_404(DealContribution, contribution_id)
    deal = get_or_404(Deal, contribution.deal_id)
    if contribution.contributor_id != current_user.id:
        flash(_('Access denied'), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if contribution.status != 'pending':
        _already_paid = {
            'group_buy': _('This share was already paid or cancelled.'),
            'event': _('This ticket was already paid or cancelled.'),
            'collection': _('This contribution was already paid or '
                            'cancelled.'),
        }
        flash(_already_paid.get(
            deal.kind, _already_paid['group_buy']), 'info')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if deal.status not in ('held', 'active'):
        _no_longer_open = {
            'group_buy': _('This group buy is no longer open.'),
            'event': _('This event is no longer open.'),
            'collection': _('This collection is no longer open.'),
        }
        flash(_no_longer_open.get(
            deal.kind, _no_longer_open['group_buy']),
            'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if deal_engine.contribution_window_closed(deal):
        # No Checkout session is created after the window closed
        # (past-date event, past-deadline collection): the webhook
        # would only cancel the authorization. The engine refuses
        # too (fund_group_buy_contribution backstop).
        if deal.kind == 'collection':
            flash(_('This collection has closed — the deadline has '
                    'passed.'), 'danger')
        else:
            flash(_('This event has already happened — payments are '
                    'closed.'), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    if not stripe_enabled():
        # Per-kind complete strings (same treatment as the
        # neighbouring flashes in this route): one generic
        # "share" string leaks the wrong noun into event /
        # collection copy ("cette part" / "esta parte").
        _stripe_down = {
            'group_buy': _(
                'Payments are currently unavailable — this share '
                'cannot be secured right now.'),
            'event': _(
                'Payments are currently unavailable — this ticket '
                'cannot be secured right now.'),
            'collection': _(
                'Payments are currently unavailable — this '
                'contribution cannot be secured right now.'),
        }
        flash(_stripe_down.get(
            deal.kind, _stripe_down['group_buy']), 'warning')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    base_url = request.host_url.rstrip('/')
    success_url = f'{base_url}{url_for("deals.detail", slug_code=deal.url_slug)}?paid=1'
    cancel_url = f'{base_url}{url_for("deals.detail", slug_code=deal.url_slug)}'
    try:
        checkout_url = deal_engine.fund_group_buy_contribution(
            deal, contribution, success_url, cancel_url)
    except ValueError as exc:
        # Backstop: the share was paid or cancelled between the
        # checks above and the fund call.
        flash(str(exc), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    db.session.commit()
    if not checkout_url:
        flash(_('Could not start the payment — please try again.'), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    return redirect(checkout_url)


@deals_bp.route('/<id>/mark-delivered', methods=['POST'])
@login_required
def mark_delivered(id):
    """POST /deals/<id>/mark-delivered — the organizer marks a
    group buy delivered: the 48h auto-release clock starts and
    the shares release unless someone disputes."""
    deal = get_or_404(Deal, id)
    ok, msg = deal_engine.mark_group_buy_delivered(deal, current_user)
    db.session.commit()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/<id>/mark-happened', methods=['POST'])
@login_required
def mark_happened(id):
    """POST /deals/<id>/mark-happened — the organizer marks an
    event as happened: the 48h auto-release clock starts and the
    tickets release unless someone disputes. Only after the
    event date and time (the engine gates on it)."""
    deal = get_or_404(Deal, id)
    ok, msg = deal_engine.mark_event_happened(deal, current_user)
    db.session.commit()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/<id>/close-collection', methods=['POST'])
@login_required
def close_collection(id):
    """POST /deals/<id>/close-collection — the organizer closes a
    collection early: the 48h auto-release clock starts and the
    contributions release unless someone disputes. The deadline
    sweep closes it the same way when the date passes."""
    deal = get_or_404(Deal, id)
    ok, msg = deal_engine.close_collection(deal, current_user)
    db.session.commit()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/<id>/mark-done', methods=['POST'])
@login_required
def mark_done(id):
    deal = get_or_404(Deal, id)
    # Deposit only: the provider's "Buyer didn't show" button
    # posts buyer_no_show=1 with the same form — the engine
    # records the flag and starts the 48h clock.
    buyer_no_show = (request.form.get('buyer_no_show') or '').strip() in (
        '1', 'y', 'yes', 'true', 'on')
    ok, msg = deal_engine.mark_done(deal, current_user,
                                    buyer_no_show=buyer_no_show)
    db.session.commit()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/<id>/confirm', methods=['POST'])
@login_required
def confirm(id):
    deal = get_or_404(Deal, id)
    ok, msg = deal_engine.confirm_deal(deal, current_user)
    db.session.commit()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/milestones/<milestone_id>/mark-done', methods=['POST'])
@login_required
def mark_milestone_done(milestone_id):
    """POST /deals/milestones/<id>/mark-done — the provider marks
    the current step done: the step enters awaiting_confirmation
    and its 3-day auto-release clock starts. Only the current step
    can be marked (steps pay out in order)."""
    milestone = get_or_404(DealMilestone, milestone_id)
    deal = get_or_404(Deal, milestone.deal_id)
    ok, msg = deal_engine.mark_milestone_done(
        deal, milestone, current_user)
    db.session.commit()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/milestones/<milestone_id>/confirm', methods=['POST'])
@login_required
def confirm_milestone(milestone_id):
    """POST /deals/milestones/<id>/confirm — the poster confirms
    the current step: its share releases to the provider. Only
    the poster can confirm a step."""
    milestone = get_or_404(DealMilestone, milestone_id)
    deal = get_or_404(Deal, milestone.deal_id)
    ok, msg = deal_engine.confirm_milestone(
        deal, milestone, current_user)
    # Commit either way: a stalled release (e.g. Connect not
    # ready) still records the payout's failure reason, so the
    # retry has something to retry.
    db.session.commit()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/<id>/dispute', methods=['POST'])
@login_required
def dispute(id):
    deal = get_or_404(Deal, id)
    form = DealDisputeForm()
    if not form.validate_on_submit():
        flash(_('Please explain what went wrong.'), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    dispute_obj, error = deal_engine.open_dispute(
        deal, current_user, form.reason.data)
    if dispute_obj is None:
        flash(_(error), 'danger')
    else:
        db.session.commit()
        flash(_('Dispute opened — the payment is frozen until it is resolved.'), 'success')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/disputes/<dispute_id>/resolve', methods=['POST'])
@login_required
def resolve_dispute_route(dispute_id):
    dispute_obj = get_or_404(DealDispute, dispute_id)
    deal = get_or_404(Deal, dispute_obj.deal_id)
    outcome = (request.form.get('outcome') or '').strip()
    resolution = (request.form.get('resolution') or '').strip() or None
    ok, msg = deal_engine.resolve_dispute(
        dispute_obj, current_user, outcome, resolution)
    if ok:
        db.session.commit()
    else:
        # A failed resolution (e.g. the refund did not go through)
        # must not commit: the dispute stays open and nothing the
        # engine touched on the failure path is persisted.
        db.session.rollback()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/<id>/cancel', methods=['POST'])
@login_required
def cancel(id):
    deal = get_or_404(Deal, id)
    ok, msg = deal_engine.cancel_deal(deal, current_user)
    db.session.commit()
    flash(_(msg), 'success' if ok else 'danger')
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))


@deals_bp.route('/<id>/message', methods=['POST'])
@login_required
def message(id):
    """POST a message in the deal thread (both sides only)."""
    deal = get_or_404(Deal, id)
    if current_user.id not in (deal.poster_id, deal.fulfiller_id):
        flash(_('Only the two sides of this deal can message here.'), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    form = DealMessageForm()
    if not form.validate_on_submit():
        flash(_('Write a message first.'), 'danger')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    other_id = (
        deal.fulfiller_id if current_user.id == deal.poster_id
        else deal.poster_id
    )
    if other_id is None:
        flash(_('Nobody has taken this deal yet.'), 'warning')
        return redirect(url_for('deals.detail', slug_code=deal.url_slug))
    msg = Message(
        sender_id=current_user.id, recipient_id=other_id,
        deal_id=deal.id, content=form.content.data,
    )
    db.session.add(msg)
    db.session.commit()
    notify(
        other_id, 'message_new', _('New message about "%(title)s"', title=deal.title),
        form.content.data[:200], actor_id=current_user.id,
        link_url=url_for('deals.detail', slug_code=deal.url_slug),
    )
    db.session.commit()
    return redirect(url_for('deals.detail', slug_code=deal.url_slug))
