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
    DealPayout,
    Group,
    User,
    utc_now,
)
from models.deal import DEAL_PLATFORM_SHARE_PERCENT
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
    share through fund_group_buy_contribution instead.
    Does not commit."""
    if deal.kind == 'group_buy':
        raise ValueError(_(
            'A group buy is funded by its participants — join it '
            'instead.'))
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
    """Notify every participant of a group buy (all contributors)
    and, unless excluded, the organizer, in-app AND by email.
    Used for delivered-mark, release and refunds — the events
    every participant needs to hear about. Never notifies the
    actor about their own action. Does not commit."""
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


def join_group_buy(deal, user):
    """A user joins a group buy: they get a pending
    DealContribution for one share, then fund it through
    Checkout (see fund_group_buy_contribution). The organizer
    never joins their own buy — they are the seller side. One
    contribution per user per deal; joining is refused once the
    count of pending/held contributions reaches max_participants
    (blank = unlimited). Deactivated users cannot join. Only the
    organizer hears about a join — the other participants do
    not. Returns (contribution, None) or (None, error). Does not
    commit."""
    if deal.kind != 'group_buy':
        return None, _('Only a group buy can be joined.')
    if deal.status not in ('held', 'active'):
        return None, _('This group buy is no longer open to join.')
    if user.id == deal.poster_id:
        return None, _("The organizer doesn't join their own group buy.")
    if not getattr(user, 'is_active', True):
        return None, _('This account cannot join a group buy.')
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
        return None, _('You already joined this group buy.')
    if deal.max_participants:
        joined = DealContribution.query.filter_by(
            deal_id=deal.id).filter(
            DealContribution.status.in_(['pending', 'held'])).count()
        if joined >= deal.max_participants:
            return None, _('This group buy is full.')
    contribution = DealContribution(
        deal_id=deal.id, contributor_id=user.id,
        amount=deal.price, status='pending')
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
            return None, _('This group buy is full.')
    notify(
        deal.poster_id, 'deal_taken',
        _('Someone joined your group buy: "%(title)s"', title=deal.title),
        _('%(name)s joined your group buy.', name=user.full_name),
        actor_id=user.id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    return contribution, None


def leave_group_buy(deal, contribution, user):
    """A participant cancels their own PENDING (unpaid) join: the
    contribution is cancelled and its cap slot frees, so another
    user can join. A paid (held) share cannot be left — the money
    is already held, and the remedy there is a dispute. Only the
    joiner themselves can leave their join. Returns (ok, message).
    Does not commit."""
    if deal.kind != 'group_buy':
        return False, _('Only a group buy can be left.')
    if contribution is None or contribution.deal_id != deal.id:
        return False, _('This share was not found.')
    if contribution.contributor_id != user.id:
        return False, _('You can only leave your own group buy join.')
    if contribution.status != 'pending':
        if contribution.status == 'held':
            return False, _(
                'A paid share cannot be left — open a dispute if '
                'something is wrong.')
        return False, _('This share was already paid or cancelled.')
    contribution.status = 'cancelled'
    notify(
        deal.poster_id, 'deal_cancelled',
        _('Someone left your group buy: "%(title)s"', title=deal.title),
        _('%(name)s left your group buy before paying — their '
          'share is open again.', name=user.full_name),
        actor_id=user.id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    return True, _('You left the group buy — your unpaid share was '
                   'cancelled.')


def fund_group_buy_contribution(deal, contribution, success_url,
                                cancel_url):
    """Create the manual-capture Checkout session for one
    participant's share: the share + the 3% transaction fee (the
    participant pays $51.50 for a $50 share). The metadata
    carries the contribution id, so the webhook secures that
    contribution (see mark_contribution_secured). The idempotency
    key is scoped to the contribution, so a double-click never
    creates a second hold for the same share. Returns the
    Checkout URL (None when Stripe is unavailable). The 3% fee is
    recorded on the contribution now — it is deterministic, and
    the refund path needs it even if the webhook never lands.
    Does not commit."""
    if deal.kind != 'group_buy':
        raise ValueError(_(
            'Only a group buy contribution can be funded this way.'))
    if contribution.status != 'pending':
        raise ValueError(_('This share was already paid or cancelled.'))
    total, fee = contribution_checkout_total(contribution.amount)
    contribution.transaction_fee = fee
    metadata = {
        'deal_id': deal.id,
        'contribution_id': contribution.id,
        'buyer_id': str(contribution.contributor_id),
    }
    url = create_checkout_session(
        success_url, cancel_url, to_cents(total),
        f'Paid2Match group buy: {deal.title}',
        metadata=metadata,
        capture_method='manual',
        idempotency_key=(
            f'deal-{deal.id}-contrib-{contribution.id}-{to_cents(total)}'),
    )
    return url


def mark_contribution_secured(deal, contribution, payment_intent,
                              transaction_fee=None):
    """Webhook fulfillment for one group-buy share: a completed
    Checkout session marks the contribution held. Idempotent — a
    redelivered event finds the contribution already held with
    the same PaymentIntent and changes nothing. Only a pending
    contribution on a held/active deal can be secured: a late
    checkout (the deal already delivered / terminal, or the
    contribution already paid by another session) has its
    authorization cancelled at once, like mark_deal_secured —
    otherwise the hold orphans. The contributor must be a real,
    active user. The FIRST secured contribution moves the deal
    held -> active and marks the payment secured; later ones
    leave the status alone. Does not commit."""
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
    if contribution.status != 'pending' or deal.status not in (
            'held', 'active'):
        # Late / duplicate checkout — free the money now. The one
        # exception is a redelivery of the SAME checkout that
        # already secured this share (handled above): its
        # PaymentIntent IS the escrow hold.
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
    notify(
        deal.poster_id, 'deal_funded',
        _('Payment secured for "%(title)s"', title=deal.title),
        _('Stripe is holding %(name)s\'s share — the money is held '
          'until delivery.', name=contributor.full_name),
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
    """Release a delivered group buy, one contribution at a time:
    capture each held share's PaymentIntent in full (share + 3%
    fee), then transfer the organizer's net to their Connect
    account. A contribution with an open dispute is SKIPPED — its
    money stays frozen while the others release. A single
    contribution's capture/transfer failure never completes the
    deal or strands the others: the failed payout stays failed
    and retryable (sweep, onboarding hook, payouts page), the
    contribution stays held, and the deal completes only once
    every contribution is terminal and every payout completed
    (see _maybe_complete_deal). A capture that fails because the
    hold itself is gone (expired / canceled) cancels that share
    instead — there is nothing to capture and nothing to refund,
    so the share drops out rather than blocking the deal, and its
    payout row is removed (see below). A partial release notifies
    the participants whose shares just released — they hear about
    it now, not only if/when the deal completes.
    Returns (ok, message). Does not commit."""
    if deal.status in ('refunded', 'cancelled', 'completed'):
        return False, _('This deal can no longer be paid out.')
    if deal.status != 'awaiting_confirmation':
        # Shares release only after the organizer marks delivered:
        # a manual retry (which bypasses the confirmation gate)
        # must never pay an active buy out early. Payout rows only
        # exist after a release attempt anyway, so this is defense
        # in depth, not the only guard.
        return False, _('This group buy has not been marked delivered yet.')
    held = DealContribution.query.filter_by(
        deal_id=deal.id, status='held').order_by(
        DealContribution.created_at).all()
    if not held:
        if _maybe_complete_deal(deal):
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
        return True, _('No held shares to release.')
    open_disputes = DealDispute.query.filter_by(
        deal_id=deal.id).filter(
        DealDispute.status.in_(['open', 'under_review'])).all()
    disputed_ids = {
        d.contribution_id for d in open_disputes if d.contribution_id
    }
    releasable = [c for c in held if c.id not in disputed_ids]
    if not releasable:
        return False, _(
            'Every held share is frozen by an open dispute.')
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
        notify(
            deal.poster_id, 'payout_pending',
            _('Your group buy payout is waiting on payout setup'),
            _('Your group buy was delivered, but your payout is on '
              'hold until you finish setting up Stripe payouts.'),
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
            payout.failure_reason = 'No payment was secured for this share.'
            payout.set_status('failed')
            if first_error is None:
                first_error = 'No payment was secured for this share.'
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
                notify(
                    contribution.contributor_id, 'deal_cancelled',
                    _('Your group buy share was cancelled: "%(title)s"',
                      title=deal.title),
                    _('The payment hold expired before the delivery '
                      'was released, so your share was cancelled '
                      'and you were not charged.'),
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
            _('Your group buy share was released: "%(title)s"',
              title=deal.title),
            _('Your share was released to the organizer.'),
            actor_id=deal.poster_id, link_url=_deal_link_url(deal),
            send_email=True,
        )
    return True, _('Payout in progress.')


def _release_contribution_hold(contribution):
    """Move one held share's money back to its participant: cancel
    the uncaptured hold, or refund the captured payment in full
    (share + 3% fee — exactly what the participant paid). Sets
    the contribution 'refunded'. Returns (ok, error). Fails
    closed when Stripe cannot be reached — nothing is mutated.
    No deal bookkeeping, no notifications: the caller owns those
    (see refund_contribution / cancel_deal). Does not commit."""
    if contribution.status != 'held':
        return False, _('This share is not held.')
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
    """Deal bookkeeping after one group-buy share was refunded:
    when no held shares remain the deal no longer claims money
    held; when EVERY share was refunded (or cancelled) and none
    was ever released, the deal ends refunded; otherwise, when
    the remaining shares already paid out, the deal may complete.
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
    """Refund one group-buy share in full (an upheld dispute, or
    the organizer cancelling): the participant gets back exactly
    share + 3% fee. Returns (ok, message). Does not commit."""
    if contribution.status != 'held':
        return False, _('This share is not held.')
    ok, error = _release_contribution_hold(contribution)
    if not ok:
        return False, error
    notify(
        contribution.contributor_id, 'deal_refunded',
        _('Your group buy share was refunded: "%(title)s"',
          title=deal.title),
        _('Your share was refunded in full.'),
        actor_id=actor_id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    notify(
        deal.poster_id, 'deal_refunded',
        _('A group buy share was refunded: "%(title)s"',
          title=deal.title),
        _('One participant\'s share was refunded.'),
        actor_id=actor_id, link_url=_deal_link_url(deal),
        send_email=True,
    )
    _group_buy_settle_after_refund(deal)
    return True, _('Share refunded.')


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
    if deal.status != 'held':
        return False, _('This deal is not open to take.')
    if deal.poster_id == user.id:
        return False, _('You cannot take your own deal.')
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
    shares (participants never confirm). Returns (ok, message).
    Does not commit."""
    if deal.kind == 'group_buy':
        return False, _(
            'Group buys release automatically 48 hours after '
            'delivery — there is nothing to confirm.')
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
    still processing or waiting on onboarding stays too. A group
    buy completes only when every contribution is terminal
    (released, refunded or cancelled — no share still held or
    pending) AND every payout is completed: a disputed share
    still frozen, or a share whose transfer is still processing,
    keeps the deal open. Returns True when the deal completed
    here. Does not commit."""
    if deal.kind == 'group_buy':
        contributions = DealContribution.query.filter_by(
            deal_id=deal.id).all()
        if not contributions:
            return False
        if any(c.status in ('pending', 'held')
               for c in contributions):
            return False
        payouts = DealPayout.query.filter_by(deal_id=deal.id).all()
        released = [c for c in contributions if c.status == 'released']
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
        notify_group_buy_participants(
            deal, 'paid',
            _('Group buy paid out: "%(title)s"', title=deal.title),
            _('The held shares were released to the organizer.'),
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
    if require_both and not (deal.buyer_confirmed and deal.seller_confirmed):
        return False, _('Deal is not confirmed by both sides yet.')

    if deal.status in ('refunded', 'cancelled', 'completed'):
        # Terminal deals never pay out again — a refunded or
        # cancelled deal's money is already gone, and a completed
        # deal's payouts are done. (Do NOT rely on Stripe's
        # source_transaction limit to enforce this: the guard
        # belongs here, in the engine.)
        return False, _('This deal can no longer be paid out.')

    if deal.kind == 'group_buy':
        # Per-participant disputes freeze one share, not the deal:
        # only a deal-wide dispute (no contribution attached)
        # blocks the whole release — release_group_buy_escrow
        # skips the disputed shares itself and releases the rest.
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
        # A group buy never dual-confirms (participants never
        # confirm; the organizer's delivery mark is the only
        # confirmation), so without this an organizer who finishes
        # Connect setup before the 48h deadline would wait for the
        # sweep instead of being retried at once.
        group_buy_awaiting = (
            deal.kind == 'group_buy'
            and deal.status == 'awaiting_confirmation')
        if not (dual_confirmed or auto_release_due or group_buy_awaiting):
            continue
        seen_deal_ids.add(deal.id)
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

def cancel_deal(deal, user):
    """Cancel a deal. An uncaptured hold is cancelled (the money is
    released); a captured payment is refunded. A group buy cancels
    from awaiting_confirmation too (before release) and refunds
    EVERY held share. Returns (ok, message). Does not commit."""
    cancellable = ('draft', 'held', 'active')
    if deal.kind == 'group_buy':
        cancellable = (
            'draft', 'held', 'active', 'awaiting_confirmation')
    if deal.status not in cancellable:
        return False, _('This deal can no longer be cancelled.')
    if user.id != deal.poster_id and getattr(user, 'role', None) != 'admin':
        return False, _('Only the poster can cancel this deal.')
    if deal.kind == 'group_buy':
        # A share already released to the organizer cannot be
        # taken back — the participant paid for a buy that was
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
            return False, _(
                'This group buy can no longer be cancelled — some '
                'shares have already been paid out.')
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
            ok, error = _release_contribution_hold(contribution)
            if not ok:
                return False, error
        # An open share dispute does not survive the cancel: the
        # share was refunded by the cancellation, so the raiser
        # was made whole — close the dispute as upheld instead of
        # leaving it open forever (a refunded share can never be
        # resolved afterwards: "This share is not held.").
        for dispute in DealDispute.query.filter_by(
                deal_id=deal.id).filter(
                DealDispute.status.in_(['open', 'under_review'])).all():
            dispute.outcome = 'upheld'
            dispute.resolution = _(
                'Cancelled — the share was refunded.')
            dispute.resolved_by_id = user.id
            dispute.resolved_at = utc_now()
            dispute.status = 'resolved'
        deal.payment_status = 'refunded'
        deal.set_status('cancelled')
        notify_group_buy_participants(
            deal, 'cancelled',
            _('Group buy cancelled: "%(title)s"', title=deal.title),
            _('The group buy was cancelled — every held share was '
              'refunded.'),
            actor_id=user.id,
        )
        return True, _('Group buy cancelled — every held share was '
                       'refunded.')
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
            # alone, never the reward (deal_capture_amount).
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
            # alone, never the reward (deal_capture_amount).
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
    when the group admin is a party). On a group buy every
    participant is a party too, so no contributor may arbitrate
    one either."""
    if user is None:
        return False
    if user.id in (deal.poster_id, deal.fulfiller_id):
        return False
    if deal.kind == 'group_buy':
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
    the money cannot move until it is resolved. On a group buy the
    dispute is PER-PARTICIPANT: only a participant whose share is
    held can dispute (from 'active', like a deposit, or from
    'awaiting_confirmation' inside the 48h window), the dispute
    names their contribution, and the deal itself does NOT move
    to 'disputed' — the other shares still release on time while
    this one stays frozen. Returns (dispute, error). Does not
    commit."""
    if deal.status not in ('active', 'awaiting_confirmation'):
        return None, _('This deal cannot be disputed right now.')
    if deal.kind == 'group_buy':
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
            return None, _(
                'Only a participant whose share is held can dispute '
                'this group buy.')
        existing = DealDispute.query.filter_by(
            deal_id=deal.id, contribution_id=contribution.id
        ).filter(DealDispute.status.in_(
            ['open', 'under_review'])).first()
        if existing is not None:
            return None, _('Your share already has an open dispute.')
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
            _('%(name)s opened a dispute on their share — that '
              'share is frozen until it is resolved.',
              name=user.full_name),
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
        # A group-buy share dispute: upheld refunds ONLY that
        # share (the bulk buy may be fine for the others);
        # dismissed leaves the share held — it releases with the
        # rest at/after the deadline. The deal status never
        # changed when the dispute was opened, so there is
        # nothing to restore. The refund is attempted FIRST —
        # the dispute is only mutated once the money has
        # actually moved.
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
    confirmation. Returns the list of released deal ids. Logs and
    notifies per deal. Does not commit — the caller commits."""
    now = now or utc_now()
    deals = Deal.query.filter(
        Deal.status == 'awaiting_confirmation',
        Deal.auto_release_at.isnot(None),
        Deal.auto_release_at <= now,
    ).all()
    released = []
    for deal in deals:
        # An open dispute freezes the money — except on a group
        # buy, where a per-share dispute freezes one share only:
        # the sweep still runs and the release skips the disputed
        # shares. Only a deal-wide dispute (no contribution
        # attached) blocks a group buy's sweep.
        open_disputes = DealDispute.query.filter_by(
            deal_id=deal.id
        ).filter(DealDispute.status.in_(['open', 'under_review']))
        if deal.kind == 'group_buy':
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
            notify_deal_change(
                deal, 'auto_released',
                _('Deal auto-released: "%(title)s"', title=deal.title),
                _('Neither side disputed it in time, so the held payment '
                  'was released.'),
            )
        else:
            logger.info(
                'Auto-release failed for deal %s: %s', deal.id, msg)
    return released
