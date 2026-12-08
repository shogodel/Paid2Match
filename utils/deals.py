"""Protected Deals escrow engine (Phase 0).

Built ONLY on utils/payments.py primitives — no Stripe call is
re-implemented here. Every function that touches the database does
NOT commit — the caller commits (same rule as utils/payments).

Money model for a deal
----------------------
* The payer funds the deal with a Checkout session whose
  PaymentIntent uses manual capture (``fund_deal``) — the money is
  authorized, not taken. That is the escrow. The funded amount is
  the price PLUS any attached referral reward (a referral-kind deal
  funds just its price — the price IS the reward there).
* When both sides confirm, the PaymentIntent is captured and each
  payout is transferred to its recipient's Connect account
  (``release_deal_escrow``, mirroring ``release_escrow``).
* The split of the price: Stripe takes its fee (2.9% + $0.30),
  Paid2Match keeps 5% of what is left, the payee keeps the rest.
  E.g. a $100 gig: Stripe $3.20, base $96.80, platform $4.84,
  seller $91.96.
* A referral reward attached to a deal splits like a group hire:
  group deals use the rate locked on the deal at posting
  (referrer / admin / platform 5% of the post-fee base); non-group
  deals give the referrer 95% of the base and the platform the rest.
  Phase 1 attaches a reward to gigs through the referrer-
  attachment flow (take_deal): the seller takes the gig through a
  referrer's share link and the referrer earns the reward. A
  rewarded gig with NO referrer captures only the price at release
  — the reward is never captured, never refunded. Rewards on the
  later kinds (sale, deposit, group_buy, milestone, event,
  collection) are still rejected at form/fund level.
* An open dispute freezes the money; a payout whose recipient has
  not finished Connect onboarding waits without blocking the others.
* A deal only completes once EVERY payout is completed — a failed
  payout is NOT terminal: the deal stays in awaiting_confirmation
  until the retry (hourly sweep, onboarding hook, or manual retry
  from the payouts page) pays it out.
"""
import logging
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

import stripe
from flask_babel import gettext as _
from sqlalchemy import select

from extensions import db
from models import (
    ConnectAccount,
    Deal,
    DealContribution,
    DealDispute,
    DealMilestone,
    DealPayout,
    Group,
    User,
    utc_now,
)
from models.deal import (
    DEAL_PLATFORM_SHARE_PERCENT,
    MAX_MILESTONE_COUNT,
    MIN_CONTRIBUTION_CAD,
    MIN_MILESTONE_AMOUNT_CAD,
    MIN_MILESTONE_COUNT,
)
from utils.currency import DEFAULT_CURRENCY
from utils.notifications import notify
from utils.payments import (
    CURRENCY,
    cancel_authorization,
    compute_payout_amounts,
    compute_split_base,
    create_checkout_session,
    create_refund,
    ensure_captured,
    fee_rate_for,
    locked_referrer_share_pct,
    split_group_hire_amounts,
    stripe_fee_for,
    stripe_enabled,
    to_cents,
)

logger = logging.getLogger(__name__)

#: The user's home timezone. A deposit booking datetime is a
#: Montreal-local wall time (event_date is stored naive), so the
#: mark-done booking gate compares against Montreal now, not the
#: server-local (UTC) now — from 19:00 to midnight EST, UTC is
#: already tomorrow. Same timezone as blueprints/deals/forms.py
#: montreal_today(); if tzdata is missing the gate falls back to
#: a FIXED UTC-5 offset (Montreal standard time, no DST) instead
#: of UTC: a UTC fallback lets a mark pass up to ~4.5h early
#: (EST is UTC-5, EDT is UTC-4), while the fixed offset is at
#: most ~1h off (in daylight time, on the late side — a mark can
#: be refused up to an hour after the booking, never paid hours
#: early). The fallback is logged, and verifying tzdata on the
#: droplet at deploy stays a morning item.
try:
    MONTREAL_TZ = ZoneInfo('America/Toronto')
except Exception:
    logger.warning(
        'MONTREAL_TZ: America/Toronto timezone unavailable '
        '(tzdata missing?) — deposit booking gate falls back to '
        'a fixed UTC-5 offset (approximate, no DST)',
        exc_info=True)
    MONTREAL_TZ = timezone(timedelta(hours=-5))


def _as_aware_utc(value):
    """An aware UTC datetime for a stored timestamp: values read
    back from SQLite come back naive (the dialect drops the
    offset), but they were stored from utc_now(), so naive means
    UTC. Same replace pattern as models/bounty.py."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _booking_datetime_passed(deal, buyer_no_show=False):
    """True when a deposit's booking may be marked done: the
    booking datetime (event_date + event_time, end of the
    event_date when no time was set) has passed in Montreal
    time. A deposit with no event_date has no booking to wait
    for, so a normal mark is allowed — but a buyer no-show is
    not: there is no booking the buyer could have missed."""
    if deal.event_date is None:
        return not buyer_no_show
    booking_date = (
        deal.event_date.date()
        if isinstance(deal.event_date, datetime)
        else deal.event_date
    )
    booking_time = deal.event_time or time(23, 59, 59)
    booking_dt = datetime.combine(booking_date, booking_time).replace(
        tzinfo=MONTREAL_TZ)
    return booking_dt <= datetime.now(MONTREAL_TZ)

#: Salt for signed gig referral tokens (?ref= share links). A raw
#: user id in ?ref= is forgeable — anyone could name themselves
#: the referrer on any gig — so the share link carries a signed
#: token over (deal id, referrer id) instead, verified at take
#: time (see deal_referral_token / verify_deal_referral_token).
#: Same pattern as the digest unsubscribe tokens (utils/digest.py).
#: The tokens do not expire: a share link stays good as long as
#: the gig is open.
DEAL_REFERRAL_TOKEN_SALT = 'deal-referral'

#: Milestone-job posting is ENABLED. It was disabled while the
#: money-movement redesign (one hold per step) was built, audited,
#: fixed and re-audited green (Phase 5 M1 + fix rounds 1–2); the
#: coordinator flipped it on once the re-audit came back green.
#: The flag remains as a kill-switch: setting it False gates
#: 'milestone' out of the post form's kind choices and the post
#: route refuses it outright. Existing milestone deals keep
#: working (detail / board / take / fund-step / confirm / sweep)
#: either way — only posting is gated.
MILESTONE_POSTING_ENABLED = True


def deal_referral_token(deal, referrer_id):
    """A signed ?ref= token for a gig share link: the deal id and
    the referrer id, signed with the app secret so a raw user id
    can never be forged into a referral."""
    from flask import current_app
    from itsdangerous import URLSafeTimedSerializer
    serializer = URLSafeTimedSerializer(
        current_app.config['SECRET_KEY'], salt=DEAL_REFERRAL_TOKEN_SALT)
    return serializer.dumps(
        {'deal_id': str(deal.id), 'referrer_id': str(referrer_id)})


def verify_deal_referral_token(token, deal):
    """The referrer id a signed ?ref= token was issued for, or
    None when the token is invalid / tampered with / issued for a
    different deal. A raw user id fails the signature check and
    reads as None — it is never treated as a referrer."""
    if not token:
        return None
    from flask import current_app
    from itsdangerous import URLSafeTimedSerializer, BadSignature
    serializer = URLSafeTimedSerializer(
        current_app.config['SECRET_KEY'], salt=DEAL_REFERRAL_TOKEN_SALT)
    try:
        data = serializer.loads(token)
    except (BadSignature, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    if str(data.get('deal_id')) != str(deal.id):
        return None
    referrer_id = data.get('referrer_id')
    return str(referrer_id) if referrer_id else None

# Deal notification types — every deal status change notifies the
# other side in-app AND by email (see notify_deal_change).
DEAL_EVENT_TYPES = {
    'created': 'deal_created',
    'funded': 'deal_funded',
    'taken': 'deal_taken',
    'done': 'deal_done',
    'confirmed': 'deal_confirmed',
    'paid': 'deal_paid',
    'disputed': 'deal_disputed',
    'resolved': 'deal_resolved',
    'refunded': 'deal_refunded',
    'cancelled': 'deal_cancelled',
    'auto_released': 'deal_auto_released',
}


# ---------------------------------------------------------------------------
# Split math (pure — no DB, no Stripe)
# ---------------------------------------------------------------------------

def compute_deal_split(price):
    """Split a deal price into (base, platform_fee, seller_net),
    all Decimals, half-up to the cent. The base is the price minus
    Stripe's fee; the platform keeps 5% of the base; the seller
    keeps the rest. $100 -> ($96.80, $4.84, $91.96)."""
    price = Decimal(str(price))
    if price <= 0:
        return Decimal('0'), Decimal('0'), Decimal('0')
    base = compute_split_base(price)
    platform_fee = (base * Decimal(DEAL_PLATFORM_SHARE_PERCENT) / 100).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    return base, platform_fee, base - platform_fee


def locked_deal_referrer_share_pct(deal):
    """The referrer's share locked on the deal at posting, falling
    back to the group's live setting, then 80 — the same rule as
    locked_referrer_share_pct for bounties."""
    return locked_referrer_share_pct(deal)


def compute_deal_referral_split(deal, reward=None):
    """Split an attached referral reward into (referrer, admin,
    platform), all Decimals. Group deals use the locked group split
    (split_group_hire_amounts); non-group deals give the referrer
    95% of the post-fee base and the platform the rest (the admin
    share stays with the platform when there is no admin)."""
    reward = Decimal(str(reward if reward is not None else deal.referral_reward or 0))
    if reward <= 0:
        return Decimal('0'), Decimal('0'), Decimal('0')
    if getattr(deal, 'group_id', None):
        # The fee follows the referrer's rate (15% for a founding
        # referrer inside their window, else the configured rate) —
        # the same rule as the bounty path via _locked_payout_amounts,
        # so a founding referrer keeps their 5 extra points here too.
        referrer = None
        referrer_id = getattr(deal, 'referrer_id', None)
        if referrer_id:
            referrer = db.session.get(User, referrer_id)
        fee = compute_payout_amounts(
            reward, fee_rate_for(referrer)
        )[1]
        return split_group_hire_amounts(
            reward, fee, locked_deal_referrer_share_pct(deal)
        )
    base = compute_split_base(reward)
    referrer = (base * Decimal(95) / 100).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    return referrer, Decimal('0'), base - referrer


def deal_funded_amount(deal):
    """The amount the escrow hold must cover: price + attached
    referral reward (a referral-kind deal funds just its price —
    the price IS the reward there)."""
    price = Decimal(str(deal.price or 0))
    if deal.kind == 'referral':
        return price
    return price + Decimal(str(deal.referral_reward or 0))


def deal_capture_amount(deal):
    """The amount actually captured at release: the funded total
    when a referrer is attached (the reward is earned), the price
    ALONE when a gig carries a reward but no referrer — the
    uncaptured remainder auto-releases on Stripe's clock, never
    captured-then-refunded. A referral-kind deal captures just its
    price (the price IS the reward there)."""
    price = Decimal(str(deal.price or 0))
    if deal.kind == 'referral':
        return price
    if deal.referrer_id and deal.referral_reward:
        return price + Decimal(str(deal.referral_reward))
    return price


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

def notify_deal_change(deal, event, title, body, actor_id=None):
    """Notify every other party to the deal (poster, fulfiller,
    referrer) in-app AND by email about a status change. Never
    notifies the actor about their own action. Does not commit."""
    ntype = DEAL_EVENT_TYPES.get(event, 'deal_created')
    recipients = {
        r for r in (deal.poster_id, deal.fulfiller_id, deal.referrer_id)
        if r
    }
    link_url = None
    try:
        from flask import url_for
        link_url = url_for('deals.detail', slug_code=deal.url_slug)
    except Exception:
        link_url = None
    for recipient_id in recipients:
        notify(
            recipient_id, ntype, title, body,
            actor_id=actor_id, link_url=link_url, send_email=True,
        )


# ---------------------------------------------------------------------------
# Funding (escrow authorization)
# ---------------------------------------------------------------------------

def fund_deal(deal, success_url, cancel_url, funder_id=None):
    """Start (or finish) funding a deal. A free deal needs no money:
    it goes straight to 'held'. A paid deal gets a manual-capture
    Checkout session — the escrow hold — and returns its URL (None
    when Stripe is unavailable). The deal stays 'draft' until the
    webhook marks it secured. Raises ValueError when a deal of a
    kind with no referrer flow (sale, deposit, group_buy,
    milestone, event, collection) carries an attached referral
    reward: Phase 1 funds a reward only on referral-kind deals
    and on gigs — the form rejects it first; this is the backstop.
    Who funds: the poster for gig/referral kinds (funder_id None
    — the Checkout metadata stays exactly {'deal_id': ...}); the
    BUYER for a sale (pass funder_id — the metadata then also
    carries buyer_id, and the idempotency key is scoped to that
    buyer, so two buyers on one listing never share a session).
    A funder_id is only valid on a sale, and never the poster:
    the fund route enforces this first; this is the backstop.
    A group buy NEVER funds here — the organizer is the seller
    side and never pays in; each participant funds their own
    share through fund_group_buy_contribution instead. Events
    and collections are the same: the attendees / contributors
    fund their own ticket / contribution, never the organizer.
    A milestone job NEVER funds here either — each step funds its
    own hold through fund_milestone_step when it becomes current
    (one hold per step; a deal-level hold could never pay steps
    2+ in real Stripe).
    Does not commit."""
    if deal.kind in POOLED_DEAL_KINDS:
        _funded_by = {
            'group_buy': _(
                'A group buy is funded by its participants — join '
                'it instead.'),
            'event': _(
                'An event is funded by its attendees — join it '
                'instead.'),
            'collection': _(
                'A collection is funded by its contributors — '
                'contribute to it instead.'),
        }
        raise ValueError(_funded_by.get(
            deal.kind,
            _('A group buy is funded by its participants — join it '
              'instead.')))
    if funder_id is not None:
        if deal.kind != 'sale':
            raise ValueError(
                _('Only a sale can be funded by a buyer.'))
        if str(funder_id) == str(deal.poster_id):
            raise ValueError(_('You cannot buy your own listing.'))
    if (deal.kind not in ('referral', 'gig')
            and deal.referral_reward):
        if Decimal(str(deal.referral_reward)) > 0:
            raise ValueError(
                'A referral reward can only be attached to a '
                f'referral or gig deal, not a {deal.kind} deal.'
            )
    if deal.kind == 'milestone':
        # One hold per step (redesign): a milestone job NEVER
        # funds at the deal level — each step funds its own hold
        # when it becomes current (see fund_milestone_step). A
        # deal-level Checkout here would hold the full price and
        # could never pay steps 2+ (Phase 5 audit M1).
        raise ValueError(_(
            'Milestone jobs fund one step at a time — fund the '
            'current step from its page.'))
    if deal.is_free and deal.referral_reward:
        # A free deal funds NO Checkout hold, so a reward on it
        # would promise money that never exists (the detail page
        # would advertise a reward nobody can ever be paid). The
        # form rejects it first; this is the backstop.
        if Decimal(str(deal.referral_reward)) > 0:
            raise ValueError(_(
                'A referral reward needs a paid deal — a free deal '
                'cannot carry a referral reward.'))
    if deal.is_free:
        deal.set_status('held')
        deal.payment_status = 'unsecured'
        notify_deal_change(
            deal, 'funded', _('Deal posted: "%(title)s"', title=deal.title),
            _('Your free deal is live on the board.'),
            actor_id=deal.poster_id,
        )
        return None
    amount = deal_funded_amount(deal)
    metadata = {'deal_id': deal.id}
    idempotency_key = f'deal-{deal.id}-{to_cents(amount)}'
    if funder_id is not None:
        # A sale: the buyer funds. The webhook reads buyer_id to
        # set the fulfiller, and the key keeps each buyer's
        # session distinct from another buyer's on the same item.
        metadata['buyer_id'] = str(funder_id)
        idempotency_key = (
            f'deal-{deal.id}-{funder_id}-{to_cents(amount)}')
    url = create_checkout_session(
        success_url, cancel_url, to_cents(amount),
        f'Paid2Match deal: {deal.title}',
        metadata=metadata,
        capture_method='manual',
        idempotency_key=idempotency_key,
    )
    return url


def _record_orphaned_payment_intent(deal, payment_intent, error):
    """Durably record a PaymentIntent whose authorization could not
    be cancelled (a late/duplicate checkout that landed while
    Stripe was unreachable). The id is stored on the deal itself —
    an admin can find every orphan with
    Deal.query.filter(Deal.orphaned_payment_intent.isnot(None)) —
    and the full history stays in the log. AuditLog is NOT used:
    it needs a real admin user id and commits immediately, and
    this engine function must not commit. Does not commit."""
    logger.warning(
        'Could not cancel late checkout %s for deal %s (%s): %s — '
        'orphaned PaymentIntent recorded on the deal',
        payment_intent, deal.id, deal.status, error)
    deal.orphaned_payment_intent = payment_intent


def mark_deal_secured(deal, payment_intent, transaction_fee=None,
                      fulfiller_id=None):
    """Webhook fulfillment: a completed deal Checkout session marks
    the deal secured/held. Idempotent — a redelivered event finds
    the deal already held and changes nothing. Only draft deals (and
    held + unsecured re-secures) can be secured. Any OTHER status
    means the checkout is late or a duplicate: its authorization
    is cancelled at once instead — otherwise the hold orphans with
    nobody able to release it. When the cancel itself fails
    (Stripe unreachable), the PaymentIntent id is recorded on the
    deal (see _record_orphaned_payment_intent) so an admin can
    find and release it. For a sale, fulfiller_id is the buyer
    from the Checkout metadata: the payment secures the deal AND
    sets the buyer as fulfiller, moving it straight to 'active'
    (Buy IS the take for a sale — there is no separate take step,
    so a buyer who only looks never locks the listing). A
    fulfiller on a non-sale deal, on the poster's own sale, or on
    a deal that already has one is invalid: the authorization is
    cancelled like a late checkout instead of securing. The buyer
    must also be a real, active user — a checkout naming a deleted
    or deactivated buyer never secures the deal. Does not
    commit."""
    # Lock the row and re-read it (same pattern as take_deal), so
    # two checkout.session.completed events for two different
    # buyers that overlap cannot both see held/unsecured/fulfiller
    # None and both win: the second re-read sees the first buyer's
    # win and its authorization is cancelled instead. The Stripe
    # event-id dedup cannot help here — the two events have
    # different ids.
    if deal.id:
        db.session.execute(
            select(Deal).where(Deal.id == deal.id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalars().first()
    if deal.kind == 'milestone':
        # One hold per step: a milestone job NEVER secures a
        # deal-level hold — each step secures its own PI through
        # mark_milestone_secured (the webhook routes by
        # milestone_id). A deal-level Checkout landing here is a
        # stale / forged session: free the money like a late
        # checkout instead of securing a hold the release path
        # can never use (it would strand the poster's money).
        logger.warning(
            'Deal checkout for milestone deal %s: deal-level '
            'holds do not exist — cancelling authorization',
            deal.id)
        if payment_intent:
            ok, error = cancel_authorization(payment_intent)
            if not ok:
                _record_orphaned_payment_intent(
                    deal, payment_intent, error)
        return False
    if fulfiller_id is not None:
        buyer = db.session.get(User, str(fulfiller_id))
        if (deal.kind != 'sale'
                or str(fulfiller_id) == str(deal.poster_id)
                or deal.fulfiller_id is not None
                or buyer is None
                or not getattr(buyer, 'is_active', True)):
            # Not a valid sale buyer (wrong kind, the seller
            # buying their own listing, a second buyer after
            # the first already secured it, or a buyer who is
            # not a real active user) — free the money
            # instead of securing it.
            logger.warning(
                'Deal checkout for deal %s: invalid fulfiller %s '
                '— cancelling authorization', deal.id, fulfiller_id)
            if payment_intent and payment_intent != deal.stripe_payment_intent:
                ok, error = cancel_authorization(payment_intent)
                if not ok:
                    _record_orphaned_payment_intent(
                        deal, payment_intent, error)
            return False
    if deal.status == 'draft' or (
            deal.status == 'held'
            and deal.payment_status == 'unsecured'):
        deal.payment_status = 'secured'
        deal.stripe_payment_intent = payment_intent
        if transaction_fee is not None:
            deal.transaction_fee = transaction_fee
        if deal.status == 'draft':
            deal.set_status('held')
        if fulfiller_id is not None:
            # The buyer paid: they are the fulfiller now, and the
            # deal is in progress (held -> active). Set the
            # fulfiller BEFORE notifying, so the buyer is among
            # the recipients — and notify as the buyer, so the
            # seller (who did not fund this) hears about the sale.
            deal.fulfiller_id = str(fulfiller_id)
            deal.set_status('active')
        notify_deal_change(
            deal, 'funded', _('Payment secured for "%(title)s"', title=deal.title),
            (_('Stripe is holding the money — the buyer paid. Arrange '
               'the pickup.')
             if fulfiller_id is not None else
             _('Stripe is holding the money — your deal is now live on the board.')),
            actor_id=fulfiller_id if fulfiller_id is not None else deal.poster_id,
        )
        return True
    # Late / duplicate checkout for a deal that is already held
    # (secured), active, awaiting confirmation, disputed, or
    # terminal (cancelled / refunded / completed) — free the money
    # now. The one exception is a redelivery of the SAME checkout
    # that already secured this deal: its PaymentIntent IS the
    # escrow hold, so there is nothing to cancel.
    if payment_intent and payment_intent != deal.stripe_payment_intent:
        ok, error = cancel_authorization(payment_intent)
        if not ok:
            _record_orphaned_payment_intent(deal, payment_intent, error)
    return False


# ---------------------------------------------------------------------------
# Group buys (Phase 4)
# ---------------------------------------------------------------------------

def _deal_link_url(deal):
    """The detail URL for a deal, or None outside a request."""
    try:
        from flask import url_for
        return url_for('deals.detail', slug_code=deal.url_slug)
    except Exception:
        return None


def notify_group_buy_participants(deal, event, title, body,
                                  actor_id=None, include_organizer=True):
    """Notify every participant of a pooled deal (all
    contributors — group-buy participants, event attendees,
    collection contributors) and, unless excluded, the
    organizer, in-app AND by email. Used for delivered-mark,
    release and refunds — the events every participant needs to
    hear about. Never notifies the actor about their own action.
    Does not commit."""
    ntype = DEAL_EVENT_TYPES.get(event, 'deal_created')
    recipients = {
        c.contributor_id
        for c in DealContribution.query.filter_by(deal_id=deal.id).all()
        if c.contributor_id
    }
    if include_organizer and deal.poster_id:
        recipients.add(deal.poster_id)
    link_url = _deal_link_url(deal)
    for recipient_id in recipients:
        notify(
            recipient_id, ntype, title, body,
            actor_id=actor_id, link_url=link_url, send_email=True,
        )


#: Pooled-deal kinds whose money arrives as one contribution
#: per participant — group buy, event, collection. One PI per
#: contribution, one capture each, per-share release (the
#: group-buy pattern from Phase 4). Everything that treats them
#: alike keys off this tuple instead of hard-coding 'group_buy',
#: so a fix to the shared path covers all three — but the
#: user-facing copy stays kind-aware (a ticket is not a share).
POOLED_DEAL_KINDS = ('group_buy', 'event', 'collection')


#: English kind/contribution nouns. These are NOT used for
#: user-facing copy any more (Phase 6 fix round): interpolating
#: them into a translated template leaks English into FR/ES
#: sentences and gets articles/gender wrong. User-facing copy
#: goes through _pooled_msg() with complete per-kind strings.
#: Kept only for internal (non-displayed) use.


def _pooled_kind_label(deal):
    """'group buy' / 'event' / 'collection' for user-facing copy."""
    return {'group_buy': 'group buy', 'event': 'event',
            'collection': 'collection'}.get(deal.kind, deal.kind)


def _contribution_noun(deal):
    """The per-person money on a pooled deal: a share, a ticket,
    or a contribution."""
    return {'group_buy': 'share', 'event': 'ticket',
            'collection': 'contribution'}.get(deal.kind, 'share')


def _contribution_noun_plural(deal):
    """'shares' / 'tickets' / 'contributions'."""
    return {'group_buy': 'shares', 'event': 'tickets',
            'collection': 'contributions'}.get(deal.kind, 'shares')


def _participant_noun(deal):
    """'participant' / 'attendee' / 'contributor'."""
    return {'group_buy': 'participant', 'event': 'attendee',
            'collection': 'contributor'}.get(deal.kind, 'participant')


def _participant_noun_plural(deal):
    """'participants' / 'attendees' / 'contributors'."""
    return {'group_buy': 'participants', 'event': 'attendees',
            'collection': 'contributors'}.get(deal.kind, 'participants')


def _pooled_msg(deal, group_buy, event, collection):
    """Pick the per-kind COMPLETE sentence for a pooled deal.

    User-facing copy is never built by interpolating an English
    noun into a translated template — each kind gets its own
    full translated string, with the right articles and gender
    per locale (a French 'collecte' is feminine, an 'achat
    groupé' takes 'cet', an event ticket is 'un billet').
    The group-buy strings are the Phase 4 wording, restored
    verbatim. Callers pass already-translated _() strings."""
    return {'group_buy': group_buy, 'event': event,
            'collection': collection}.get(deal.kind, group_buy)


def contribution_window_closed(deal):
    """Public wrapper for _contribution_window_closed: True when
    a pooled deal no longer accepts payments (collection past
    its deadline, event whose date/time has passed). Group buys
    have no window. Routes and tests use this; the engine uses
    the private helper."""
    return _contribution_window_closed(deal)


def _collection_deadline_passed(deal):
    """True when a collection's deadline day is over in Montreal
    time: the deadline is the LAST day contributions are open,
    so a collection dated today is still open. No deadline set
    means not passed (the form requires one; the engine treats
    a missing deadline as open rather than closing a live
    collection on a data gap)."""
    if deal.event_date is None:
        return False
    deadline_date = (
        deal.event_date.date()
        if isinstance(deal.event_date, datetime)
        else deal.event_date
    )
    return deadline_date < datetime.now(MONTREAL_TZ).date()


def _contribution_window_closed(deal):
    """True when a pooled deal no longer accepts payments: a
    collection past its deadline, or an event whose date/time
    has passed. Group buys have no window. A late checkout is
    freed like any other late checkout (see
    mark_contribution_secured) instead of securing a share on
    a closed deal."""
    if deal.kind == 'collection':
        return _collection_deadline_passed(deal)
    if deal.kind == 'event':
        return (deal.event_date is not None
                and _booking_datetime_passed(deal))
    return False


def _contribution_fee_pct():
    """The transaction fee rate on a group-buy share (3% —
    TRANSACTION_FEE_PERCENT, the same rate the bounty flow
    charges on top of a reward)."""
    try:
        from flask import current_app
        return Decimal(str(current_app.config.get(
            'TRANSACTION_FEE_PERCENT', 3.0)))
    except Exception:
        return Decimal('3.0')


def contribution_checkout_total(share):
    """(total, fee) a participant pays at Checkout for one share:
    the share + the 3% transaction fee, half-up to the cent.
    $50 -> ($51.50, $1.50)."""
    share = Decimal(str(share))
    fee = (share * _contribution_fee_pct() / 100).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP)
    return share + fee, fee


def contribution_capture_total(contribution):
    """What a contribution's PaymentIntent holds (and what a
    refund returns): the share + the 3% fee the participant paid
    on top of it."""
    share = Decimal(str(contribution.amount or 0))
    fee = Decimal(str(contribution.transaction_fee or 0))
    return share + fee


def join_group_buy(deal, user, amount=None):
    """A user joins a pooled deal (group buy, event, collection):
    they get a pending DealContribution for one share, then fund
    it through Checkout (see fund_group_buy_contribution). The
    amount is the deal price for a group buy (the per-person
    share) and for an event (the ticket price); for a collection
    the contributor CHOOSES the amount (at least $5 each — pass
    it in, the engine validates it). The organizer never joins
    their own deal — they are the seller side. One contribution
    per user per deal; joining is refused once the count of
    pending/held contributions reaches max_participants (blank =
    unlimited). Deactivated users cannot join. An event whose
    date/time has passed and a collection past its deadline are
    closed to new joins (the sweep closes them for good, but a
    join landing first must not slip in). Only the organizer
    hears about a join — the other participants do not. Returns
    (contribution, None) or (None, error). Does not commit."""
    if deal.kind not in POOLED_DEAL_KINDS:
        return None, _(
            'Only a group buy, event or collection can be joined.')
    if deal.status not in ('held', 'active'):
        return None, _pooled_msg(
            deal,
            _('This group buy is no longer open to join.'),
            _('This event is no longer open to join.'),
            _('This collection is no longer open to join.'))
    if _contribution_window_closed(deal):
        if deal.kind == 'collection':
            return None, _(
                'This collection has closed — the deadline has passed.')
        return None, _(
            'This event has already happened — it is no longer open '
            'to join.')
    if user.id == deal.poster_id:
        return None, _pooled_msg(
            deal,
            _("The organizer doesn't join their own group buy."),
            _("The organizer doesn't join their own event."),
            _("The organizer doesn't join their own collection."))
    if not getattr(user, 'is_active', True):
        return None, _pooled_msg(
            deal,
            _('This account cannot join a group buy.'),
            _('This account cannot join an event.'),
            _('This account cannot join a collection.'))
    if deal.kind == 'collection':
        # A variable contribution, chosen by the contributor:
        # at least $5 (the sale floor), with a sanity cap.
        try:
            amount = Decimal(str(amount)) if amount is not None else None
        except Exception:
            amount = None
        if amount is None:
            return None, _(
                'Enter a contribution of at least $%(floor)s.',
                floor=MIN_CONTRIBUTION_CAD)
        if amount < MIN_CONTRIBUTION_CAD:
            return None, _(
                'A contribution needs to be at least $%(floor)s.',
                floor=MIN_CONTRIBUTION_CAD)
        if amount > 100000:
            return None, _(
                'A contribution cannot be more than $100,000.')
    else:
        amount = deal.price
    # Lock the deal row for the rest of this transaction (SELECT
    # ... FOR UPDATE — same pattern as take_deal /
    # mark_contribution_secured) and re-read it, so two concurrent
    # joins cannot both see a free slot and both win. The lock
    # alone is not enough: the count below is a read, and on
    # SQLite FOR UPDATE is a no-op — so the new contribution is
    # flushed and the count re-checked below, while this
    # transaction still holds the write lock. A second joiner
    # flushing concurrently blocks on that lock, then re-counts
    # and sees the first joiner's row.
    if deal.id:
        db.session.execute(
            select(Deal).where(Deal.id == deal.id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalars().first()
    existing = DealContribution.query.filter_by(
        deal_id=deal.id, contributor_id=user.id).filter(
        DealContribution.status.in_(['pending', 'held'])).first()
    if existing is not None:
        return None, _pooled_msg(
            deal,
            _('You already joined this group buy.'),
            _('You already joined this event.'),
            _('You already joined this collection.'))
    if deal.max_participants:
        joined = DealContribution.query.filter_by(
            deal_id=deal.id).filter(
            DealContribution.status.in_(['pending', 'held'])).count()
        if joined >= deal.max_participants:
            return None, _pooled_msg(
                deal,
                _('This group buy is full.'),
                _('This event is full.'),
                _('This collection is full.'))
    contribution = DealContribution(
        deal_id=deal.id, contributor_id=user.id,
        amount=amount, status='pending')
    db.session.add(contribution)
    if deal.max_participants:
        # Flush so the row is visible to the re-count below, then
        # re-check the cap inside this transaction: a concurrent
        # joiner that slipped past the first count is caught here
        # instead of over-filling the buy. The organizer is only
        # notified once the join is known to hold.
        db.session.flush()
        joined = DealContribution.query.filter_by(
            deal_id=deal.id).filter(
            DealContribution.status.in_(['pending', 'held'])).count()
        if joined > deal.max_participants:
            db.session.delete(contribution)
            db.session.flush()
            return None, _pooled_msg(
                deal,
                _('This group buy is full.'),
                _('This event is full.'),
                _('This collection is full.'))
    notify(
        deal.poster_id, 'deal_taken',
        _pooled_msg(
            deal,
            _('Someone joined your group buy: "%(title)s"',
              title=deal.title),
            _('Someone joined your event: "%(title)s"',
              title=deal.title),
            _('Someone joined your collection: "%(title)s"',
              title=deal.title)),
        _pooled_msg(
            deal,
            _('%(name)s joined your group buy.',
              name=user.full_name),
            _('%(name)s joined your event.',
              name=user.full_name),
            _('%(name)s joined your collection.',
              name=user.full_name)),
        actor_id=user.id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    return contribution, None


def leave_group_buy(deal, contribution, user):
    """A participant cancels their own PENDING (unpaid) join: the
    contribution is cancelled and its cap slot frees, so another
    user can join. A paid (held) share cannot be left — the money
    is already held, and the remedy there is a dispute. Only the
    joiner themselves can leave their join. Same rule for events
    and collections (a pending ticket / contribution holds a cap
    slot the same way). Returns (ok, message).
    Does not commit."""
    if deal.kind not in POOLED_DEAL_KINDS:
        return False, _pooled_msg(
            deal,
            _('Only a group buy can be left.'),
            _('Only an event can be left.'),
            _('Only a collection can be left.'))
    if contribution is None or contribution.deal_id != deal.id:
        return False, _pooled_msg(
            deal,
            _('This share was not found.'),
            _('This ticket was not found.'),
            _('This contribution was not found.'))
    if contribution.contributor_id != user.id:
        return False, _pooled_msg(
            deal,
            _('You can only leave your own group buy join.'),
            _('You can only leave your own event join.'),
            _('You can only leave your own collection join.'))
    if contribution.status != 'pending':
        if contribution.status == 'held':
            return False, _pooled_msg(
                deal,
                _('A paid share cannot be left — open a dispute if '
                  'something is wrong.'),
                _('A paid ticket cannot be left — open a dispute if '
                  'something is wrong.'),
                _('A paid contribution cannot be left — open a '
                  'dispute if something is wrong.'))
        return False, _pooled_msg(
            deal,
            _('This share was already paid or cancelled.'),
            _('This ticket was already paid or cancelled.'),
            _('This contribution was already paid or cancelled.'))
    contribution.status = 'cancelled'
    notify(
        deal.poster_id, 'deal_cancelled',
        _pooled_msg(
            deal,
            _('Someone left your group buy: "%(title)s"',
              title=deal.title),
            _('Someone left your event: "%(title)s"',
              title=deal.title),
            _('Someone left your collection: "%(title)s"',
              title=deal.title)),
        _pooled_msg(
            deal,
            _('%(name)s left your group buy before paying — their '
              'share is open again.',
              name=user.full_name),
            _('%(name)s left your event before paying — their '
              'ticket is open again.',
              name=user.full_name),
            _('%(name)s left your collection before paying — their '
              'contribution is open again.',
              name=user.full_name)),
        actor_id=user.id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    return True, _pooled_msg(
        deal,
        _('You left the group buy — your unpaid share was '
          'cancelled.'),
        _('You left the event — your unpaid ticket was cancelled.'),
        _('You left the collection — your unpaid contribution was '
          'cancelled.'))


def fund_group_buy_contribution(deal, contribution, success_url,
                                cancel_url):
    """Create the manual-capture Checkout session for one
    participant's share: the share + the 3% transaction fee (the
    participant pays $51.50 for a $50 share). For an event the
    "share" is the ticket price; for a collection it is the
    contributor's chosen amount — the same share + 3% math in
    both cases. The metadata carries the contribution id, so the
    webhook secures that contribution (see
    mark_contribution_secured). The idempotency key is scoped to
    the contribution, so a double-click never creates a second
    hold for the same share. Returns the Checkout URL (None when
    Stripe is unavailable). The 3% fee is recorded on the
    contribution now — it is deterministic, and the refund path
    needs it even if the webhook never lands.
    Does not commit."""
    if deal.kind not in POOLED_DEAL_KINDS:
        raise ValueError(_pooled_msg(
            deal,
            _('Only a group buy contribution can be funded this way.'),
            _('Only an event contribution can be funded this way.'),
            _('Only a collection contribution can be funded this '
              'way.')))
    if contribution.status != 'pending':
        raise ValueError(_pooled_msg(
            deal,
            _('This share was already paid or cancelled.'),
            _('This ticket was already paid or cancelled.'),
            _('This contribution was already paid or cancelled.')))
    if _contribution_window_closed(deal):
        # Engine backstop (the fund route refuses first): a
        # Checkout session created after the window closed would
        # only ever be cancelled by the webhook — never create
        # it. A group buy has no window, so this only fires for
        # past-date events and past-deadline collections.
        if deal.kind == 'collection':
            raise ValueError(_(
                'This collection has closed — the deadline has '
                'passed.'))
        raise ValueError(_(
            'This event has already happened — payments are '
            'closed.'))
    total, fee = contribution_checkout_total(contribution.amount)
    contribution.transaction_fee = fee
    metadata = {
        'deal_id': deal.id,
        'contribution_id': contribution.id,
        'buyer_id': str(contribution.contributor_id),
    }
    description = {
        'group_buy': f'Paid2Match group buy: {deal.title}',
        'event': f'Paid2Match event: {deal.title}',
        'collection': f'Paid2Match collection: {deal.title}',
    }[deal.kind]
    url = create_checkout_session(
        success_url, cancel_url, to_cents(total),
        description,
        metadata=metadata,
        capture_method='manual',
        idempotency_key=(
            f'deal-{deal.id}-contrib-{contribution.id}-{to_cents(total)}'),
    )
    return url


def mark_contribution_secured(deal, contribution, payment_intent,
                              transaction_fee=None):
    """Webhook fulfillment for one pooled-deal share (group buy,
    event ticket, collection contribution): a completed Checkout
    session marks the contribution held. Idempotent — a
    redelivered event finds the contribution already held with
    the same PaymentIntent and changes nothing. Only a pending
    contribution on a held/active deal can be secured: a late
    checkout (the deal already delivered / terminal, or the
    contribution already paid by another session) has its
    authorization cancelled at once, like mark_deal_secured —
    otherwise the hold orphans. A checkout landing after the
    window closed (a collection past its deadline, an event
    already happened) is late the same way. The contributor must
    be a real, active user. The FIRST secured contribution moves
    the deal held -> active and marks the payment secured; later
    ones leave the status alone. Does not commit."""
    # Lock both rows and re-read them (same pattern as
    # mark_deal_secured), so two overlapping webhook events for
    # the same share cannot both see it pending and both win.
    if deal.id:
        db.session.execute(
            select(Deal).where(Deal.id == deal.id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalars().first()
    if contribution.id:
        db.session.execute(
            select(DealContribution).where(
                DealContribution.id == contribution.id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalars().first()
    contributor = db.session.get(User, str(contribution.contributor_id))
    if contributor is None or not getattr(contributor, 'is_active', True):
        # A checkout naming a deleted or deactivated contributor
        # never secures the share — free the money instead.
        logger.warning(
            'Group buy checkout for deal %s: invalid contributor %s '
            '— cancelling authorization',
            deal.id, contribution.contributor_id)
        if payment_intent and payment_intent != contribution.stripe_payment_intent:
            ok, error = cancel_authorization(payment_intent)
            if not ok:
                _record_orphaned_payment_intent(
                    deal, payment_intent, error)
        return False
    if (contribution.status == 'held'
            and contribution.stripe_payment_intent == payment_intent):
        return True
    if (contribution.status != 'pending'
            or deal.status not in ('held', 'active')
            or _contribution_window_closed(deal)):
        # Late / duplicate checkout — free the money now. The one
        # exception is a redelivery of the SAME checkout that
        # already secured this share (handled above): its
        # PaymentIntent IS the escrow hold. A checkout landing
        # after the window closed (a collection past its deadline,
        # an event already happened) is late the same way: the
        # share can never release, so the money is freed instead
        # of securing it.
        if payment_intent and payment_intent != contribution.stripe_payment_intent:
            ok, error = cancel_authorization(payment_intent)
            if not ok:
                _record_orphaned_payment_intent(
                    deal, payment_intent, error)
        return False
    contribution.status = 'held'
    contribution.stripe_payment_intent = payment_intent
    if transaction_fee is not None:
        contribution.transaction_fee = transaction_fee
    elif contribution.transaction_fee is None:
        # The fund route records the fee before redirecting to
        # Checkout, but if this webhook landed first (or the fund
        # call never committed), the refund math still needs it:
        # the fee is deterministic from the share, so derive it.
        contribution.transaction_fee = contribution_checkout_total(
            contribution.amount)[1]
    if deal.status == 'held':
        deal.set_status('active')
    deal.payment_status = 'secured'
    _secured_body = {
        'group_buy': _(
            'Stripe is holding %(name)s\'s share — the money is held '
            'until delivery.', name=contributor.full_name),
        'event': _(
            'Stripe is holding %(name)s\'s ticket — the money is held '
            'until the event happens.', name=contributor.full_name),
        'collection': _(
            'Stripe is holding %(name)s\'s contribution — the money is '
            'held until the collection closes.',
            name=contributor.full_name),
    }.get(deal.kind, _(
        'Stripe is holding %(name)s\'s share — the money is held '
        'until delivery.', name=contributor.full_name))
    notify(
        deal.poster_id, 'deal_funded',
        _('Payment secured for "%(title)s"', title=deal.title),
        _secured_body,
        actor_id=contribution.contributor_id,
        link_url=_deal_link_url(deal), send_email=True,
    )
    return True


def mark_group_buy_delivered(deal, user):
    """The organizer marks a group buy delivered: the deal enters
    awaiting_confirmation and the 48h auto-release clock starts.
    The organizer's mark IS their confirmation — participants
    never confirm a group buy; the sweep releases it. Only the
    organizer, only from 'active', only with at least one held
    contribution. Contributions still pending (joined but never
    paid) are cancelled on the spot — an unpaid join must not
    block the release. Every participant hears about the
    delivery. Returns (ok, message). Does not commit."""
    if deal.kind != 'group_buy':
        return False, _('Only a group buy can be marked delivered.')
    if user.id != deal.poster_id:
        return False, _('Only the organizer can mark a group buy delivered.')
    if deal.status != 'active':
        return False, _('This group buy is not in progress.')
    held = DealContribution.query.filter_by(
        deal_id=deal.id, status='held').all()
    if not held:
        return False, _('Nobody has paid in yet — there is nothing to deliver.')
    pending = DealContribution.query.filter_by(
        deal_id=deal.id, status='pending').all()
    for contribution in pending:
        contribution.status = 'cancelled'
        notify(
            contribution.contributor_id, 'deal_cancelled',
            _('Group buy closed to new payments: "%(title)s"',
              title=deal.title),
            _('The organizer marked the group buy delivered before '
              'your share was paid, so your unpaid share was '
              'cancelled — you were not charged.'),
            actor_id=user.id, link_url=_deal_link_url(deal),
            send_email=True,
        )
    deal.set_status('awaiting_confirmation')
    deal.auto_release_at = utc_now() + deal.auto_release_delay()
    deal.seller_confirmed = True
    deal.buyer_confirmed = False
    notify_group_buy_participants(
        deal, 'done',
        _('Group buy delivered: "%(title)s"', title=deal.title),
        _('%(name)s marked the group buy delivered — the shares '
          'release in 48 hours unless someone disputes.',
          name=user.full_name),
        actor_id=user.id,
    )
    return True, _('Marked delivered — the shares release in 48 hours '
                   'unless someone disputes.')


def mark_event_happened(deal, user):
    """The organizer marks an event as happened: the deal enters
    awaiting_confirmation and the 48h auto-release clock starts.
    The organizer's mark IS their confirmation — attendees never
    confirm an event; the sweep releases the tickets. Only the
    organizer, only from 'active', only with at least one held
    ticket, and only AFTER the event datetime has passed (reuse
    _booking_datetime_passed — the same gate as deposits): an
    early mark would start the 48h clock and pay the organizer
    before the event happens. An event with no date cannot be
    marked — there is no event to have happened. Contributions
    still pending (joined but never paid) are cancelled on the
    spot — an unpaid join must not block the release. Every
    attendee hears about it. Returns (ok, message). Does not
    commit."""
    if deal.kind != 'event':
        return False, _('Only an event can be marked as happened.')
    if user.id != deal.poster_id:
        return False, _('Only the organizer can mark an event as happened.')
    if deal.status != 'active':
        return False, _('This event is not in progress.')
    if deal.event_date is None:
        return False, _(
            'This event has no date — it cannot be marked as happened.')
    if not _booking_datetime_passed(deal):
        return False, _(
            'The event hasn\'t happened yet — you can mark it as '
            'happened after the event date and time.')
    held = DealContribution.query.filter_by(
        deal_id=deal.id, status='held').all()
    if not held:
        return False, _('Nobody has bought a ticket yet — there is nothing to mark as happened.')
    pending = DealContribution.query.filter_by(
        deal_id=deal.id, status='pending').all()
    for contribution in pending:
        contribution.status = 'cancelled'
        notify(
            contribution.contributor_id, 'deal_cancelled',
            _('Event closed to new tickets: "%(title)s"',
              title=deal.title),
            _('The organizer marked the event as happened before '
              'your ticket was paid, so your unpaid ticket was '
              'cancelled — you were not charged.'),
            actor_id=user.id, link_url=_deal_link_url(deal),
            send_email=True,
        )
    deal.set_status('awaiting_confirmation')
    deal.auto_release_at = utc_now() + deal.auto_release_delay()
    deal.seller_confirmed = True
    deal.buyer_confirmed = False
    notify_group_buy_participants(
        deal, 'done',
        _('Event happened: "%(title)s"', title=deal.title),
        _('%(name)s marked the event as happened — the tickets '
          'release in 48 hours unless someone disputes.',
          name=user.full_name),
        actor_id=user.id,
    )
    return True, _('Marked as happened — the tickets release in 48 hours '
                   'unless someone disputes.')


def _collection_close_settle(deal, actor_id=None):
    """Shared close-out for a collection — the organizer closing
    early, or the deadline sweep: pending (unpaid) contributions
    are cancelled, and held contributions enter
    awaiting_confirmation with the 48h clock. A collection with
    nothing held ends cancelled instead — there is no money to
    release, and it must stop accepting contributions after its
    deadline. The target does NOT need to be reached: this is
    not all-or-nothing. Returns True. Does not commit."""
    pending = DealContribution.query.filter_by(
        deal_id=deal.id, status='pending').all()
    for contribution in pending:
        contribution.status = 'cancelled'
        notify(
            contribution.contributor_id, 'deal_cancelled',
            _('Collection closed to new contributions: "%(title)s"',
              title=deal.title),
            _('The collection closed before your contribution was '
              'paid, so your unpaid contribution was cancelled — '
              'you were not charged.'),
            actor_id=actor_id, link_url=_deal_link_url(deal),
            send_email=True,
        )
    held = DealContribution.query.filter_by(
        deal_id=deal.id, status='held').all()
    if not held:
        deal.payment_status = 'unsecured'
        deal.set_status('cancelled')
        notify(
            deal.poster_id, 'deal_cancelled',
            _('Collection closed: "%(title)s"', title=deal.title),
            _('The collection closed with no contributions — '
              'nothing was collected.'),
            actor_id=actor_id, link_url=_deal_link_url(deal),
            send_email=True,
        )
        return True
    deal.set_status('awaiting_confirmation')
    deal.auto_release_at = utc_now() + deal.auto_release_delay()
    deal.seller_confirmed = True
    deal.buyer_confirmed = False
    notify_group_buy_participants(
        deal, 'done',
        _('Collection closed: "%(title)s"', title=deal.title),
        _('The collection closed — the contributions release in '
          '48 hours unless someone disputes.'),
        actor_id=actor_id,
    )
    return True


def close_collection(deal, user):
    """The organizer closes a collection early: the contributions
    enter awaiting_confirmation with the 48h clock (see
    _collection_close_settle). Only the organizer, only from
    'active', only with at least one held contribution — closing
    an empty collection is a cancel, not a close. The deadline
    sweep closes the collection the same way when the date
    passes. Returns (ok, message). Does not commit."""
    if deal.kind != 'collection':
        return False, _('Only a collection can be closed.')
    if user.id != deal.poster_id:
        return False, _('Only the organizer can close a collection.')
    if deal.status != 'active':
        return False, _('This collection is not open.')
    held = DealContribution.query.filter_by(
        deal_id=deal.id, status='held').all()
    if not held:
        return False, _('Nobody has contributed yet — there is nothing to close.')
    _collection_close_settle(deal, actor_id=user.id)
    return True, _('Collection closed — the contributions release in 48 hours '
                   'unless someone disputes.')


def _find_or_create_group_buy_payout(deal, contribution):
    """The organizer's DealPayout for one contribution (kind
    'seller', scoped to the contribution), creating it once. The
    split is the sale split of the share alone: Stripe's fee
    comes off the share, the platform keeps 5% of the remainder,
    the organizer keeps the rest. $50 -> organizer $45.84,
    platform $2.41. The 3% transaction fee the participant paid
    on top is NOT in this split — it stays in the platform
    balance with the captured total (like the bounty flow).
    Returns None when the share leaves the organizer nothing."""
    from sqlalchemy.exc import IntegrityError

    payout = DealPayout.query.filter_by(
        deal_id=deal.id, kind='seller',
        contribution_id=contribution.id).first()
    if payout is not None:
        return payout
    _base, platform_fee, organizer_net = compute_deal_split(
        contribution.amount)
    if organizer_net <= 0:
        return None
    payout = DealPayout(
        deal_id=deal.id, recipient_id=deal.poster_id,
        kind='seller', contribution_id=contribution.id,
        gross_amount=contribution.amount,
        platform_fee=platform_fee, amount=organizer_net,
        currency=DEFAULT_CURRENCY, method='stripe', status='pending',
    )
    db.session.add(payout)
    # A concurrent release can create the same row first and hit
    # the (deal, kind, contribution) unique constraint — same
    # pattern as _find_or_create_deal_payouts: roll back to the
    # savepoint and re-fetch the winner instead of 500ing.
    try:
        with db.session.begin_nested():
            db.session.flush()
    except IntegrityError:
        # Roll back FIRST: the failed flush poisoned this
        # transaction (the error surfaces while begin_nested()
        # takes its snapshot, before the savepoint exists), and
        # even reading deal.id for the log line raises
        # PendingRollbackError until the rollback lands. Then
        # re-fetch the winner's row. The concurrent release that
        # won is doing the same work.
        db.session.rollback()
        logger.info(
            'Group buy payout creation raced for deal %s '
            'contribution %s — using existing row',
            deal.id, contribution.id)
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller',
            contribution_id=contribution.id).first()
        if payout is None:
            raise
    return payout


def release_group_buy_escrow(deal):
    """Release a pooled deal (group buy, event, collection), one
    contribution at a time: capture each held share's
    PaymentIntent in full (share + 3% fee), then transfer the
    organizer's net to their Connect account. A contribution with
    an open dispute is SKIPPED — its money stays frozen while
    the others release. A single contribution's capture/transfer
    failure never completes the deal or strands the others: the
    failed payout stays failed and retryable (sweep, onboarding
    hook, payouts page), the contribution stays held, and the
    deal completes only once every contribution is terminal and
    every payout completed (see _maybe_complete_deal). A capture
    that fails because the hold itself is gone (expired /
    canceled) cancels that share instead — there is nothing to
    capture and nothing to refund, so the share drops out rather
    than blocking the deal, and its payout row is removed (see
    below). A partial release notifies the participants whose
    shares just released — they hear about it now, not only
    if/when the deal completes.
    Returns (ok, message). Does not commit."""
    if deal.status in ('refunded', 'cancelled', 'completed'):
        return False, _('This deal can no longer be paid out.')
    if deal.status != 'awaiting_confirmation':
        # Shares release only after the organizer marks delivered
        # / the event happened / the collection closed: a manual
        # retry (which bypasses the confirmation gate) must never
        # pay an active deal out early. Payout rows only exist
        # after a release attempt anyway, so this is defense in
        # depth, not the only guard.
        _not_ready = {
            'group_buy': _(
                'This group buy has not been marked delivered yet.'),
            'event': _(
                'This event has not been marked as happened yet.'),
            'collection': _('This collection has not closed yet.'),
        }
        return False, _not_ready.get(
            deal.kind,
            _('This group buy has not been marked delivered yet.'))
    held = DealContribution.query.filter_by(
        deal_id=deal.id, status='held').order_by(
        DealContribution.created_at).all()
    if not held:
        if _maybe_complete_deal(deal):
            if deal.status == 'refunded':
                # Every share died before release (all holds
                # uncapturable): _maybe_complete_deal ended the
                # buy refunded, not paid out — say so, instead of
                # reporting a payout that never happened.
                return True, _pooled_msg(
                    deal,
                    _('No shares could be paid — the deal was '
                      'refunded.'),
                    _('No tickets could be paid — the deal was '
                      'refunded.'),
                    _('No contributions could be paid — the deal was '
                      'refunded.'))
            return True, _('Payout completed.')
        # No held shares left but a payout still failed/pending:
        # report failure, not success — claiming success here
        # made the sweep list the deal as released and the retry
        # path report success while money was still owed, so the
        # deal looped forever.
        stuck = []
        for payout in DealPayout.query.filter_by(
                deal_id=deal.id).all():
            if payout.status not in ('failed', 'pending'):
                continue
            if payout.contribution_id:
                share = db.session.get(
                    DealContribution, payout.contribution_id)
                if (share is not None
                        and share.status in ('cancelled', 'refunded')):
                    continue
            stuck.append(payout)
        if stuck:
            return False, _(
                'A payout is still waiting — the release did not '
                'complete.')
        return True, _pooled_msg(
            deal,
            _('No held shares to release.'),
            _('No held tickets to release.'),
            _('No held contributions to release.'))
    open_disputes = DealDispute.query.filter_by(
        deal_id=deal.id).filter(
        DealDispute.status.in_(['open', 'under_review'])).all()
    disputed_ids = {
        d.contribution_id for d in open_disputes if d.contribution_id
    }
    releasable = [c for c in held if c.id not in disputed_ids]
    if not releasable:
        return False, _pooled_msg(
            deal,
            _('Every held share is frozen by an open dispute.'),
            _('Every held ticket is frozen by an open dispute.'),
            _('Every held contribution is frozen by an open '
              'dispute.'))
    if not stripe_enabled():
        for contribution in releasable:
            payout = _find_or_create_group_buy_payout(deal, contribution)
            if payout is not None:
                payout.failure_reason = 'Payments are currently disabled.'
        return False, _('Payments are currently disabled.')
    account = ConnectAccount.query.filter_by(
        user_id=deal.poster_id).first()
    if not account or not account.is_ready:
        for contribution in releasable:
            payout = _find_or_create_group_buy_payout(deal, contribution)
            if payout is not None:
                payout.failure_reason = (
                    'Awaiting payout setup '
                    '(Stripe Connect onboarding not complete).'
                )
        _payout_waiting = {
            'group_buy': (
                _('Your group buy payout is waiting on payout setup'),
                _('Your group buy was delivered, but your payout is on '
                  'hold until you finish setting up Stripe payouts.')),
            'event': (
                _('Your event payout is waiting on payout setup'),
                _('Your event happened, but your payout is on hold '
                  'until you finish setting up Stripe payouts.')),
            'collection': (
                _('Your collection payout is waiting on payout setup'),
                _('Your collection closed, but your payout is on hold '
                  'until you finish setting up Stripe payouts.')),
        }.get(deal.kind, (
            _('Your group buy payout is waiting on payout setup'),
            _('Your group buy was delivered, but your payout is on '
              'hold until you finish setting up Stripe payouts.')))
        notify(
            deal.poster_id, 'payout_pending',
            _payout_waiting[0], _payout_waiting[1],
            link_url='/payments/connect',
        )
        return False, _('The organizer has not completed payout setup yet.')
    to_transfer = []
    for contribution in releasable:
        payout = _find_or_create_group_buy_payout(deal, contribution)
        if payout is None:
            continue
        if payout.status in ('pending', 'failed'):
            to_transfer.append((contribution, payout))
    if not to_transfer:
        if _maybe_complete_deal(deal):
            return True, _('Payout completed.')
        return True, _('Payout already in progress.')
    succeeded = []
    first_error = None
    for contribution, payout in to_transfer:
        if not contribution.stripe_payment_intent:
            _no_payment = _pooled_msg(
                deal,
                'No payment was secured for this share.',
                'No payment was secured for this ticket.',
                'No payment was secured for this contribution.')
            payout.failure_reason = _no_payment
            payout.set_status('failed')
            if first_error is None:
                first_error = _no_payment
            continue
        ok, error = ensure_captured(
            contribution.stripe_payment_intent,
            amount_to_capture=to_cents(
                contribution_capture_total(contribution)),
        )
        if not ok:
            payout.failure_reason = f'Payment capture failed: {error}'
            payout.set_status('failed')
            if _capture_error_is_uncapturable(error):
                # The hold is gone for good (expired / canceled):
                # there is nothing to capture and nothing to
                # refund — the authorization itself is dead. The
                # share drops out so it cannot block the deal;
                # the other shares still release. The payout row
                # for the dead share is removed too — a failed
                # payout that can never complete would otherwise
                # keep _maybe_complete_deal from ever completing
                # the deal once the live shares settle.
                contribution.status = 'cancelled'
                db.session.delete(payout)
                _cancelled_body = {
                    'group_buy': _(
                        'The payment hold expired before the delivery '
                        'was released, so your share was cancelled '
                        'and you were not charged.'),
                    'event': _(
                        'The payment hold expired before the event '
                        'was released, so your ticket was cancelled '
                        'and you were not charged.'),
                    'collection': _(
                        'The payment hold expired before the '
                        'collection was released, so your '
                        'contribution was cancelled and you were not '
                        'charged.'),
                }.get(deal.kind, _(
                    'The payment hold expired before the delivery '
                    'was released, so your share was cancelled '
                    'and you were not charged.'))
                notify(
                    contribution.contributor_id, 'deal_cancelled',
                    _pooled_msg(
                        deal,
                        _('Your group buy share was cancelled: '
                          '"%(title)s"', title=deal.title),
                        _('Your event ticket was cancelled: '
                          '"%(title)s"', title=deal.title),
                        _('Your collection contribution was cancelled: '
                          '"%(title)s"', title=deal.title)),
                    _cancelled_body,
                    link_url=_deal_link_url(deal), send_email=True,
                )
            if first_error is None:
                first_error = error
            continue
        if payout.captured_at is None:
            payout.captured_at = utc_now()
        transfer_key = f'deal-payout-{payout.id}'
        if payout.stripe_transfer_id:
            transfer_key = (
                f'deal-payout-{payout.id}-{payout.stripe_transfer_id}'
            )
        try:
            transfer = stripe.Transfer.create(
                amount=to_cents(payout.amount),
                currency=CURRENCY,
                destination=account.stripe_account_id,
                source_transaction=contribution.stripe_payment_intent,
                metadata={
                    'deal_id': deal.id, 'payout_id': payout.id,
                    'contribution_id': contribution.id,
                },
                idempotency_key=transfer_key,
            )
        except stripe.error.StripeError as exc:
            payout.failure_reason = f'Transfer failed after capture: {exc}'
            payout.set_status('failed')
            if first_error is None:
                first_error = exc
            continue
        from utils.payments import _stripe_get
        payout.stripe_transfer_id = _stripe_get(transfer, 'id')
        payout.failure_reason = None
        payout.set_status('processing')
        contribution.status = 'released'
        succeeded.append((contribution, payout))
    if not succeeded:
        return False, _('Transfer failed: %(error)s', error=first_error)
    # The deal only completes once EVERY payout is completed — a
    # transfer still processing leaves it in
    # awaiting_confirmation until the transfer lands or the retry
    # runs (same rule as _maybe_complete_deal for single deals).
    if _maybe_complete_deal(deal):
        return True, _('Payout completed.')
    # Partial release: the deal stays open (a share frozen by a
    # dispute, or a transfer still processing), but the shares
    # that DID release just paid out — tell those participants
    # now instead of leaving them silent until/unless the deal
    # completes. (A completed deal already notified every
    # participant through _maybe_complete_deal.)
    for contribution, _payout in succeeded:
        notify(
            contribution.contributor_id, 'deal_paid',
            _pooled_msg(
                deal,
                _('Your group buy share was released: "%(title)s"',
                  title=deal.title),
                _('Your event ticket was released: "%(title)s"',
                  title=deal.title),
                _('Your collection contribution was released: '
                  '"%(title)s"', title=deal.title)),
            _pooled_msg(
                deal,
                _('Your share was released to the organizer.'),
                _('Your ticket was released to the organizer.'),
                _('Your contribution was released to the organizer.')),
            actor_id=deal.poster_id, link_url=_deal_link_url(deal),
            send_email=True,
        )
    return True, _('Payout in progress.')


def _refused_if_transfer_drawn(payment_intent_id, drawn_message):
    """The refund guard every refund path runs before refunding a
    SUCCEEDED PaymentIntent: a capture that landed is not proof
    the money is still there — the release may have crashed after
    Transfer.create, leaving a transfer at Stripe and no payout
    row in the database. Refunding the full capture then would
    double-pay (poster refunded, provider keeps the transfer).
    Returns the refusal message when the refund must NOT proceed
    (a transfer already drew on the charge, or Stripe could not
    be reached to check — fail closed), or None when the refund
    may proceed (nothing drew on the charge). Callers return the
    message as their error WITHOUT mutating anything, so the
    deal stays in its pre-attempt state and the transfer.paid
    webhook's orphan reconciliation can complete the books when
    it arrives. A PI that was never captured needs no check —
    callers only run this on the succeeded branch."""
    from utils.payments import charge_transferred_cents
    transferred = charge_transferred_cents(payment_intent_id)
    if transferred is None:
        return _(
            'Could not verify whether a payout is in progress — '
            'nothing was refunded. Try again.')
    if transferred > 0:
        return drawn_message
    return None


def _release_contribution_hold(contribution, deal=None):
    """Move one held share's money back to its participant: cancel
    the uncaptured hold, or refund the captured payment in full
    (share + 3% fee — exactly what the participant paid). A
    succeeded PI is refunded only when no transfer already drew
    on the charge (see _refused_if_transfer_drawn) — the release
    may have crashed after the transfer landed. Sets the
    contribution 'refunded'. Returns (ok, error). Fails
    closed when Stripe cannot be reached — nothing is mutated.
    No deal bookkeeping, no notifications: the caller owns those
    (see refund_contribution / cancel_deal). Does not commit."""
    if contribution.status != 'held':
        if deal is None:
            return False, _('This share is not held.')
        return False, _pooled_msg(
            deal,
            _('This share is not held.'),
            _('This ticket is not held.'),
            _('This contribution is not held.'))
    if not contribution.stripe_payment_intent:
        contribution.status = 'refunded'
        return True, None
    from utils.payments import payment_intent_status
    status = payment_intent_status(contribution.stripe_payment_intent)
    if status is None:
        # Stripe is unreachable: fail closed — report failure and
        # mutate nothing (mirrors refund_deal).
        return False, _(
            'Could not reach Stripe to check the payment — nothing '
            'was refunded. Try again.')
    if status == 'succeeded':
        # A succeeded PI is not proof the money is still there:
        # the release may have crashed after the transfer landed.
        # Refuse the refund while a transfer is outstanding (or
        # while Stripe cannot be reached to check) — the
        # transfer.paid webhook reconciles the share when it
        # arrives, and the organizer can retry the cancel then.
        if deal is not None:
            drawn_message = _pooled_msg(
                deal,
                _('A payout for this share is already in progress '
                  '— it cannot be refunded right now.'),
                _('A payout for this ticket is already in progress '
                  '— it cannot be refunded right now.'),
                _('A payout for this contribution is already in '
                  'progress — it cannot be refunded right now.'))
        else:
            drawn_message = _(
                'A payout for this share is already in progress — '
                'it cannot be refunded right now.')
        refusal = _refused_if_transfer_drawn(
            contribution.stripe_payment_intent, drawn_message)
        if refusal:
            return False, refusal
        _refund_id, error = create_refund(
            contribution.stripe_payment_intent,
            to_cents(contribution_capture_total(contribution)),
        )
        if error:
            return False, _('Refund failed: %(error)s', error=error)
    elif status != 'canceled':
        ok, error = cancel_authorization(contribution.stripe_payment_intent)
        if not ok:
            return False, _('Could not release the hold: %(error)s', error=error)
    contribution.status = 'refunded'
    return True, None


def _group_buy_settle_after_refund(deal):
    """Deal bookkeeping after one pooled-deal share was refunded
    (group buy, event, collection): when no held shares remain
    the deal no longer claims money held; when EVERY share was
    refunded (or cancelled) and none was ever released, the deal
    ends refunded; otherwise, when the remaining shares already
    paid out, the deal may complete.
    Does not commit."""
    held = DealContribution.query.filter_by(
        deal_id=deal.id, status='held').count()
    if held == 0:
        deal.payment_status = 'unsecured'
    contributions = DealContribution.query.filter_by(
        deal_id=deal.id).all()
    if not contributions:
        return
    if all(c.status in ('refunded', 'cancelled')
           for c in contributions):
        if deal.status in ('active', 'awaiting_confirmation', 'disputed'):
            deal.payment_status = 'refunded'
            deal.set_status('refunded')
        return
    _maybe_complete_deal(deal)


def refund_contribution(deal, contribution, actor_id=None):
    """Refund one pooled-deal share in full (an upheld dispute,
    or the organizer cancelling): the participant gets back
    exactly share + 3% fee. Returns (ok, message). Does not
    commit."""
    if contribution.status != 'held':
        return False, _pooled_msg(
            deal,
            _('This share is not held.'),
            _('This ticket is not held.'),
            _('This contribution is not held.'))
    ok, error = _release_contribution_hold(contribution, deal)
    if not ok:
        return False, error
    notify(
        contribution.contributor_id, 'deal_refunded',
        _pooled_msg(
            deal,
            _('Your group buy share was refunded: "%(title)s"',
              title=deal.title),
            _('Your event ticket was refunded: "%(title)s"',
              title=deal.title),
            _('Your collection contribution was refunded: '
              '"%(title)s"', title=deal.title)),
        _pooled_msg(
            deal,
            _('Your share was refunded in full.'),
            _('Your ticket was refunded in full.'),
            _('Your contribution was refunded in full.')),
        actor_id=actor_id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    notify(
        deal.poster_id, 'deal_refunded',
        _pooled_msg(
            deal,
            _('A group buy share was refunded: "%(title)s"',
              title=deal.title),
            _('An event ticket was refunded: "%(title)s"',
              title=deal.title),
            _('A collection contribution was refunded: "%(title)s"',
              title=deal.title)),
        _pooled_msg(
            deal,
            _("One participant's share was refunded."),
            _("One attendee's ticket was refunded."),
            _("One contributor's contribution was refunded.")),
        actor_id=actor_id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    _group_buy_settle_after_refund(deal)
    _refunded = {
        'group_buy': _('Share refunded.'),
        'event': _('Ticket refunded.'),
        'collection': _('Contribution refunded.'),
    }
    return True, _refunded.get(deal.kind, _('Share refunded.'))


# ---------------------------------------------------------------------------
# Milestone jobs (Phase 5)
# ---------------------------------------------------------------------------

def validate_milestone_set(price, milestones):
    """Validate a milestone job's steps: 2–5 steps, each with a
    non-blank title and at least $5, and the step amounts must
    add up to the total price EXACTLY — a mismatch is refused,
    never silently adjusted.
    ``milestones`` is a list of DealMilestone rows or (title,
    amount) pairs. Raises ValueError. Returns the amounts as
    Decimals. The post form validates the same rules first (with
    field errors); this is the backstop fund_deal runs before
    funding, so a bad set can never be funded even if the form
    was bypassed."""
    amounts = []
    titles = []
    for item in milestones:
        if isinstance(item, (tuple, list)):
            title, amount = item[0], item[1]
        else:
            title, amount = item.title, item.amount
        titles.append(title)
        amounts.append(
            Decimal(str(amount)) if amount is not None else None)
    if len(amounts) < MIN_MILESTONE_COUNT:
        raise ValueError(_(
            'A milestone job needs at least %(count)s steps — a '
            'one-step job is a gig, post it as one.',
            count=MIN_MILESTONE_COUNT))
    if len(amounts) > MAX_MILESTONE_COUNT:
        raise ValueError(_(
            'A milestone job has at most %(count)s steps.',
            count=MAX_MILESTONE_COUNT))
    for amount in amounts:
        if amount is None or amount < MIN_MILESTONE_AMOUNT_CAD:
            raise ValueError(_(
                'Each milestone step needs at least $%(floor)s.',
                floor=MIN_MILESTONE_AMOUNT_CAD))
    for title in titles:
        # A blank / whitespace-only title passes the counts and
        # amounts checks above — and the form checks titles too,
        # but this backstop must never let a nameless step hold
        # money (the detail checklist would show an empty step).
        if not (title or '').strip():
            raise ValueError(_(
                'Each milestone step needs a title.'))
    total = sum(amounts, Decimal('0'))
    price = Decimal(str(price or 0))
    if total != price:
        raise ValueError(_(
            'The steps must add up to the total price '
            '($%(total)s of $%(price)s).',
            total=total, price=price))
    return amounts


def current_milestone(deal):
    """The step in progress: the earliest milestone still
    awaiting funding, pending or awaiting confirmation, in
    posting order. None when every step is released, refunded or
    cancelled. Steps are strictly sequential — only this one has
    action buttons. A step awaiting funding IS current (it is the
    step the poster still has to fund); a funded pending step is
    current too (the provider can mark it done); later pending
    steps wait their turn."""
    return DealMilestone.query.filter_by(
        deal_id=deal.id).filter(
        DealMilestone.status.in_(
            ['awaiting_funding', 'pending',
             'awaiting_confirmation'])).order_by(
        DealMilestone.sort_order,
        DealMilestone.created_at).first()


def milestone_released_total(deal):
    """The money already paid out across released steps."""
    total = db.session.query(
        db.func.coalesce(db.func.sum(DealMilestone.amount), 0)
    ).filter(
        DealMilestone.deal_id == deal.id,
        DealMilestone.status == 'released',
    ).scalar()
    return Decimal(str(total or 0))


def _cancel_unfinished_milestones(deal):
    """Cancel every step that never paid out (awaiting funding,
    pending or awaiting confirmation). Released steps stay
    released — never clawed back. Does not commit."""
    for milestone in DealMilestone.query.filter_by(
            deal_id=deal.id).filter(
            DealMilestone.status.in_(
                ['awaiting_funding', 'pending',
                 'awaiting_confirmation'])).all():
        milestone.status = 'cancelled'


def _cancel_current_step_hold(deal):
    """Release the CURRENT step's hold back to the poster, if one
    is held: cancel the uncaptured authorization, or refund the
    captured payment (the step's amount — a step's PI is captured
    only by its own release). A succeeded PI is NOT proof the
    money is still there: the release may have crashed after
    Transfer.create, so the refund is refused while a transfer
    already drew on the charge (see _refused_if_transfer_drawn)
    — the transfer.paid webhook reconciles the step when it
    arrives. The step's PI reference is cleared when the hold is
    released (or was already gone); a refused refund leaves it
    in place so the reconciliation can complete. Returns
    (held_released, error): held_released is True when money
    actually moved back to the poster (a hold was cancelled or
    a capture refunded), False when nothing was held at all
    (the current step was unfunded, or its hold was already
    gone). Fails closed when Stripe cannot be reached. Only the
    current step can hold money — future steps are never funded.
    Does not commit."""
    from utils.payments import payment_intent_status

    current = current_milestone(deal)
    if current is None or not current.payment_intent_id:
        return False, None
    payment_intent = current.payment_intent_id
    status = payment_intent_status(payment_intent)
    if status is None:
        return False, _(
            'Could not reach Stripe to check the payment — nothing '
            'was refunded. Try again.')
    if status == 'succeeded':
        # A succeeded PI here does NOT mean the capture landed
        # but the transfer never did — the release may have
        # crashed after Transfer.create, leaving the provider
        # paid at Stripe with no payout row in the database.
        # Refuse the refund while a transfer is outstanding (or
        # while Stripe cannot be reached to check): the
        # transfer.paid webhook reconciles the step when it
        # arrives, and the poster can retry the cancel then.
        refusal = _refused_if_transfer_drawn(
            payment_intent,
            _('A payout for this step is already in progress — '
              'it cannot be refunded right now.'))
        if refusal:
            return False, refusal
        _refund_id, error = create_refund(
            payment_intent, to_cents(current.amount))
        if error:
            return False, _('Refund failed: %(error)s', error=error)
        current.payment_intent_id = None
        return True, None
    if status == 'canceled':
        current.payment_intent_id = None
        return False, None
    ok, error = cancel_authorization(payment_intent)
    if not ok:
        return False, _('Could not release the hold: %(error)s', error=error)
    current.payment_intent_id = None
    return True, None


def _advance_milestone_step(deal):
    """Make the next step current: the earliest still-pending
    step becomes 'awaiting_funding' and the poster is told to
    fund it ("Fund step N ($X)" — in-app + email). Called when
    the provider takes the job (step 1) and when a step releases
    (the next step). Future steps stay 'pending' until their
    turn — they are never funded early. Returns the step made
    current, or None when no step is left. Does not commit."""
    step = DealMilestone.query.filter_by(
        deal_id=deal.id, status='pending').order_by(
        DealMilestone.sort_order,
        DealMilestone.created_at).first()
    if step is None:
        return None
    step.status = 'awaiting_funding'
    number = (step.sort_order or 0) + 1
    notify(
        deal.poster_id, 'deal_funded',
        _('Fund step %(number)s: "%(title)s"',
          number=number, title=deal.title),
        _('Step %(number)s ("%(step)s", %(amount)s) is ready — '
          'fund it to let the provider start work. Only this '
          'step is charged now; later steps are funded when '
          'their turn comes.',
          number=number, step=step.title,
          amount=f'${step.amount:,.2f}'),
        link_url=_deal_link_url(deal), send_email=True,
    )
    return step


def _return_step_to_funding(deal, milestone):
    """A step's hold died (expired, or uncapturable at release):
    the step goes back to 'awaiting_funding' with its dead PI
    reference cleared, its 3-day clock cleared, and both sides
    are told the poster has to fund the step again (a new hold).
    The deal is NOT cancelled — the step can be funded again and
    proceeds normally. Does not commit."""
    milestone.payment_intent_id = None
    milestone.auto_release_at = None
    milestone.status = 'awaiting_funding'
    number = (milestone.sort_order or 0) + 1
    notify(
        deal.poster_id, 'deal_funded',
        _('Fund step %(number)s again: "%(title)s"',
          number=number, title=deal.title),
        _('The hold for step %(number)s ("%(step)s") could no '
          'longer be used, so it was released — fund the step '
          'again to let the provider continue. You were not '
          'charged for the expired hold.',
          number=number, step=milestone.title),
        link_url=_deal_link_url(deal), send_email=True,
    )
    if deal.fulfiller_id:
        notify(
            deal.fulfiller_id, 'deal_funded',
            _('Step %(number)s needs funding again: "%(title)s"',
              number=number, title=deal.title),
            _('The hold for step %(number)s ("%(step)s") expired '
              'before it could be released — the poster has been '
              'asked to fund it again, and you can continue once '
              'it is funded.',
              number=number, step=milestone.title),
            link_url=_deal_link_url(deal), send_email=True,
        )


def _find_or_create_milestone_payout(deal, milestone):
    """The provider's DealPayout for one milestone step (kind
    'seller', scoped to the milestone), creating it once. The
    split is the gig split of the step alone: Stripe's fee comes
    off the step amount, the platform keeps 5% of the remainder,
    the provider keeps the rest. $50 -> provider $45.84,
    platform $2.41. One payout row per step — a step never reuses
    another step's row (see the milestone_id uniqueness).
    Returns None when the step leaves the provider nothing."""
    from sqlalchemy.exc import IntegrityError

    payout = DealPayout.query.filter_by(
        deal_id=deal.id, kind='seller',
        milestone_id=milestone.id).first()
    if payout is not None:
        return payout
    _base, platform_fee, provider_net = compute_deal_split(
        milestone.amount)
    if provider_net <= 0:
        return None
    payout = DealPayout(
        deal_id=deal.id, recipient_id=deal.fulfiller_id,
        kind='seller', milestone_id=milestone.id,
        gross_amount=milestone.amount,
        platform_fee=platform_fee, amount=provider_net,
        currency=DEFAULT_CURRENCY, method='stripe', status='pending',
    )
    db.session.add(payout)
    # A concurrent release can create the same row first and hit
    # the (deal, kind, contribution, milestone) unique constraint
    # — same pattern as _find_or_create_group_buy_payout: roll
    # back to the savepoint and re-fetch the winner.
    try:
        with db.session.begin_nested():
            db.session.flush()
    except IntegrityError:
        db.session.rollback()
        logger.info(
            'Milestone payout creation raced for deal %s '
            'milestone %s — using existing row',
            deal.id, milestone.id)
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller',
            milestone_id=milestone.id).first()
        if payout is None:
            raise
    return payout


def fund_milestone_step(deal, milestone, success_url, cancel_url):
    """Create the manual-capture Checkout session for ONE step's
    hold: the step amount + the 3% transaction fee (the poster
    pays $51.50 for a $50 step). Only the CURRENT step, while it
    is awaiting funding, can be funded — a future step is never
    charged early, and a funded step never holds twice. The
    metadata carries the milestone id, so the webhook secures
    that step (see mark_milestone_secured). The idempotency key
    is scoped to the step, so a double-click never creates a
    second hold for the same step. At release only the step
    amount is captured — the 3% remainder auto-releases back to
    the poster (see release_milestone_escrow). The 3% fee is
    deterministic from the step amount, so it is not stored on
    the milestone row. Returns the Checkout URL (None when
    Stripe is unavailable). Does not commit."""
    if deal.kind != 'milestone':
        raise ValueError(_(
            'Only a milestone step can be funded this way.'))
    if deal.status != 'active':
        raise ValueError(_(
            'This deal is not in progress.'))
    if milestone is None or milestone.deal_id != deal.id:
        raise ValueError(_('This step was not found.'))
    current = current_milestone(deal)
    if current is None or current.id != milestone.id:
        raise ValueError(_(
            'Finish the current step first — steps pay out in order.'))
    if milestone.status != 'awaiting_funding':
        raise ValueError(_(
            'This step is already funded.'))
    total, _fee = contribution_checkout_total(milestone.amount)
    metadata = {
        'deal_id': deal.id,
        'milestone_id': milestone.id,
    }
    url = create_checkout_session(
        success_url, cancel_url, to_cents(total),
        f'Paid2Match milestone step: {deal.title} — {milestone.title}',
        metadata=metadata,
        capture_method='manual',
        idempotency_key=(
            f'deal-{deal.id}-milestone-{milestone.id}-'
            f'{to_cents(total)}'),
    )
    return url


def mark_milestone_secured(deal, milestone, payment_intent):
    """Webhook fulfillment for one milestone step's hold: a
    completed Checkout session marks the step funded (status
    'pending' — workable) and records the step's PaymentIntent.
    Idempotent — a redelivered event finds the step already
    funded with the same PaymentIntent and changes nothing. Only
    the current step, while awaiting funding, on an active deal
    can be secured: a late checkout (the deal cancelled /
    refunded / completed, or the step already funded by another
    session) has its authorization cancelled at once, like
    mark_deal_secured — otherwise the hold orphans. The poster
    must be a real, active user. The provider is notified the
    step is funded and work can start. Does not commit."""
    # Lock both rows and re-read them (same pattern as
    # mark_contribution_secured), so two overlapping webhook
    # events for the same step cannot both see it awaiting
    # funding and both win.
    if deal.id:
        db.session.execute(
            select(Deal).where(Deal.id == deal.id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalars().first()
    if milestone.id:
        db.session.execute(
            select(DealMilestone).where(
                DealMilestone.id == milestone.id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalars().first()
    if deal.kind != 'milestone':
        logger.warning(
            'Milestone checkout for non-milestone deal %s — '
            'cancelling authorization', deal.id)
        if payment_intent:
            ok, error = cancel_authorization(payment_intent)
            if not ok:
                _record_orphaned_payment_intent(
                    deal, payment_intent, error)
        return False
    poster = db.session.get(User, str(deal.poster_id))
    if poster is None or not getattr(poster, 'is_active', True):
        # A checkout naming a deleted or deactivated poster never
        # secures the step — free the money instead.
        logger.warning(
            'Milestone checkout for deal %s: invalid poster %s — '
            'cancelling authorization',
            deal.id, deal.poster_id)
        if payment_intent and payment_intent != milestone.payment_intent_id:
            ok, error = cancel_authorization(payment_intent)
            if not ok:
                _record_orphaned_payment_intent(
                    deal, payment_intent, error)
        return False
    if (milestone.status == 'pending'
            and milestone.payment_intent_id == payment_intent):
        return True
    if (milestone.status != 'awaiting_funding'
            or deal.status != 'active'
            or milestone.deal_id != deal.id):
        # Late / duplicate checkout — free the money now. The one
        # exception is a redelivery of the SAME checkout that
        # already secured this step (handled above): its
        # PaymentIntent IS the escrow hold.
        if payment_intent and payment_intent != milestone.payment_intent_id:
            ok, error = cancel_authorization(payment_intent)
            if not ok:
                _record_orphaned_payment_intent(
                    deal, payment_intent, error)
        return False
    # The PI must be THIS step's hold: a live manual-capture
    # authorization for exactly the step amount + 3%. A crossed
    # PI (another step's hold, already captured) or a wrong-amount
    # PI was recorded blindly before and only caught later by the
    # loud guard at release — verify it here instead, free the
    # money when it does not match, and never record the PI.
    # The check fires only on a positively reported mismatch: a
    # status other than requires_capture, or an authorized amount
    # that is present and differs. An amount Stripe does not
    # report cannot be verified — proceed (real Stripe always
    # reports amount, so this only fires for test doubles) and
    # let the release-time guard catch a genuine anomaly.
    # When Stripe cannot be reached at all the check cannot run
    # either: proceed as before rather than stranding a
    # legitimate checkout until the webhook redelivers.
    from utils.payments import payment_intent_amounts
    pi_status, pi_amount, _pi_received = payment_intent_amounts(
        payment_intent)
    expected_cents = to_cents(
        contribution_checkout_total(milestone.amount)[0])
    if pi_status is not None and (
            pi_status != 'requires_capture'
            or (pi_amount is not None
                and pi_amount != expected_cents)):
        logger.warning(
            'Milestone checkout for deal %s step %s: PI %s is %s '
            'for %s, expected a requires_capture hold for %s — '
            'cancelling authorization',
            deal.id, milestone.id, payment_intent, pi_status,
            pi_amount, expected_cents)
        if payment_intent:
            ok, error = cancel_authorization(payment_intent)
            if not ok and pi_status != 'succeeded':
                # An already-captured PI is not an orphan: its
                # money already paid another step (a crossed PI),
                # so there is nothing to recover — and recording
                # it would mislead an admin into refunding money
                # that already moved.
                _record_orphaned_payment_intent(
                    deal, payment_intent, error)
        return False
    milestone.status = 'pending'
    milestone.payment_intent_id = payment_intent
    notify(
        deal.fulfiller_id, 'deal_funded',
        _('Step funded: "%(title)s" — %(step)s',
          title=deal.title, step=milestone.title),
        _('The poster funded step "%(step)s" (%(amount)s) — you '
          'can start work on it.',
          step=milestone.title,
          amount=f'${milestone.amount:,.2f}'),
        actor_id=deal.poster_id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    return True


def mark_milestone_done(deal, milestone, user):
    """The provider marks the CURRENT step done: the step enters
    awaiting_confirmation and its 3-day auto-release clock starts.
    Steps are strictly sequential — marking a later step while an
    earlier one is still unpaid is refused, and only the provider
    (the fulfiller) can mark a step done. The step must be FUNDED
    first: an unfunded current step (awaiting_funding) cannot be
    marked done. A hold that expired (or was otherwise cancelled)
    before the step was marked done is caught here: the step
    returns to awaiting_funding for a fresh hold instead of
    starting a 3-day clock on money that can never pay — the deal
    is NOT cancelled. (Stripe unreachable at this check does not
    block the mark: the capture at release surfaces the problem.)
    The deal itself stays 'active' while steps remain; only the
    step carries a clock.
    Returns (ok, message). Does not commit."""
    if deal.kind != 'milestone':
        return False, _('Only a milestone job has steps to mark done.')
    if deal.status != 'active':
        return False, _('This deal is not in progress.')
    if user.id != deal.fulfiller_id:
        return False, _('Only the provider can mark a step done.')
    if milestone is None or milestone.deal_id != deal.id:
        return False, _('This step was not found.')
    current = current_milestone(deal)
    if current is None or current.id != milestone.id:
        return False, _(
            'Finish the current step first — steps pay out in order.')
    if milestone.status == 'awaiting_funding':
        return False, _(
            'This step needs funding first — the poster has not '
            'secured it yet.')
    if milestone.status != 'pending':
        return False, _('This step is already marked done.')
    if not milestone.payment_intent_id:
        # A funded step always carries its hold — no PI means
        # the step was never funded (or its hold was cleared).
        return False, _(
            'This step needs funding first — the poster has not '
            'secured it yet.')
    from utils.payments import payment_intent_status
    pi_status = payment_intent_status(milestone.payment_intent_id)
    if pi_status is not None and pi_status not in (
            'requires_capture', 'succeeded'):
        # The hold died before the work was marked done (expired
        # / cancelled at Stripe) — return the step to funding
        # for a fresh hold instead of starting a clock on money
        # that can never pay. A 'succeeded' PI is NOT dead here:
        # the money was captured, so the step can still release
        # (the release path decides what to do with it).
        _return_step_to_funding(deal, milestone)
        return False, _(
            'The hold for this step expired — the poster has been '
            'asked to fund it again.')
    milestone.status = 'awaiting_confirmation'
    milestone.auto_release_at = utc_now() + deal.auto_release_delay()
    notify_deal_change(
        deal, 'done',
        _('Step done: "%(title)s" — %(step)s',
          title=deal.title, step=milestone.title),
        _('%(name)s marked the step "%(step)s" done — please '
          'confirm it within 3 days.',
          name=user.full_name, step=milestone.title),
        actor_id=user.id,
    )
    return True, _('Step marked done — waiting for the poster to confirm it.')


def confirm_milestone(deal, milestone, user):
    """The poster confirms the current step: its share releases to
    the provider. Only the poster can confirm — the provider
    confirming their own step would pay themselves. Returns (ok,
    message). Does not commit."""
    if deal.kind != 'milestone':
        return False, _('Only a milestone job has steps to confirm.')
    if milestone is None or milestone.deal_id != deal.id:
        return False, _('This step was not found.')
    if milestone.status != 'awaiting_confirmation':
        return False, _('This step is not waiting for confirmation.')
    if user.id != deal.poster_id:
        return False, _('Only the poster can confirm a step.')
    # Steps pay out strictly in order — and two steps can be
    # awaiting at once after a reversal-reopen (step 1's transfer
    # fails after step 2 was marked done, so step 1 returns to
    # awaiting_confirmation while step 2 is awaiting too):
    # confirming step 2 while step 1 is still unpaid would pay
    # the steps out of order. Only the current step confirms
    # (same check mark_milestone_done already has).
    current = current_milestone(deal)
    if current is None or current.id != milestone.id:
        return False, _(
            'Finish the current step first — steps pay out in order.')
    ok, msg = release_milestone_escrow(deal, milestone)
    if ok:
        notify_deal_change(
            deal, 'confirmed',
            _('Step confirmed: "%(title)s" — %(step)s',
              title=deal.title, step=milestone.title),
            _('The poster confirmed the step — its share is being '
              'released.'),
            actor_id=user.id,
        )
        return True, msg
    # The confirmation stands even though the release stalled
    # (e.g. the provider has not finished Connect onboarding) —
    # tell both sides the payout is waiting on setup instead of
    # leaving them guessing (mirrors confirm_deal).
    notify_deal_change(
        deal, 'confirmed',
        _('Step confirmed: "%(title)s" — %(step)s',
          title=deal.title, step=milestone.title),
        _('The poster confirmed the step — the payout is waiting '
          'on payout setup and will go out once that is done.'),
        actor_id=user.id,
    )
    return False, msg


def release_milestone_escrow(deal, milestone):
    """Release ONE milestone step: capture that step's amount off
    the STEP's own hold (its own PaymentIntent — one hold per
    step), then transfer the provider's share to their Connect
    account. The step's PI authorized the step amount + 3%, and
    only the step amount is captured — the 3% remainder
    auto-releases back to the poster on Stripe's clock (the
    partial capture succeeds the PI, as real Stripe does). Only
    the step's amount moves — no other step's hold is touched,
    and a step's PI is captured exactly once: a retry after a
    failed transfer skips the capture (the payout row records
    captured_at) and re-attempts only the transfer. A PI that is
    already succeeded WITHOUT a recorded capture is healed when
    the amount Stripe reports as received equals the step amount
    to the cent (the capture landed but the commit never did),
    and refused loudly otherwise — a dashboard/manual capture of
    a different amount, or an unreadable PI — instead of silently
    pretending the capture worked (the old ensure_captured
    swallowed-success bug — Phase 5 audit M1). An open dispute
    freezes the step; a provider who
    has not finished Connect onboarding waits without blocking
    anything else. A hold that died before release (expired /
    cancelled) returns the step to awaiting_funding for a fresh
    hold instead of cancelling the deal. Idempotent — safe to
    call twice. Returns (ok, message). Does not commit."""
    if deal.kind != 'milestone':
        return False, _('Only a milestone job releases step by step.')
    if deal.status in ('refunded', 'cancelled', 'completed'):
        return False, _('This deal can no longer be paid out.')
    if milestone is None or milestone.deal_id != deal.id:
        return False, _('This step was not found.')
    if milestone.status != 'awaiting_confirmation':
        return False, _('This step is not waiting for confirmation.')
    # Steps pay out strictly in order (same check as
    # confirm_milestone): after a reversal-reopen two steps can
    # be awaiting at once, and releasing the later one while the
    # earlier one is still unpaid would pay out of order. The
    # sweep calls this per overdue step, so a non-current overdue
    # step simply waits for its turn.
    current = current_milestone(deal)
    if current is None or current.id != milestone.id:
        return False, _(
            'Finish the current step first — steps pay out in order.')
    # Row lock: the deal + step rows are locked up front, so a
    # concurrent confirm and sweep cannot both pass the pending
    # check and both issue a transfer — the loser would overwrite
    # the winner's processing payout with a failed one. Same
    # pattern as mark_milestone_secured (deal row first, then the
    # step row).
    if deal.id:
        db.session.execute(
            select(Deal).where(Deal.id == deal.id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalars().first()
    if milestone.id:
        db.session.execute(
            select(DealMilestone).where(
                DealMilestone.id == milestone.id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalars().first()
    open_dispute = DealDispute.query.filter_by(
        deal_id=deal.id, status='open'
    ).first() or DealDispute.query.filter_by(
        deal_id=deal.id, status='under_review'
    ).first()
    if open_dispute is not None:
        return False, _(
            'This deal has an open dispute — the payout is on hold '
            'until the dispute is resolved.'
        )
    payout = _find_or_create_milestone_payout(deal, milestone)
    if payout is None:
        return False, _('This step has nothing to pay out.')
    # Lock the payout row and re-read it: a concurrent release
    # that won the race already moved it to 'processing' — the
    # loser sees that here instead of issuing a second transfer.
    # (On Postgres the lock waits for the winner's commit, then
    # populate_existing refreshes the row; on SQLite the refresh
    # reads the winner's committed state.)
    db.session.execute(
        select(DealPayout).where(
            DealPayout.id == payout.id).with_for_update()
        .execution_options(populate_existing=True)
    ).scalars().first()
    if payout.status not in ('pending', 'failed'):
        if payout.status == 'completed':
            milestone.status = 'released'
            _maybe_complete_deal(deal)
            return True, _('Payout already completed.')
        return True, _('Payout already in progress.')
    if not stripe_enabled():
        payout.failure_reason = 'Payments are currently disabled.'
        return False, _('Payments are currently disabled.')
    account = ConnectAccount.query.filter_by(
        user_id=deal.fulfiller_id).first()
    if not account or not account.is_ready:
        payout.failure_reason = (
            'Awaiting payout setup '
            '(Stripe Connect onboarding not complete).'
        )
        notify(
            deal.fulfiller_id,
            'payout_pending',
            _('Your milestone payout is waiting on payout setup'),
            _('A step was confirmed, but your payout is on hold '
              'until you finish setting up Stripe payouts.'),
            link_url='/payments/connect',
        )
        return False, _('The provider has not completed payout setup yet.')
    if not milestone.payment_intent_id:
        payout.failure_reason = 'No payment was secured for this step.'
        payout.set_status('failed')
        return False, _('No payment was secured for this step.')
    # The step's hold, on its own terms — never the deal-level PI
    # (milestone deals carry no deal-level hold).
    payment_intent = milestone.payment_intent_id
    if payout.captured_at is None:
        # First capture attempt for this step: check the hold's
        # live state BEFORE capturing.
        from utils.payments import payment_intent_status
        pi_status = payment_intent_status(payment_intent)
        if pi_status is None:
            payout.failure_reason = (
                'Could not reach Stripe to check the payment.')
            payout.set_status('failed')
            return False, _(
                'Could not reach Stripe to check the payment — '
                'nothing was released. Try again.')
        if pi_status == 'succeeded':
            # The capture landed at Stripe but the record of it
            # did not (a crash between the capture and the commit
            # — deploy restart / worker kill in the transfer +
            # notify + commit window): the step would otherwise
            # refuse every retry forever. Heal it ONLY when the
            # capture provably belongs to THIS step — the amount
            # Stripe reports as received equals the step amount
            # to the cent. A dashboard/manual capture of a
            # different amount (or a PI Stripe cannot report on)
            # still refuses loudly below: that money is not this
            # step's, and transferring against it would over-pay
            # or pay the wrong step. Stripe's own charge-balance
            # check still blocks any over-transfer on the healed
            # path, and the orphan-transfer reconciliation in
            # utils.payments covers the crash window where the
            # transfer itself already landed.
            from utils.payments import payment_intent_amounts
            _pi_status, _pi_amount, amount_received = (
                payment_intent_amounts(payment_intent))
            if (amount_received is not None
                    and amount_received
                    == to_cents(milestone.amount)):
                payout.captured_at = utc_now()
                payout.failure_reason = None
            else:
                payout.failure_reason = (
                    'This step\'s payment was already captured.')
                payout.set_status('failed')
                return False, _(
                    'This step\'s payment was already captured — the '
                    'payout cannot be released automatically. Please '
                    'contact support.')
        elif pi_status != 'requires_capture':
            # The hold died before release (expired / cancelled)
            # — return the step to funding for a fresh hold
            # instead of cancelling the deal or retrying forever.
            _return_step_to_funding(deal, milestone)
            payout.failure_reason = (
                f'Payment hold {pi_status} — step returned to funding.')
            payout.set_status('failed')
            return False, _(
                'The hold for this step expired — the poster has '
                'been asked to fund it again.')
        else:
            ok, error = ensure_captured(
                payment_intent,
                amount_to_capture=to_cents(milestone.amount),
            )
            if not ok:
                payout.failure_reason = f'Payment capture failed: {error}'
                payout.set_status('failed')
                if _capture_error_is_uncapturable(error):
                    # The hold is gone for good (expired / canceled)
                    # — return the step to funding for a fresh hold
                    # instead of cancelling the deal.
                    _return_step_to_funding(deal, milestone)
                    return False, _(
                        'The hold for this step expired — the poster '
                        'has been asked to fund it again.')
                return False, _(
                    'Payment capture failed: %(error)s', error=error)
            payout.captured_at = utc_now()
    # else: captured_at is set — a previous attempt captured the
    # step's hold but the transfer failed. The money is in the
    # platform account: skip the capture (a step's PI captures
    # exactly once) and re-attempt only the transfer.
    transfer_key = f'deal-payout-{payout.id}'
    if payout.stripe_transfer_id:
        transfer_key = (
            f'deal-payout-{payout.id}-{payout.stripe_transfer_id}'
        )
    try:
        transfer = stripe.Transfer.create(
            amount=to_cents(payout.amount),
            currency=CURRENCY,
            destination=account.stripe_account_id,
            source_transaction=payment_intent,
            metadata={
                'deal_id': deal.id, 'payout_id': payout.id,
                'milestone_id': milestone.id,
            },
            idempotency_key=transfer_key,
        )
    except stripe.error.StripeError as exc:
        payout.failure_reason = f'Transfer failed after capture: {exc}'
        payout.set_status('failed')
        return False, _('Transfer failed: %(error)s', error=exc)
    from utils.payments import _stripe_get
    payout.stripe_transfer_id = _stripe_get(transfer, 'id')
    payout.failure_reason = None
    payout.set_status('processing')
    milestone.status = 'released'
    # The next step becomes current now — the poster funds it
    # while this step's transfer is still processing, so no time
    # is lost between steps. (The deal only completes once EVERY
    # step is released AND its payout completed — see
    # _maybe_complete_deal — so advancing here can never complete
    # the deal early.)
    _advance_milestone_step(deal)
    # The deal only completes once EVERY step is released AND its
    # payout completed — a transfer still processing leaves it
    # active until the transfer lands or the retry runs (same rule
    # as _maybe_complete_deal for single deals).
    if _maybe_complete_deal(deal):
        return True, _('Payout completed.')
    notify(
        deal.fulfiller_id, 'deal_paid',
        _('Step released: "%(title)s" — %(step)s',
          title=deal.title, step=milestone.title),
        _('The step "%(step)s" was released to you: %(amount)s.',
          step=milestone.title,
          amount=f'${milestone.amount:,.2f}'),
        actor_id=deal.poster_id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    notify(
        deal.poster_id, 'deal_paid',
        _('Step released: "%(title)s" — %(step)s',
          title=deal.title, step=milestone.title),
        _('The step "%(step)s" was released to the provider.',
          step=milestone.title),
        actor_id=deal.poster_id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    return True, _('Payout in progress.')


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

def validate_deal_referrer(deal, referrer_id, taker_id):
    """Validate a referrer attached to a gig take (Phase 1). The
    referrer comes from a signed share link (?ref=<token>, carried
    in the session across sign-in like the ?g= group code).
    Returns (referrer_user, None) when valid, (None, None) when
    there is no referrer or the referrer cannot be used.

    FAIL-OPEN by design: an unresolvable referrer (deleted
    account, stale stash), a self-referrer, the poster, a
    deactivated user, or a gig with no reward is treated as
    ABSENT — the take proceeds with no referrer and no reward
    paid — instead of failing the take. A bad referral link must
    never block a legitimate deal. A deal gains a referrer only
    once — take_deal runs only while fulfiller_id is None, so a
    second take cannot overwrite one."""
    if not referrer_id:
        return None, None
    if deal.kind != 'gig':
        # No referrer flow on other kinds (a referral-kind deal's
        # taker IS its referrer) — a stray ?ref= never blocks the
        # take, it is simply ignored.
        return None, None
    if not deal.referral_reward or Decimal(str(deal.referral_reward)) <= 0:
        # No reward to earn — the take stores no referrer.
        return None, None
    referrer = db.session.get(User, str(referrer_id))
    if referrer is None:
        return None, None
    if not getattr(referrer, 'is_active', True):
        # A deactivated user cannot earn a referral.
        return None, None
    if referrer.id == deal.poster_id:
        return None, None
    if referrer.id == taker_id:
        return None, None
    if deal.referrer_id is not None:
        return None, None
    return referrer, None


def take_deal(deal, user, referrer_id=None):
    """A user takes a held deal: they become the fulfiller (the
    referrer, for a referral-kind deal) and the deal goes active.
    For a gig, ``referrer_id`` (from the ?ref= share link) attaches
    the referrer who earns the referral reward — validated by
    validate_deal_referrer. A sale can NEVER be taken: Buy IS the
    take for a sale (the buyer funds through Checkout and the
    webhook sets them as fulfiller) — taking without paying would
    lock the listing for a buyer who never pays. Returns (ok,
    message). Does not commit."""
    if deal.kind == 'sale':
        return False, _('To buy this item, use the Buy button — paying secures it.')
    if deal.kind == 'group_buy':
        return False, _('To join this group buy, use the Join button — paying secures your share.')
    if deal.kind == 'event':
        return False, _('To join this event, use the Join button — paying secures your ticket.')
    if deal.kind == 'collection':
        return False, _('To contribute to this collection, use the Contribute button — paying secures your contribution.')
    if deal.status != 'held':
        return False, _('This deal is not open to take.')
    if deal.poster_id == user.id:
        return False, _('You cannot take your own deal.')
    if not getattr(user, 'is_active', True):
        # A deactivated account cannot take a deal — login normally
        # blocks them already; this is the engine backstop.
        return False, _('This account cannot take a deal.')
    # Lock the row for the rest of this transaction (SELECT ...
    # FOR UPDATE — a no-op on SQLite, which serializes writers
    # anyway) and re-read it, so two concurrent takes cannot both
    # see fulfiller_id None and both win. The result must be
    # consumed (.scalars().first()) — an unconsumed execute never
    # fetches the row, so populate_existing would never refresh
    # this session's possibly stale object.
    if deal.id:
        db.session.execute(
            select(Deal).where(Deal.id == deal.id).with_for_update()
            .execution_options(populate_existing=True)
        ).scalars().first()
    if deal.fulfiller_id is not None:
        return False, _('This deal already has someone on it.')
    referrer, error = validate_deal_referrer(deal, referrer_id, user.id)
    if error is not None:
        return False, error
    deal.fulfiller_id = user.id
    if deal.kind == 'referral':
        deal.referrer_id = user.id
    elif referrer is not None:
        deal.referrer_id = referrer.id
    deal.set_status('active')
    if deal.kind == 'milestone':
        # Step 1 becomes current and awaits funding: the poster
        # funds just that step (one hold per step) and the
        # provider can start once it is secured. Later steps stay
        # pending until their turn.
        _advance_milestone_step(deal)
    notify_deal_change(
        deal, 'taken', _('Deal taken: "%(title)s"', title=deal.title),
        _('%(name)s took your deal.', name=user.full_name),
        actor_id=user.id,
    )
    return True, _('Deal taken.')


def mark_done(deal, user, buyer_no_show=False):
    """Either side marks the work done / goods delivered: the deal
    enters awaiting_confirmation and the auto-release clock starts
    (3 days for gigs, 48h otherwise). For a sale only the seller
    (the poster) can mark it done — they confirm the handoff — and
    that mark IS the seller's confirmation: seller_confirmed is
    set, so the buyer's 'Received as described' releases the
    money. For a deposit ONLY the provider (the fulfiller) can
    mark it done — the buyer marking it done and going quiet
    would let the sweep release the money to a provider who never
    showed — and only AFTER the booking datetime has passed
    (event_date + event_time, end of the event_date when no time
    was set, Montreal time): marking weeks early would start the
    48h clock and pay the provider before the event happens. A
    dateless deposit has no booking to wait for, so a normal mark
    is allowed there — but a buyer no-show is not, since there is
    no booking the buyer could have missed. The provider may
    instead mark a buyer no-show (buyer_no_show=True): the
    provider says they showed up and the buyer didn't — the flag
    is recorded on the deal (shown on the detail page and to the
    arbiter), the 48h auto-release clock runs, and the deposit
    releases to the provider unless the buyer disputes inside the
    window (then the arbiter decides, with the deal thread as the
    evidence channel). A buyer no-show on any other kind is
    refused. Returns (ok, message). Does not commit."""
    if deal.status != 'active':
        return False, _('This deal is not in progress.')
    if user.id not in (deal.poster_id, deal.fulfiller_id):
        return False, _('Only the two sides of this deal can mark it done.')
    if deal.kind == 'group_buy':
        # A group buy is delivered with mark_group_buy_delivered,
        # not mark_done: there is no single fulfiller and no
        # two-sided confirmation — the organizer marks it and the
        # 48h sweep releases it.
        return False, _('Mark a group buy delivered from its page instead.')
    if deal.kind == 'event':
        # An event is marked as happened with
        # mark_event_happened, not mark_done — same shape as a
        # group buy, with the event datetime as the gate.
        return False, _('Mark an event as happened from its page instead.')
    if deal.kind == 'collection':
        # A collection is closed with close_collection, not
        # mark_done — the organizer closes it (or the deadline
        # sweep does) and the 48h sweep releases it.
        return False, _('Close a collection from its page instead.')
    if deal.kind == 'milestone':
        # A milestone job pays step by step: the provider marks
        # the current step done with mark_milestone_done, never
        # the whole job at once — a gig-style mark would release
        # the full hold.
        return False, _(
            'Mark a milestone step done from its page instead — '
            'milestone jobs release one step at a time.')
    if deal.kind == 'sale' and user.id != deal.poster_id:
        return False, _('Only the seller can mark a sale handed over.')
    if buyer_no_show and deal.kind != 'deposit':
        return False, _('A buyer no-show can only be marked on a deposit.')
    if deal.kind == 'deposit':
        # Provider-only, both variants: the "provider only" rule
        # used to live only in the detail template, so the buyer
        # could mark a deposit done with a direct POST. The
        # asymmetry is the point — no gig-parity backstop here.
        if user.id != deal.fulfiller_id:
            return False, _('Only the provider can mark a deposit done.')
        # Booking gate, both variants: the 48h clock must not
        # start before the booking happens.
        if not _booking_datetime_passed(deal, buyer_no_show):
            return False, _(
                'The booking hasn\'t happened yet — you can mark it '
                'done after the booking date and time.')
    deal.set_status('awaiting_confirmation')
    deal.auto_release_at = utc_now() + deal.auto_release_delay()
    deal.buyer_confirmed = False
    deal.seller_confirmed = False
    if deal.kind == 'sale':
        # The seller marking "Handed over" is their side confirmed
        # — the buyer confirming receipt is then the release.
        deal.seller_confirmed = True
    if buyer_no_show:
        deal.buyer_no_show = True
        notify_deal_change(
            deal, 'done', _('Buyer no-show: "%(title)s"', title=deal.title),
            _('%(name)s marked the buyer as a no-show — the deposit '
              'releases in 48 hours unless the buyer disputes it.',
              name=user.full_name),
            actor_id=user.id,
        )
        return True, _('Marked buyer no-show — the deposit releases to '
                       'the provider in 48 hours unless the buyer '
                       'disputes it.')
    notify_deal_change(
        deal, 'done', _('Deal marked done: "%(title)s"', title=deal.title),
        _('%(name)s marked the deal done — please confirm it.',
          name=user.full_name),
        actor_id=user.id,
    )
    if deal.kind == 'sale':
        return True, _('Handed over — waiting for the buyer to confirm receipt.')
    return True, _('Marked done — waiting for both sides to confirm.')


def confirm_deal(deal, user):
    """One side confirms the deal. When BOTH sides have confirmed,
    the escrow releases. Group buys have no confirmation step:
    the organizer marks delivered and the 48h sweep releases the
    shares (participants never confirm). Milestone jobs confirm
    one step at a time (confirm_milestone) — a gig-style confirm
    would release the whole hold. Returns (ok, message).
    Does not commit."""
    if deal.kind == 'milestone':
        return False, _(
            'Milestone jobs confirm one step at a time — confirm '
            'the step from its page.')
    if deal.kind == 'group_buy':
        return False, _(
            'Group buys release automatically 48 hours after '
            'delivery — there is nothing to confirm.')
    if deal.kind == 'event':
        return False, _(
            'Events release automatically 48 hours after the '
            'event — there is nothing to confirm.')
    if deal.kind == 'collection':
        return False, _(
            'Collections release automatically 48 hours after '
            'closing — there is nothing to confirm.')
    if deal.status != 'awaiting_confirmation':
        return False, _('This deal is not waiting for confirmation.')
    if user.id == deal.payer_id:
        deal.buyer_confirmed = True
    elif user.id == deal.payee_id:
        deal.seller_confirmed = True
    else:
        return False, _('Only the two sides of this deal can confirm it.')
    if deal.buyer_confirmed and deal.seller_confirmed:
        ok, msg = release_deal_escrow(deal)
        if ok:
            notify_deal_change(
                deal, 'confirmed',
                _('Deal confirmed: "%(title)s"', title=deal.title),
                _('Both sides confirmed — the payment is being released.'),
                actor_id=user.id,
            )
            return True, msg
        # The confirmation IS recorded even though the release
        # stalled (e.g. a recipient has not finished Connect
        # onboarding) — tell both sides the payout is waiting on
        # setup instead of leaving them guessing.
        notify_deal_change(
            deal, 'confirmed',
            _('Deal confirmed: "%(title)s"', title=deal.title),
            _('Both sides confirmed — the payout is waiting on payout '
              'setup and will go out once that is done.'),
            actor_id=user.id,
        )
        return False, msg
    notify_deal_change(
        deal, 'confirmed',
        _('Deal confirmed by one side: "%(title)s"', title=deal.title),
        _('%(name)s confirmed the deal — waiting for the other side.',
          name=user.full_name),
        actor_id=user.id,
    )
    return True, _('Confirmed — waiting for the other side.')


# ---------------------------------------------------------------------------
# Escrow release (capture + transfers)
# ---------------------------------------------------------------------------

def _reconcile_combined_deal_fee(deal, seller, referral, admin):
    """Credit the duplicate Stripe fixed fee on a combined deal
    (price + attached referral reward) to the recorded platform
    fee. Each part's split subtracts Stripe's fee — including the
    $0.30 fixed part — from its own amount, but Stripe charges the
    fixed $0.30 once on the single captured total. Without this the
    recorded payouts + recorded platform fee fall $0.30 short of
    the captured amount minus the true single Stripe fee. The
    platform really keeps that $0.30, so it belongs on the
    platform fee — the seller row when there is one, else the
    referral row. Idempotent: once credited the sums agree and
    nothing more is added. No-op for referral-kind deals (one
    split, one fee) and when fewer than two payout kinds exist."""
    if deal.kind == 'referral':
        return
    rows = [p for p in (seller, referral, admin) if p is not None]
    if len(rows) < 2:
        return
    # The baseline is what was ACTUALLY captured, not what was
    # funded: a rewarded gig taken with no referrer funds price +
    # reward but captures the price alone — reconciling against
    # the funded total would dump the entire unearned referrer +
    # platform share of the reward into the seller's platform fee.
    captured = deal_capture_amount(deal)
    if captured <= 0:
        return
    expected = captured - stripe_fee_for(captured)
    recorded = sum(
        (Decimal(str(p.amount)) + Decimal(str(p.platform_fee))
         for p in rows),
        Decimal('0'),
    )
    shortfall = expected - recorded
    if shortfall <= 0:
        return
    target = seller if seller is not None else referral
    if target is None:
        return
    target.platform_fee = Decimal(str(target.platform_fee)) + shortfall


def _maybe_complete_deal(deal):
    """Complete a deal whose every payout is completed — and only
    then. A failed payout is NOT terminal: the deal stays in
    awaiting_confirmation so the hourly auto-release sweep (or a
    manual retry from the payouts page) can pay it out instead of
    the deal completing with money still owed. A deal with a payout
    still processing or waiting on onboarding stays too. A pooled
    deal (group buy, event, collection) completes only when every
    contribution is terminal (released, refunded or cancelled —
    no share still held or pending) AND every payout is completed:
    a disputed share still frozen, or a share whose transfer is
    still processing, keeps the deal open. A milestone job completes
    only when EVERY step is released AND its payout completed — a
    step still pending or awaiting confirmation, or a payout still
    processing, keeps the deal active. A step that ended
    cancelled/refunded (upheld dispute, cancel) never completes
    the deal: the deal ends refunded or cancelled instead (see
    refund_deal / cancel_deal). Returns True when the deal
    completed here. Does not commit."""
    if deal.kind == 'milestone':
        milestones = DealMilestone.query.filter_by(
            deal_id=deal.id).order_by(
            DealMilestone.sort_order,
            DealMilestone.created_at).all()
        if not milestones:
            return False
        if any(m.status in ('pending', 'awaiting_funding',
                            'awaiting_confirmation')
               for m in milestones):
            return False
        if not all(m.status == 'released' for m in milestones):
            return False
        payouts = DealPayout.query.filter_by(deal_id=deal.id).all()
        if not payouts:
            return False
        if not all(p.status == 'completed' for p in payouts):
            return False
        if deal.status != 'active':
            return False
        deal.payment_status = 'released'
        deal.set_status('completed')
        notify_deal_change(
            deal, 'paid', _('Deal paid out: "%(title)s"', title=deal.title),
            _('The held payment was released.'),
        )
        return True
    if deal.kind in POOLED_DEAL_KINDS:
        contributions = DealContribution.query.filter_by(
            deal_id=deal.id).all()
        if not contributions:
            return False
        if any(c.status in ('pending', 'held')
               for c in contributions):
            return False
        payouts = DealPayout.query.filter_by(deal_id=deal.id).all()
        released = [c for c in contributions if c.status == 'released']
        if not released:
            # No share was ever released — nothing was paid out, so
            # there is no "paid out" to report: when every share
            # ended cancelled/refunded (e.g. every hold expired
            # before release), the deal ends refunded — the same
            # convention as _group_buy_settle_after_refund — and
            # with NO paid-out notification (the old code completed
            # the deal here and told everyone the buy "paid out"
            # for $0). A deal that never reached
            # awaiting_confirmation is not settled here.
            if deal.status != 'awaiting_confirmation':
                return False
            deal.payment_status = 'refunded'
            deal.set_status('refunded')
            return True
        if released:
            if not payouts:
                return False
            # A payout for a share that ended cancelled/refunded
            # (uncapturable hold, upheld dispute) can never
            # complete — it must not block the deal once every
            # live share has settled.
            live_payouts = []
            for payout in payouts:
                if payout.contribution_id:
                    share = db.session.get(
                        DealContribution, payout.contribution_id)
                    if (share is not None and share.status in (
                            'cancelled', 'refunded')):
                        continue
                live_payouts.append(payout)
            if not live_payouts:
                return False
            if not all(p.status == 'completed' for p in live_payouts):
                return False
        if deal.status != 'awaiting_confirmation':
            return False
        deal.payment_status = 'released'
        deal.set_status('completed')
        # One notification round: notify_group_buy_participants
        # already includes the organizer, so notify_deal_change
        # would tell them twice.
        _paid_out = {
            'group_buy': (
                _('Group buy paid out: "%(title)s"', title=deal.title),
                _('The held shares were released to the organizer.')),
            'event': (
                _('Event paid out: "%(title)s"', title=deal.title),
                _('The held tickets were released to the organizer.')),
            'collection': (
                _('Collection paid out: "%(title)s"', title=deal.title),
                _('The held contributions were released to the '
                  'organizer.')),
        }.get(deal.kind, (
            _('Group buy paid out: "%(title)s"', title=deal.title),
            _('The held shares were released to the organizer.')))
        notify_group_buy_participants(
            deal, 'paid', _paid_out[0], _paid_out[1],
        )
        return True
    payouts = DealPayout.query.filter_by(deal_id=deal.id).all()
    if not payouts:
        return False
    if not all(p.status == 'completed' for p in payouts):
        return False
    if deal.status != 'awaiting_confirmation':
        return False
    deal.payment_status = 'released'
    deal.set_status('completed')
    notify_deal_change(
        deal, 'paid', _('Deal paid out: "%(title)s"', title=deal.title),
        _('The held payment was released.'),
    )
    return True


def _find_or_create_deal_payouts(deal):
    """The (seller, referral, group_admin) DealPayout rows for a
    deal, creating each kind that does not exist yet. Each kind is
    created independently — a payout kind added later (a referrer
    attached after the first release attempt) is not permanently
    skipped because another kind already exists. The split is
    decided once, at creation. Returns (seller, referral, admin,
    created)."""
    from sqlalchemy.exc import IntegrityError

    seller = DealPayout.query.filter_by(deal_id=deal.id, kind='seller').first()
    referral = DealPayout.query.filter_by(deal_id=deal.id, kind='referral').first()
    admin = DealPayout.query.filter_by(deal_id=deal.id, kind='group_admin').first()
    created_rows = []
    created = False
    price = Decimal(str(deal.price or 0))

    # The referral split of this deal, computed once: for a
    # referral-kind deal the price IS the reward; otherwise the
    # attached referral_reward (Phase 1 attaches it to gigs via
    # the referrer flow — a gig with no referrer pays no referral
    # split, and its reward is never captured).
    if deal.kind == 'referral':
        referrer_amt, admin_amt, platform_amt = compute_deal_referral_split(
            deal, price)
        reward = price
    else:
        reward = Decimal(str(deal.referral_reward or 0))
        if reward > 0:
            referrer_amt, admin_amt, platform_amt = compute_deal_referral_split(
                deal, reward)
        else:
            referrer_amt, admin_amt, platform_amt = (
                Decimal('0'), Decimal('0'), Decimal('0'))

    if seller is None and deal.kind != 'referral':
        _base, platform_fee, seller_net = compute_deal_split(price)
        if deal.payee_id and seller_net > 0:
            seller = DealPayout(
                deal_id=deal.id, recipient_id=deal.payee_id,
                kind='seller', gross_amount=price,
                platform_fee=platform_fee, amount=seller_net,
                currency=DEFAULT_CURRENCY, method='stripe', status='pending',
            )
            created_rows.append(seller)

    if referral is None and referrer_amt > 0 and deal.referrer_id:
        referral = DealPayout(
            deal_id=deal.id, recipient_id=deal.referrer_id,
            kind='referral', gross_amount=reward,
            platform_fee=platform_amt, amount=referrer_amt,
            currency=DEFAULT_CURRENCY, method='stripe', status='pending',
        )
        created_rows.append(referral)

    # A group admin's cut exists only when a referrer earned the
    # reward: with NO referrer attached, the reward is never
    # captured, so there is no admin share to pay out of it. (A
    # referral-kind deal's referrer IS its taker, so referrer_id
    # is always set there by release time.)
    if (admin is None and admin_amt > 0
            and getattr(deal, 'group_id', None)
            and deal.referrer_id):
        admin_recipient = _group_admin_id(deal)
        if admin_recipient is not None:
            admin = DealPayout(
                deal_id=deal.id, recipient_id=admin_recipient,
                kind='group_admin', gross_amount=admin_amt,
                platform_fee=Decimal('0'), amount=admin_amt,
                currency=DEFAULT_CURRENCY, method='stripe', status='pending',
            )
            created_rows.append(admin)

    for row in created_rows:
        db.session.add(row)
    if created_rows:
        try:
            with db.session.begin_nested():
                db.session.flush()
            created = True
        except IntegrityError:
            # Roll back FIRST: the failed flush poisoned this
            # transaction (the error surfaces while begin_nested()
            # takes its snapshot, before the savepoint exists),
            # and even reading deal.id for the log line raises
            # PendingRollbackError until the rollback lands.
            # (Same fix as _find_or_create_group_buy_payout —
            # the pattern as written could not actually recover.)
            db.session.rollback()
            logger.info('Deal payout creation raced for deal %s — using existing rows', deal.id)
            for row in created_rows:
                db.session.expunge(row)
            seller = DealPayout.query.filter_by(deal_id=deal.id, kind='seller').first()
            referral = DealPayout.query.filter_by(deal_id=deal.id, kind='referral').first()
            admin = DealPayout.query.filter_by(deal_id=deal.id, kind='group_admin').first()
            if seller is None and referral is None and admin is None:
                raise
    _reconcile_combined_deal_fee(deal, seller, referral, admin)
    return seller, referral, admin, created


def _group_admin_id(deal):
    """The group admin's user id for a group deal, or None when
    there is no group, no admin, or the poster IS the admin (paying
    the poster a share of their own deal would be a rebate)."""
    if not getattr(deal, 'group_id', None):
        return None
    group = db.session.get(Group, deal.group_id)
    if group is None or not group.admin_id:
        return None
    if group.admin_id == deal.poster_id:
        return None
    return group.admin_id


def _capture_error_is_uncapturable(error):
    """True when a capture failed because the PaymentIntent can
    never be captured again — expired or canceled (ensure_captured
    reports e.g. "Payment is 'canceled' — it cannot be
    captured."). A transient Stripe error, a missing key, or a
    not-yet-capturable status reads False and stays retryable."""
    text = (error or '').lower()
    return 'canceled' in text or 'cancelled' in text or 'expired' in text


def release_deal_escrow(deal, require_both=True):
    """Release escrow for a confirmed deal: capture the authorized
    PaymentIntent, then transfer each payout to its recipient's
    Connect account. Mirrors utils.payments.release_escrow: an open
    dispute freezes the money, a recipient who has not finished
    Connect onboarding waits without blocking the others, each
    transfer carries an idempotency key derived from the payout id.
    Idempotent — safe to call twice. Does not commit."""
    if deal.kind == 'milestone':
        # Milestone jobs release one step at a time through
        # release_milestone_escrow — a gig-style release here
        # would capture and pay out the WHOLE hold at once.
        return False, _(
            'Milestone jobs release one step at a time — confirm '
            'the step from its page.')
    if require_both and not (deal.buyer_confirmed and deal.seller_confirmed):
        return False, _('Deal is not confirmed by both sides yet.')

    if deal.status in ('refunded', 'cancelled', 'completed'):
        # Terminal deals never pay out again — a refunded or
        # cancelled deal's money is already gone, and a completed
        # deal's payouts are done. (Do NOT rely on Stripe's
        # source_transaction limit to enforce this: the guard
        # belongs here, in the engine.)
        return False, _('This deal can no longer be paid out.')

    if deal.kind in POOLED_DEAL_KINDS:
        # Per-participant disputes freeze one share, not the deal:
        # only a deal-wide dispute (no contribution attached)
        # blocks the whole release — release_group_buy_escrow
        # skips the disputed shares itself and releases the rest.
        # (A pooled deal never carries a deal-wide dispute in
        # practice — open_dispute is per-contribution there — but
        # the check stays as defense in depth.)
        deal_wide_dispute = DealDispute.query.filter_by(
            deal_id=deal.id, contribution_id=None
        ).filter(DealDispute.status.in_(
            ['open', 'under_review'])).first()
        if deal_wide_dispute is not None:
            return False, _(
                'This deal has an open dispute — the payout is on hold '
                'until the dispute is resolved.'
            )
        return release_group_buy_escrow(deal)

    open_dispute = DealDispute.query.filter_by(
        deal_id=deal.id, status='open'
    ).first() or DealDispute.query.filter_by(
        deal_id=deal.id, status='under_review'
    ).first()
    if open_dispute is not None:
        return False, _(
            'This deal has an open dispute — the payout is on hold '
            'until the dispute is resolved.'
        )

    if deal.is_free or not deal.price or deal.price <= 0:
        if deal.status == 'awaiting_confirmation':
            deal.set_status('completed')
        deal.payment_status = 'released'
        return True, _('Free deal — nothing to pay out.')

    seller, referral, admin, created = _find_or_create_deal_payouts(deal)
    payouts = [p for p in (seller, referral, admin) if p is not None]
    to_transfer = [p for p in payouts if p.status in ('pending', 'failed')]
    if not to_transfer:
        if payouts and all(p.status == 'completed' for p in payouts):
            _maybe_complete_deal(deal)
            return True, _('Payout already completed.')
        return True, _('Payout already in progress.')

    # Each recipient's Connect onboarding is checked separately —
    # one waiting recipient never blocks the others.
    accounts = {}
    waiting = []
    for payout in list(to_transfer):
        account = ConnectAccount.query.filter_by(
            user_id=payout.recipient_id
        ).first()
        if not account or not account.is_ready:
            payout.failure_reason = (
                'Awaiting payout setup '
                '(Stripe Connect onboarding not complete).'
            )
            if created:
                notify(
                    payout.recipient_id,
                    'payout_pending',
                    _('Your deal payout is waiting on payout setup'),
                    _('Your deal was confirmed, but your payout is on hold '
                      'until you finish setting up Stripe payouts.'),
                    link_url='/payments/connect',
                )
            to_transfer.remove(payout)
            waiting.append(payout)
        else:
            accounts[payout.id] = account
    if not to_transfer:
        return False, _('Recipients have not completed payout setup yet.')

    if not stripe_enabled():
        for payout in to_transfer:
            payout.failure_reason = 'Payments are currently disabled.'
        return False, _('Payments are currently disabled.')
    if not deal.stripe_payment_intent:
        for payout in to_transfer:
            payout.failure_reason = 'No payment was secured for this deal.'
            payout.set_status('failed')
        return False, _('No payment was secured for this deal.')

    ok, error = ensure_captured(
        deal.stripe_payment_intent,
        amount_to_capture=to_cents(deal_capture_amount(deal)),
    )
    if not ok:
        for payout in to_transfer:
            payout.failure_reason = f'Payment capture failed: {error}'
            payout.set_status('failed')
        if (_capture_error_is_uncapturable(error)
                and deal.status == 'awaiting_confirmation'):
            # The hold is gone for good (expired / canceled) —
            # retrying it forever in the hourly sweep would never
            # pay anyone. Cancel the deal and tell both sides
            # instead. (No nudge system exists yet — that is a
            # follow-up; this is the money-safety core only.)
            deal.set_status('cancelled')
            notify_deal_change(
                deal, 'cancelled',
                _('Deal cancelled: "%(title)s"', title=deal.title),
                _('The payment could no longer be captured, so the '
                  'deal was cancelled.'),
            )
            return False, _('The payment could no longer be captured, '
                            'so the deal was cancelled.')
        return False, _('Payment capture failed: %(error)s', error=error)
    for payout in to_transfer:
        if payout.captured_at is None:
            payout.captured_at = utc_now()

    succeeded = []
    first_error = None
    for payout in to_transfer:
        account = accounts.get(payout.id)
        if account is None:
            continue
        transfer_key = f'deal-payout-{payout.id}'
        if payout.stripe_transfer_id:
            transfer_key = (
                f'deal-payout-{payout.id}-{payout.stripe_transfer_id}'
            )
        try:
            transfer = stripe.Transfer.create(
                amount=to_cents(payout.amount),
                currency=CURRENCY,
                destination=account.stripe_account_id,
                source_transaction=deal.stripe_payment_intent,
                metadata={'deal_id': deal.id, 'payout_id': payout.id},
                idempotency_key=transfer_key,
            )
        except stripe.error.StripeError as exc:
            payout.failure_reason = f'Transfer failed after capture: {exc}'
            payout.set_status('failed')
            if first_error is None:
                first_error = exc
            continue
        from utils.payments import _stripe_get
        payout.stripe_transfer_id = _stripe_get(transfer, 'id')
        payout.failure_reason = None
        payout.set_status('processing')
        succeeded.append(payout)

    if not succeeded:
        return False, _('Transfer failed: %(error)s', error=first_error)
    # The deal only completes once EVERY payout is completed — a
    # transfer still processing, a share waiting on onboarding, or
    # a failed share leaves it in awaiting_confirmation until the
    # transfer lands or the retry runs.
    if _maybe_complete_deal(deal):
        return True, _('Payout completed.')
    if waiting:
        return True, _(
            'Payout in progress. Some shares are waiting on their '
            'payout setup.'
        )
    return True, _('Payout in progress.')


def retry_deal_payouts(user_id):
    """Re-attempt release for all pending/failed Stripe deal payouts
    of one user (called when their Connect onboarding completes —
    see on_connect_ready). Mirrors retry_pending_payouts, but also
    covers auto-release-due deals: an auto-released deal is usually
    confirmed by neither side, so the dual-confirmation gate alone
    would never retry its payouts. Only deals both sides already
    confirmed OR past their auto-release deadline are retried —
    plus awaiting_confirmation group buys, which never
    dual-confirm (see below).
    Returns a list of (deal_id, ok, message). Does not commit."""
    account = ConnectAccount.query.filter_by(user_id=user_id).first()
    if not account or not account.is_ready:
        return []
    payouts = (
        DealPayout.query
        .filter_by(recipient_id=user_id, method='stripe')
        .filter(DealPayout.status.in_(['pending', 'failed']))
        .all()
    )
    now = utc_now()
    results = []
    seen_deal_ids = set()
    for payout in payouts:
        deal = db.session.get(Deal, payout.deal_id)
        if deal is None or deal.id in seen_deal_ids:
            continue
        if deal.status in ('refunded', 'cancelled', 'completed'):
            # Terminal deals never pay out again — a refunded or
            # cancelled deal's money is already gone.
            continue
        dual_confirmed = deal.buyer_confirmed and deal.seller_confirmed
        auto_release_due = False
        if deal.auto_release_at is not None:
            due_at = deal.auto_release_at
            if due_at.tzinfo is None:
                # SQLite stores naive datetimes; utc_now() is aware
                # — normalize before comparing (same pattern as
                # utils/feed.py).
                due_at = due_at.replace(tzinfo=timezone.utc)
            auto_release_due = due_at <= now
        # A pooled deal never dual-confirms (participants never
        # confirm; the organizer's mark / close is the only
        # confirmation), so without this an organizer who finishes
        # Connect setup before the 48h deadline would wait for the
        # sweep instead of being retried at once.
        pooled_awaiting = (
            deal.kind in POOLED_DEAL_KINDS
            and deal.status == 'awaiting_confirmation')
        # A milestone step never dual-confirms either (the poster
        # confirms the step, not the deal) — a provider who
        # finishes Connect setup after a step was confirmed would
        # otherwise wait for the step's 3-day deadline instead of
        # being retried at once.
        milestone_awaiting = (
            deal.kind == 'milestone'
            and DealMilestone.query.filter_by(
                deal_id=deal.id,
                status='awaiting_confirmation').first() is not None)
        if not (dual_confirmed or auto_release_due or pooled_awaiting
                or milestone_awaiting):
            continue
        seen_deal_ids.add(deal.id)
        if deal.kind == 'milestone':
            # The payout names its step: re-release that step
            # (a gig-style release would pay out the whole hold).
            milestone = None
            if payout.milestone_id:
                milestone = db.session.get(
                    DealMilestone, payout.milestone_id)
            if milestone is None:
                milestone = current_milestone(deal)
            if milestone is None:
                continue
            ok, msg = release_milestone_escrow(deal, milestone)
            results.append((deal.id, ok, msg))
            continue
        # The gate is enforced by the filter above (dual-confirmed
        # OR auto-release-due), so the release runs without
        # re-checking confirmations — otherwise an auto-released
        # deal could never be retried here.
        ok, msg = release_deal_escrow(deal, require_both=False)
        results.append((deal.id, ok, msg))
    return results


# ---------------------------------------------------------------------------
# Cancel / refund
# ---------------------------------------------------------------------------

def _close_open_share_disputes(deal, resolved_by_id, reason):
    """Close every open share dispute on a pooled deal as upheld:
    the share was refunded by the cancellation / refund, so the
    raiser was made whole — leaving the dispute open would
    strand it forever (a refunded share can never be resolved
    afterwards: "This share is not held."). ``reason`` is
    'cancelled' or 'refunded' and picks the resolution wording.
    Does not commit."""
    if reason == 'refunded':
        _resolution = _pooled_msg(
            deal,
            _('Refunded — the share was refunded.'),
            _('Refunded — the ticket was refunded.'),
            _('Refunded — the contribution was refunded.'))
    else:
        _resolution = _pooled_msg(
            deal,
            _('Cancelled — the share was refunded.'),
            _('Cancelled — the ticket was refunded.'),
            _('Cancelled — the contribution was refunded.'))
    for dispute in DealDispute.query.filter_by(
            deal_id=deal.id).filter(
            DealDispute.status.in_(['open', 'under_review'])).all():
        dispute.outcome = 'upheld'
        dispute.resolution = _resolution
        dispute.resolved_by_id = resolved_by_id
        dispute.resolved_at = utc_now()
        dispute.status = 'resolved'


def cancel_deal(deal, user):
    """Cancel a deal. An uncaptured hold is cancelled (the money is
    released); a captured payment is refunded. A pooled deal
    (group buy, event, collection) cancels from
    awaiting_confirmation too (before release) and refunds EVERY
    held share. Returns (ok, message). Does not commit."""
    cancellable = ('draft', 'held', 'active')
    if deal.kind in POOLED_DEAL_KINDS:
        cancellable = (
            'draft', 'held', 'active', 'awaiting_confirmation')
    if deal.status not in cancellable:
        return False, _('This deal can no longer be cancelled.')
    if user.id != deal.poster_id and getattr(user, 'role', None) != 'admin':
        return False, _('Only the poster can cancel this deal.')
    if deal.kind in POOLED_DEAL_KINDS:
        # A share already released to the organizer cannot be
        # taken back — the participant paid for a deal that was
        # then cancelled, with no recourse (a released share
        # cannot be disputed). Refuse the cancel outright while
        # any share is released or any payout is processing /
        # completed. Cancelling while shares are only held/pending
        # stays allowed and refunds them.
        released_share = DealContribution.query.filter_by(
            deal_id=deal.id, status='released').first()
        paid_out = DealPayout.query.filter_by(
            deal_id=deal.id).filter(
            DealPayout.status.in_(['processing', 'completed'])).first()
        if released_share is not None or paid_out is not None:
            return False, _pooled_msg(
                deal,
                _('This group buy can no longer be cancelled — some '
                  'shares have already been paid out.'),
                _('This event can no longer be cancelled — some '
                  'tickets have already been paid out.'),
                _('This collection can no longer be cancelled — some '
                  'contributions have already been paid out.'))
        # Cancelling refunds EVERY held share (each participant's
        # PI cancelled/refunded) and cancels unpaid joins. A share
        # whose refund fails blocks the cancel — the shares already
        # refunded stay refunded (the money is safely back), and
        # the organizer can retry the cancel.
        for contribution in DealContribution.query.filter_by(
                deal_id=deal.id).filter(
                DealContribution.status.in_(['pending', 'held'])).all():
            if contribution.status == 'pending':
                contribution.status = 'cancelled'
                continue
            ok, error = _release_contribution_hold(contribution, deal)
            if not ok:
                return False, error
        # An open share dispute does not survive the cancel: the
        # share was refunded by the cancellation, so the raiser
        # was made whole — close the dispute as upheld instead of
        # leaving it open forever (a refunded share can never be
        # resolved afterwards: "This share is not held.").
        _close_open_share_disputes(deal, user.id, 'cancelled')
        deal.payment_status = 'refunded'
        deal.set_status('cancelled')
        notify_group_buy_participants(
            deal, 'cancelled',
            _pooled_msg(
                deal,
                _('Group buy cancelled: "%(title)s"',
                  title=deal.title),
                _('Event cancelled: "%(title)s"', title=deal.title),
                _('Collection cancelled: "%(title)s"',
                  title=deal.title)),
            _pooled_msg(
                deal,
                _('The group buy was cancelled — every held share '
                  'was refunded.'),
                _('The event was cancelled — every held ticket was '
                  'refunded.'),
                _('The collection was cancelled — every held '
                  'contribution was refunded.')),
            actor_id=user.id,
        )
        return True, _pooled_msg(
            deal,
            _('Group buy cancelled — every held share was refunded.'),
            _('Event cancelled — every held ticket was refunded.'),
            _('Collection cancelled — every held contribution was '
              'refunded.'))
    if deal.kind == 'milestone':
        # The poster (or an admin) cancels anytime before
        # completion: the CURRENT step's hold — if one is held —
        # is released back to the poster (that IS the refund:
        # there is no "remaining held balance" any more, each
        # step holds only its own money), and the unfinished
        # steps are cancelled. Steps already paid stay paid —
        # never clawed back. The provider cannot cancel
        # unilaterally (the permission check above refused them);
        # a dispute is their remedy. After all steps are released
        # the deal is completed, and the status check above
        # already refused the cancel. The message says exactly
        # what happened: a released hold, or nothing held at all.
        held_released, error = _cancel_current_step_hold(deal)
        if error:
            return False, error
        _cancel_unfinished_milestones(deal)
        deal.payment_status = 'refunded'
        deal.set_status('cancelled')
        paid_steps = DealMilestone.query.filter_by(
            deal_id=deal.id, status='released').first() is not None
        if held_released:
            body = _(
                'The milestone job was cancelled — the current '
                'step\'s hold was released back to the poster.')
            msg = _(
                'Milestone job cancelled — the step\'s hold was '
                'released and you were not charged.')
        else:
            body = _(
                'The milestone job was cancelled — no money was '
                'held, so nothing was charged.')
            msg = _(
                'Milestone job cancelled — no money was held, '
                'nothing was charged.')
        if paid_steps:
            body = body + ' ' + _('Steps already paid stay paid.')
            msg = msg + ' ' + _('Steps already paid stay paid.')
        notify_deal_change(
            deal, 'cancelled',
            _('Deal cancelled: "%(title)s"', title=deal.title),
            body,
            actor_id=user.id,
        )
        return True, msg
    if deal.stripe_payment_intent:
        status = None
        try:
            from utils.payments import payment_intent_status
            status = payment_intent_status(deal.stripe_payment_intent)
        except Exception:
            status = None
        if status == 'succeeded':
            # Only what was actually captured is refunded — a
            # rewarded gig with no referrer captured the price
            # alone, never the reward (deal_capture_amount). And
            # only when no transfer already drew on the charge:
            # the release may have crashed after Transfer.create,
            # so a refund here would double-pay (see
            # _refused_if_transfer_drawn).
            refusal = _refused_if_transfer_drawn(
                deal.stripe_payment_intent,
                _('A payout for this deal is already in progress '
                  '— it cannot be refunded right now.'))
            if refusal:
                return False, refusal
            refund_id, error = create_refund(
                deal.stripe_payment_intent,
                to_cents(deal_capture_amount(deal)),
            )
            if error:
                return False, _('Refund failed: %(error)s', error=error)
            deal.payment_status = 'refunded'
        else:
            ok, error = cancel_authorization(deal.stripe_payment_intent)
            if not ok:
                return False, _('Could not release the hold: %(error)s', error=error)
            deal.payment_status = 'refunded'
    deal.set_status('cancelled')
    notify_deal_change(
        deal, 'cancelled', _('Deal cancelled: "%(title)s"', title=deal.title),
        _('The deal was cancelled.'),
        actor_id=user.id,
    )
    # Cancelling reverses the take — clear it only AFTER the
    # notify above, so the fulfiller and any referrer still hear
    # about the cancellation. A later take starts clean.
    deal.fulfiller_id = None
    deal.referrer_id = None
    return True, _('Deal cancelled.')


def refund_deal(deal, actor_id=None):
    """Refund a deal in full (dispute upheld, or admin action): cancel
    the uncaptured hold, or refund the captured payment. Sets status
    'refunded'. Returns (ok, message). Does not commit."""
    if deal.status in ('refunded', 'cancelled', 'completed'):
        return False, _('This deal can no longer be refunded.')
    if deal.kind == 'milestone':
        # An upheld dispute on a milestone job releases the
        # CURRENT step's hold back to the poster (that IS the
        # refund: there is no "remaining held balance" any more,
        # each step holds only its own money — future steps were
        # never funded, so there is nothing else to return) and
        # cancels the unfinished steps; the deal ends refunded.
        # Steps already paid stay paid — never clawed back — so
        # the fulfiller stays on the deal as the record of who
        # did that work (unlike a full refund, which reverses
        # the take). When the current step was unfunded there is
        # no hold to release: the deal still ends refunded, and
        # the message says exactly that — no money was held.
        held_released, error = _cancel_current_step_hold(deal)
        if error:
            return False, error
        _cancel_unfinished_milestones(deal)
        deal.payment_status = 'refunded'
        if deal.status in (
                'disputed', 'held', 'active', 'awaiting_confirmation'):
            deal.set_status('refunded')
        paid_steps = DealMilestone.query.filter_by(
            deal_id=deal.id, status='released').first() is not None
        if held_released:
            body = _(
                'The dispute was upheld — the milestone job was '
                'refunded. The current step\'s hold was released '
                'back to the poster.')
            msg = _(
                'Milestone job refunded — the step\'s hold was '
                'released and the poster was not charged.')
        else:
            body = _(
                'The dispute was upheld — the milestone job was '
                'refunded. No money was held, so nothing was '
                'charged.')
            msg = _(
                'Milestone job refunded — no money was held, '
                'nothing was charged.')
        if paid_steps:
            body = body + ' ' + _('Steps already paid stay paid.')
            msg = msg + ' ' + _('Steps already paid stay paid.')
        notify_deal_change(
            deal, 'refunded',
            _('Deal refunded: "%(title)s"', title=deal.title),
            body,
            actor_id=actor_id,
        )
        return True, msg
    if deal.kind in POOLED_DEAL_KINDS:
        # A pooled deal holds one PaymentIntent per contribution,
        # not one on the deal: refund EVERY held share and cancel
        # unpaid joins (the generic path below would find no
        # deal-level PI and strand the attendees' money). Fail
        # closed on the first failed refund — shares already
        # refunded stay refunded.
        for contribution in DealContribution.query.filter_by(
                deal_id=deal.id).filter(
                DealContribution.status.in_(['pending', 'held'])).all():
            if contribution.status == 'pending':
                contribution.status = 'cancelled'
                continue
            ok, error = _release_contribution_hold(contribution, deal)
            if not ok:
                return False, error
        # Like cancel_deal: an open share dispute does not survive
        # the refund — the share was refunded, so the raiser was
        # made whole; leaving it open would strand it forever (a
        # refunded share can never be resolved afterwards).
        _close_open_share_disputes(deal, actor_id, 'refunded')
        deal.payment_status = 'refunded'
        if deal.status in (
                'disputed', 'held', 'active', 'awaiting_confirmation'):
            deal.set_status('refunded')
        notify_group_buy_participants(
            deal, 'refunded',
            _('Deal refunded: "%(title)s"', title=deal.title),
            _pooled_msg(
                deal,
                _('Every held share was refunded.'),
                _('Every held ticket was refunded.'),
                _('Every held contribution was refunded.')),
            actor_id=actor_id,
        )
        return True, _('Deal refunded.')
    if deal.stripe_payment_intent:
        from utils.payments import payment_intent_status
        status = payment_intent_status(deal.stripe_payment_intent)
        if status is None:
            # Stripe is unreachable: fail closed — report failure
            # and mutate nothing, exactly like cancel_deal. (The
            # old code fell through and reported success while the
            # money never moved.)
            return False, _(
                'Could not reach Stripe to check the payment — '
                'nothing was refunded. Try again.')
        if status == 'succeeded':
            # Only what was actually captured is refunded — a
            # rewarded gig with no referrer captured the price
            # alone, never the reward (deal_capture_amount). And
            # only when no transfer already drew on the charge:
            # the release may have crashed after Transfer.create,
            # so a refund here would double-pay (see
            # _refused_if_transfer_drawn). A refused refund
            # leaves the dispute open — the resolver retries
            # once the transfer.paid webhook reconciles.
            refusal = _refused_if_transfer_drawn(
                deal.stripe_payment_intent,
                _('A payout for this deal is already in progress '
                  '— it cannot be refunded right now.'))
            if refusal:
                return False, refusal
            _refund_id, error = create_refund(
                deal.stripe_payment_intent,
                to_cents(deal_capture_amount(deal)),
            )
            if error:
                return False, _('Refund failed: %(error)s', error=error)
        elif status != 'canceled':
            ok, error = cancel_authorization(deal.stripe_payment_intent)
            if not ok:
                return False, _('Could not release the hold: %(error)s', error=error)
    deal.payment_status = 'refunded'
    if deal.status == 'disputed':
        deal.set_status('refunded')
    elif deal.status in ('held', 'active', 'awaiting_confirmation'):
        deal.set_status('refunded')
    notify_deal_change(
        deal, 'refunded', _('Deal refunded: "%(title)s"', title=deal.title),
        _('The held payment was refunded.'),
        actor_id=actor_id,
    )
    # A refund reverses the take — clear it only AFTER the notify
    # above, so the fulfiller and any referrer still hear about
    # the refund (mirrors cancel_deal). A later take starts clean.
    # The refund also rejects the provider's no-show claim, so
    # the flag goes away with the take — otherwise the banner
    # would keep accusing the buyer on a refunded deal.
    deal.fulfiller_id = None
    deal.referrer_id = None
    deal.buyer_no_show = False
    return True, _('Deal refunded.')


# ---------------------------------------------------------------------------
# Disputes
# ---------------------------------------------------------------------------

def arbiter_for_deal(deal):
    """Who arbitrates a dispute on this deal: the group admin for
    group deals, otherwise a platform admin (the caller checks the
    role). Returns the group admin's user id, or None."""
    return _group_admin_id(deal)


def can_resolve_deal_dispute(deal, user):
    """True when this user may resolve disputes on this deal. A
    party to the deal (poster, fulfiller — which also covers the
    dispute's raiser, since only the two sides can raise one) can
    never arbitrate their own deal, not even a site admin or the
    group admin: somebody else arbitrates instead (a site admin
    when the group admin is a party). On a pooled deal every
    participant is a party too, so no contributor may arbitrate
    one either."""
    if user is None:
        return False
    if user.id in (deal.poster_id, deal.fulfiller_id):
        return False
    if deal.kind in POOLED_DEAL_KINDS:
        is_contributor = DealContribution.query.filter_by(
            deal_id=deal.id, contributor_id=user.id).filter(
            DealContribution.status.in_(
                ['pending', 'held', 'released', 'refunded',
                 'cancelled'])).first()
        if is_contributor is not None:
            return False
    if getattr(user, 'role', None) == 'admin':
        return True
    arbiter_id = arbiter_for_deal(deal)
    return arbiter_id is not None and arbiter_id == user.id


def open_dispute(deal, user, reason, contribution_id=None):
    """Open a dispute on a deal: the deal freezes in 'disputed' and
    the money cannot move until it is resolved. On a pooled deal
    (group buy, event, collection) the dispute is PER-PARTICIPANT:
    only a participant whose share is held can dispute (from
    'active', like a deposit, or from 'awaiting_confirmation'
    inside the 48h window), the dispute names their contribution,
    and the deal itself does NOT move to 'disputed' — the other
    shares still release on time while this one stays frozen.
    Returns (dispute, error). Does not commit."""
    if deal.status not in ('active', 'awaiting_confirmation'):
        return None, _('This deal cannot be disputed right now.')
    if deal.kind in POOLED_DEAL_KINDS:
        contribution = None
        if contribution_id is not None:
            contribution = db.session.get(
                DealContribution, str(contribution_id))
        if contribution is None:
            # No share named: the raiser's own held share.
            contribution = DealContribution.query.filter_by(
                deal_id=deal.id, contributor_id=user.id,
                status='held').first()
        if (contribution is None
                or contribution.deal_id != deal.id
                or contribution.contributor_id != user.id
                or contribution.status != 'held'):
            _who_can_dispute = {
                'group_buy': _(
                    'Only a participant whose share is held can '
                    'dispute this group buy.'),
                'event': _(
                    'Only an attendee whose ticket is held can '
                    'dispute this event.'),
                'collection': _(
                    'Only a contributor whose contribution is held '
                    'can dispute this collection.'),
            }
            return None, _who_can_dispute.get(
                deal.kind,
                _('Only a participant whose share is held can '
                  'dispute this group buy.'))
        existing = DealDispute.query.filter_by(
            deal_id=deal.id, contribution_id=contribution.id
        ).filter(DealDispute.status.in_(
            ['open', 'under_review'])).first()
        if existing is not None:
            return None, _pooled_msg(
                deal,
                _('Your share already has an open dispute.'),
                _('Your ticket already has an open dispute.'),
                _('Your contribution already has an open dispute.'))
        dispute = DealDispute(
            deal_id=deal.id, raised_by_id=user.id, reason=reason,
            contribution_id=contribution.id,
            pre_dispute_status=deal.status,
            pre_dispute_auto_release_at=deal.auto_release_at,
        )
        db.session.add(dispute)
        notify(
            deal.poster_id, 'deal_disputed',
            _('Dispute opened: "%(title)s"', title=deal.title),
            _pooled_msg(
                deal,
                _('%(name)s opened a dispute on their share — that '
                  'share is frozen until it is resolved.',
                  name=user.full_name),
                _('%(name)s opened a dispute on their ticket — that '
                  'ticket is frozen until it is resolved.',
                  name=user.full_name),
                _('%(name)s opened a dispute on their contribution '
                  '— that contribution is frozen until it is '
                  'resolved.',
                  name=user.full_name)),
            actor_id=user.id, link_url=_deal_link_url(deal),
            send_email=True,
        )
        return dispute, None
    if user.id not in (deal.poster_id, deal.fulfiller_id):
        return None, _('Only the two sides of this deal can dispute it.')
    existing = DealDispute.query.filter_by(
        deal_id=deal.id
    ).filter(DealDispute.status.in_(['open', 'under_review'])).first()
    if existing is not None:
        return None, _('This deal already has an open dispute.')
    dispute = DealDispute(
        deal_id=deal.id, raised_by_id=user.id, reason=reason,
        pre_dispute_status=deal.status,
        # The auto-release deadline running when the dispute was
        # opened: a dismissed dispute on a buyer-no-show deal
        # restores this instead of minting a fresh 48h (see
        # resolve_dispute) — repeat disputes would otherwise
        # stall the payout forever.
        pre_dispute_auto_release_at=deal.auto_release_at,
    )
    db.session.add(dispute)
    deal.set_status('disputed')
    notify_deal_change(
        deal, 'disputed', _('Dispute opened: "%(title)s"', title=deal.title),
        _('%(name)s opened a dispute — the payment is frozen until '
          'it is resolved.', name=user.full_name),
        actor_id=user.id,
    )
    return dispute, None


def resolve_dispute(dispute, resolver, outcome, resolution=None):
    """Resolve a deal dispute. 'upheld' means the raiser was right:
    the deal is refunded. 'dismissed' means the claim was rejected:
    the deal returns to the status it had when the dispute was
    opened — awaiting_confirmation (fresh clock, confirmations
    reset) when the dispute interrupted confirmation, except on a
    buyer-no-show deal, where the ORIGINAL auto-release deadline
    is restored instead of a fresh 48h (repeat disputes must not
    stall the payout) — or 'active' with its confirmations
    untouched when the buyer disputed pre-handoff (no handoff was
    ever marked, so no fresh auto-release clock starts). A
    group-buy SHARE dispute (contribution_id set) resolves
    per-share instead: upheld refunds ONLY that share, dismissed
    leaves the share held to release with the rest — the deal
    status never changed, so there is nothing to restore.
    Returns (ok, message). Does not commit."""
    deal = db.session.get(Deal, dispute.deal_id)
    if deal is None:
        return False, _('Deal not found.')
    if not can_resolve_deal_dispute(deal, resolver):
        return False, _('You cannot resolve disputes on this deal.')
    if dispute.status not in ('open', 'under_review'):
        return False, _('This dispute is already resolved.')
    if outcome not in ('upheld', 'dismissed'):
        return False, _('Outcome must be upheld or dismissed.')
    if resolver.id == dispute.raised_by_id:
        return False, _('You cannot resolve disputes on this deal.')
    if dispute.contribution_id is not None:
        # A pooled-deal share dispute (group buy, event,
        # collection): upheld refunds ONLY that share (the bulk
        # buy may be fine for the others); dismissed leaves the
        # share held — it releases with the rest at/after the
        # deadline. The deal status never changed when the
        # dispute was opened, so there is nothing to restore.
        # The refund is attempted FIRST — the dispute is only
        # mutated once the money has actually moved.
        contribution = db.session.get(
            DealContribution, dispute.contribution_id)
        if contribution is None:
            return False, _('Dispute not found.')
        if outcome == 'upheld':
            ok, msg = refund_contribution(
                deal, contribution, actor_id=resolver.id)
            if not ok:
                return False, msg
        dispute.outcome = outcome
        dispute.resolution = resolution
        dispute.resolved_by_id = resolver.id
        dispute.resolved_at = utc_now()
        dispute.status = 'resolved'
        # Only the raiser and the organizer hear about a share
        # dispute's outcome — the other participants' shares are
        # unaffected (an upheld refund already notified them both
        # through refund_contribution; a dismissal needs the same
        # two told).
        for recipient_id in {dispute.raised_by_id, deal.poster_id}:
            notify(
                recipient_id, 'deal_resolved',
                _('Dispute resolved: "%(title)s"', title=deal.title),
                _('The dispute was %(outcome)s.', outcome=outcome),
                actor_id=resolver.id, link_url=_deal_link_url(deal),
                send_email=True,
            )
        return True, _('Dispute resolved.')
    if outcome == 'upheld':
        # Attempt the refund FIRST — the dispute is only mutated
        # once the money has actually moved. A failed refund leaves
        # the dispute open (and the route must not commit).
        ok, msg = refund_deal(deal, actor_id=resolver.id)
        if not ok:
            return False, msg
    dispute.outcome = outcome
    dispute.resolution = resolution
    dispute.resolved_by_id = resolver.id
    dispute.resolved_at = utc_now()
    dispute.status = 'resolved'
    if outcome == 'dismissed':
        if deal.status == 'disputed':
            restore = dispute.pre_dispute_status or 'awaiting_confirmation'
            if restore not in ('active', 'awaiting_confirmation'):
                restore = 'awaiting_confirmation'
            deal.set_status(restore)
            if restore == 'awaiting_confirmation':
                # Fresh confirmations — but the clock depends on
                # the kind. On a buyer-no-show deal the ORIGINAL
                # 48h deadline (recorded when the dispute was
                # opened) is restored, clamped to now: minting a
                # fresh 48h here would let repeat disputes stall
                # the payout forever, and if the original deadline
                # already passed while the dispute was open the
                # sweep fires on its next run instead of waiting
                # another 48h. Any other deal keeps the fresh
                # clock (audited Phase 2 behavior for sales/gigs).
                # The reset flags do NOT block auto-release: if
                # neither side confirms before the deadline, the
                # sweep still releases the deal (require_both=False)
                # — the flags only gate the dual-confirmation
                # release path.
                original = _as_aware_utc(
                    dispute.pre_dispute_auto_release_at)
                if deal.buyer_no_show and original is not None:
                    deal.auto_release_at = max(original, utc_now())
                else:
                    deal.auto_release_at = (
                        utc_now() + deal.auto_release_delay())
                deal.buyer_confirmed = False
                deal.seller_confirmed = False
            # An 'active' restore leaves the confirmations and
            # the auto-release clock exactly as they were: no
            # handoff was ever marked, so there is nothing to
            # reset and no fresh clock to start — the sweep only
            # releases awaiting_confirmation deals, so the money
            # cannot auto-release from here.
            if deal.kind == 'milestone':
                # A milestone deal restores to 'active', but the
                # STEP's own 3-day clock is untouched by the
                # restore above — and it kept running while the
                # dispute was open. A step that was awaiting
                # confirmation when the dispute opened would
                # otherwise auto-release the hour the dispute is
                # dismissed when its clock expired during the
                # dispute — and keep only the leftover minutes
                # when it had not. Mint it a fresh 3-day clock
                # ALWAYS on dismissal (gig parity): the poster
                # gets a real window to confirm or dispute again,
                # however long the dispute took.
                step = current_milestone(deal)
                if (step is not None
                        and step.status == 'awaiting_confirmation'):
                    step.auto_release_at = (
                        utc_now() + deal.auto_release_delay())
    notify_deal_change(
        deal, 'resolved', _('Dispute resolved: "%(title)s"', title=deal.title),
        _('The dispute was %(outcome)s.', outcome=outcome),
        actor_id=resolver.id,
    )
    return True, _('Dispute resolved.')


# ---------------------------------------------------------------------------
# Auto-release
# ---------------------------------------------------------------------------

def auto_release_sweep(now=None):
    """Release deals that sat in awaiting_confirmation past their
    auto_release_at with no open dispute — the time-based second
    confirmation. Milestone steps carry their own 3-day clocks, so
    the sweep releases each overdue step on its own (only that
    step's amount moves, never the whole hold). Collections also
    close here: at the deadline a collection moves to
    awaiting_confirmation with its 48h clock (then releases),
    or ends cancelled when nothing was ever held. Returns the
    list of released deal ids. Logs and notifies per deal. Does
    not commit — the caller commits."""
    now = now or utc_now()
    # Collections: at the deadline the collection closes — held
    # contributions enter awaiting_confirmation with the 48h
    # clock (then release); a collection with nothing held ends
    # cancelled instead, so it stops accepting contributions
    # after its deadline. The target does NOT need to be reached
    # — this is not all-or-nothing. A collection that just closed
    # is not released in this same run: its 48h clock starts now.
    for deal in Deal.query.filter(
            Deal.kind == 'collection',
            Deal.status.in_(['held', 'active']),
            Deal.event_date.isnot(None)).all():
        if not _collection_deadline_passed(deal):
            continue
        _collection_close_settle(deal)
        logger.info('Collection %s closed at its deadline', deal.id)
    deals = Deal.query.filter(
        Deal.status == 'awaiting_confirmation',
        Deal.auto_release_at.isnot(None),
        Deal.auto_release_at <= now,
    ).all()
    released = []
    for deal in deals:
        # An open dispute freezes the money — except on a pooled
        # deal, where a per-share dispute freezes one share only:
        # the sweep still runs and the release skips the disputed
        # shares. Only a deal-wide dispute (no contribution
        # attached) blocks a pooled deal's sweep.
        open_disputes = DealDispute.query.filter_by(
            deal_id=deal.id
        ).filter(DealDispute.status.in_(['open', 'under_review']))
        if deal.kind in POOLED_DEAL_KINDS:
            open_disputes = open_disputes.filter(
                DealDispute.contribution_id.is_(None))
        if open_disputes.first() is not None:
            logger.info(
                'Auto-release skipped for deal %s: open dispute', deal.id)
            continue
        ok, msg = release_deal_escrow(deal, require_both=False)
        if ok:
            released.append(deal.id)
            logger.info('Auto-released deal %s: %s', deal.id, msg)
            # A deal the sweep settled as REFUNDED (an all-shares-
            # dead pooled deal — nothing was ever paid out) is not
            # an auto-release: nobody hears "the held payment was
            # released" for $0 that never moved.
            if deal.status == 'refunded':
                continue
            notify_deal_change(
                deal, 'auto_released',
                _('Deal auto-released: "%(title)s"', title=deal.title),
                _('Neither side disputed it in time, so the held payment '
                  'was released.'),
            )
        else:
            logger.info(
                'Auto-release failed for deal %s: %s', deal.id, msg)
    # Milestone steps carry their own 3-day clocks (the deal stays
    # 'active' while steps remain, so the deal loop above never
    # sees them): release each overdue step on its own — only that
    # step's amount moves, never the whole hold. An open dispute
    # on the deal freezes every step.
    overdue_steps = DealMilestone.query.filter(
        DealMilestone.status == 'awaiting_confirmation',
        DealMilestone.auto_release_at.isnot(None),
        DealMilestone.auto_release_at <= now,
    ).all()
    for milestone in overdue_steps:
        deal = db.session.get(Deal, milestone.deal_id)
        if deal is None or deal.status != 'active':
            continue
        open_dispute = DealDispute.query.filter_by(
            deal_id=deal.id
        ).filter(DealDispute.status.in_(
            ['open', 'under_review'])).first()
        if open_dispute is not None:
            logger.info(
                'Auto-release skipped for milestone %s: open dispute',
                milestone.id)
            continue
        ok, msg = release_milestone_escrow(deal, milestone)
        if ok:
            released.append(deal.id)
            logger.info(
                'Auto-released milestone %s of deal %s: %s',
                milestone.id, deal.id, msg)
            notify_deal_change(
                deal, 'auto_released',
                _('Step auto-released: "%(title)s" — %(step)s',
                  title=deal.title, step=milestone.title),
                _('The poster did not confirm the step in 3 days, '
                  'so its share was released.'),
            )
        else:
            logger.info(
                'Auto-release failed for milestone %s: %s',
                milestone.id, msg)
    return released
