"""Payments service — Stripe Connect escrow, payouts and webhooks (M2).

Money flows through Stripe Connect in CAD:

* A poster "secures" a paid need with a Checkout session whose
  PaymentIntent uses manual capture — the money is authorized, not
  taken. That is the escrow.
* When both sides confirm the match, the PaymentIntent is captured and
  the referrer's share is transferred to their Connect Express account
  (``stripe.Transfer.create`` with ``source_transaction`` — the
  separate-charges-and-transfers flow). The platform fee is retained
  by transferring only the net amount: Stripe's Transfer API has no
  ``application_fee_amount`` parameter, and the referrer is not known
  at authorize time, so the fee cannot be set on the charge either.
  The fee is recorded on the Payout and Match rows instead.
* The referrer's Connect account pays out to their bank on Stripe's
  schedule; ``payout.*`` webhooks are informational for us.

M4 chains: when the winning referral came through someone's share,
the referrer's net splits 70/30 with the sharer (utils/chains.py).
The match then has TWO Payout rows — the referrer's ('referral') and
the sharer's ('chain_share') — each with its own transfer, status,
and Connect onboarding requirement. A payout whose recipient has not
finished onboarding waits without blocking the other payout. The
platform fee is recorded once, on the referrer payout.

Every function that touches the database does NOT commit — the caller
commits. That keeps route handlers and webhook handlers in control of
the transaction.

Stripe calls are made through the ``stripe`` module directly so tests
can patch them (``stripe.PaymentIntent.capture`` etc.) — no network
calls in tests.
"""

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

import stripe
from flask import current_app
from sqlalchemy.exc import IntegrityError

from extensions import db
from models import (
    AdminSettings,
    ConnectAccount,
    DealContribution,
    DealPayout,
    Dispute,
    Group,
    Match,
    Payout,
    utc_now,
)
from utils.chains import compute_chain_split, resolve_chain_sharer
from utils.notifications import notify

logger = logging.getLogger(__name__)

# Paid2Match is a Canadian product — all money moves in CAD.
CURRENCY = 'cad'

# Stripe's per-charge maximum, in minor units ($999,999.99). Amounts
# above it can never complete a Checkout session — validate them at
# the form instead of failing server-side with a misleading error.
STRIPE_MAX_CENTS = 99_999_999

# Platform fee: admin-configurable, default 20%. Founding referrers
# (admin-set flag) pay 15% for their first 12 months — the window is
# enforced by founding_benefit_active() below, from
# User.founding_referrer_since (set when the admin grants the flag).
# A flag with no start date is grandfathered (flagged before the
# window was tracked — e.g. set directly in the DB or in tests).
PLATFORM_FEE_SETTING_KEY = 'PLATFORM_FEE_PERCENT'
DEFAULT_PLATFORM_FEE_PERCENT = 20
FOUNDING_REFERRER_FEE_PERCENT = 15
FOUNDING_WINDOW_DAYS = 365
MAX_PLATFORM_FEE_PERCENT = 50

# Group split (gap 2, reworked 2026-12-05): on a hire from a
# group-attributed need (Bounty.group_id), the post-fee remainder
# (the reward MINUS Stripe's fee, compute_split_base) splits three
# ways — the referrer gets the share the group admin set for the
# group (Group.referrer_share_pct, default 80), the admin gets
# whatever is left of 95% after that, and Paid2Match always keeps
# 5% (Remus, 2026-12-05 — full flexibility for the admin; the
# ONLY thing imposed is the platform's 5%). The one exception: a
# founding referrer's 15% fee means the platform's 5 points go to
# the referrer instead, so the split is (setting + 5) / admin /
# 0% — the founding headline $82.28 / $14.52 / $0.00 on $100 is
# unchanged. The rate that applies to a hire is the one LOCKED on
# the need when it was posted (Bounty.referrer_share_pct), never
# the group's live setting.
DEFAULT_GROUP_REFERRER_SHARE_PCT = 80
GROUP_PLATFORM_SHARE_PERCENT = 5


# ---------------------------------------------------------------------------
# Configuration / helpers
# ---------------------------------------------------------------------------

def stripe_enabled():
    """Whether payments are switched on (the kill-switch)."""
    return bool(current_app.config.get('STRIPE_ENABLED', True))


def _set_api_key():
    """Load the Stripe secret key into the client. Returns False when
    no key is configured."""
    secret = AdminSettings.get('STRIPE_SECRET_KEY')
    if not secret:
        return False
    stripe.api_key = secret
    return True


def _stripe_get(obj, key, default=None):
    """Read a field from a Stripe object, whether it is a StripeObject
    (attribute access), a plain dict, or a test double."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def to_cents(amount):
    """Convert a dollar amount to integer cents (half-up rounding)."""
    return int(
        (Decimal(str(amount)) * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    )


def idempotency_key_for(prefix, *parts):
    """A deterministic idempotency key for a Checkout creation, with
    a one-minute bucket: a double-click (same buyer, same item, same
    price, same minute) returns the SAME Stripe session instead of
    a second charge, while a deliberate repeat purchase a minute
    later gets a fresh key. Every price-determining value belongs
    in the parts — two purchases that differ in price must never
    share a key (Stripe rejects a reused key with different
    parameters)."""
    import time

    bucket = int(time.time()) // 60
    return '-'.join([prefix, *[str(p) for p in parts], str(bucket)])


def get_platform_fee_percent():
    """The platform fee percentage from settings, clamped to 0–50."""
    raw = AdminSettings.get(PLATFORM_FEE_SETTING_KEY)
    try:
        value = int(raw) if raw is not None else DEFAULT_PLATFORM_FEE_PERCENT
    except (TypeError, ValueError):
        return DEFAULT_PLATFORM_FEE_PERCENT
    return max(0, min(MAX_PLATFORM_FEE_PERCENT, value))


def founding_benefit_active(user):
    """Whether a founding referrer is still inside the 12-month
    window: the flag is set and the grant started less than
    FOUNDING_WINDOW_DAYS ago. A flag with no recorded start date is
    grandfathered (it predates window tracking). Used for both the
    15% fee and free Pro — the two founding benefits share one
    window, so they expire together."""
    if user is None or not getattr(user, 'founding_referrer', False):
        return False
    since = getattr(user, 'founding_referrer_since', None)
    if since is None:
        return True
    if since.tzinfo is not None:
        since = since.replace(tzinfo=None)
    now = utc_now()
    if now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    return (now - since).days < FOUNDING_WINDOW_DAYS


def fee_rate_for(referrer):
    """The fee percentage that applies to one referrer: 15% for
    founding referrers inside their 12-month window, the configured
    platform fee otherwise."""
    if founding_benefit_active(referrer):
        return FOUNDING_REFERRER_FEE_PERCENT
    return get_platform_fee_percent()


def compute_payout_amounts(reward, fee_percent):
    """Split a reward into (gross, platform fee, net to referrer)."""
    gross = Decimal(str(reward))
    fee = (gross * Decimal(fee_percent) / 100).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    return gross, fee, gross - fee


def stripe_fee_for(reward):
    """Stripe's processing fee on a reward: 2.9% + $0.30. The rates
    live in config (STRIPE_FEE_PERCENT / STRIPE_FEE_FIXED) — the
    same rates the refund path in bounties/routes.py uses, with the
    same defaults."""
    reward = Decimal(str(reward))
    pct = Decimal(str(current_app.config.get('STRIPE_FEE_PERCENT', 2.9)))
    fixed = Decimal(str(current_app.config.get('STRIPE_FEE_FIXED', 0.30)))
    return (reward * pct / 100 + fixed).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )


def compute_split_base(reward):
    """The amount a group hire splits: the reward minus Stripe's
    fee on the reward (Remus, 2026-12-04). Floored at zero — a
    reward smaller than Stripe's fee has nothing to split. The
    poster's 3% transaction fee is NOT part of this base; it stays
    with the platform."""
    reward = Decimal(str(reward))
    return max(Decimal('0'), reward - stripe_fee_for(reward))


def _fee_rate_pct(gross, fee):
    """Recover the locked fee RATE (a whole percent) from the locked
    fee amount. The locked fee is quantized to the cent, so
    fee/gross sits a hair below the rate — but fee rates are always
    whole percents (get_platform_fee_percent returns int; founding
    is 15), and the paid-need floor is $50, so fee/gross is within
    0.01 points of the rate — rounding to the nearest whole percent
    recovers it exactly. Both the admin cap and the referrer's
    share use this, so the two never disagree about the rate."""
    gross = Decimal(str(gross))
    fee = Decimal(str(fee))
    if gross <= 0:
        return Decimal('0')
    return (fee * 100 / gross).quantize(
        Decimal('1'), rounding=ROUND_HALF_UP
    )


def locked_referrer_share_pct(bounty):
    """The referrer's share (whole percents of the post-fee base)
    that applies to a hire from this need: the rate LOCKED on the
    need when it was posted (Bounty.referrer_share_pct), falling
    back to the group's live setting for rows posted before the
    lock existed, then the 80 default. Clamped to 0-95 — the only
    bounds the admin's choice has (Remus, 2026-12-05)."""
    share = None
    if bounty is not None:
        share = getattr(bounty, 'referrer_share_pct', None)
        if share is None and getattr(bounty, 'group_id', None):
            group = db.session.get(Group, bounty.group_id)
            if group is not None:
                share = group.referrer_share_pct
    if share is None:
        share = DEFAULT_GROUP_REFERRER_SHARE_PCT
    return max(0, min(95, int(share)))


def compute_group_admin_amount(gross, fee, referrer_share_pct=DEFAULT_GROUP_REFERRER_SHARE_PCT):
    """The group admin's cut of a hire: whatever is left of the
    95% after the referrer's share (the admin sets the referrer's
    share for their group; Paid2Match always keeps 5%). This is
    the plugged amount from split_group_hire_amounts — the admin
    absorbs the rounding, never the referrer. The old cap (admin
    <= the platform's fee-rate share of the base) is gone: the
    split is defined by the group's setting now, not by the fee
    rate. Returns a Decimal, half-up to the cent."""
    return split_group_hire_amounts(gross, fee, referrer_share_pct)[1]


def split_group_hire_amounts(gross, fee, referrer_share_pct=DEFAULT_GROUP_REFERRER_SHARE_PCT):
    """Pure split of a group hire: (referrer_net, admin_amount,
    platform_share), all Decimals. The three always sum to the
    post-fee split base (the reward minus Stripe's fee,
    compute_split_base) exactly. The referrer gets the share the
    group admin set (referrer_share_pct, default 80) — plus the
    platform's 5 points when the referrer is a founding referrer
    (15% fee), so the founding split at the default is 85 / 15 /
    0. The admin gets whatever is left of the 95% after the
    referrer. Paid2Match always keeps 5% of the base (0% for a
    founding referrer). The admin is the plug: the referrer and
    the platform are both rounded directly, and the admin takes
    the residual, so the admin absorbs the rounding — never the
    referrer, and the platform stays within a cent of its 5%
    (the one edge: at referrer 95 with both other shares hitting
    exactly .5c, the admin would go a cent negative, so it floors
    at 0 and the platform gives up that cent instead)."""
    gross = Decimal(str(gross))
    fee = Decimal(str(fee))
    base = compute_split_base(gross)
    if gross <= 0 or base <= 0:
        return Decimal('0'), Decimal('0'), Decimal('0')
    if referrer_share_pct is None:
        referrer_share_pct = DEFAULT_GROUP_REFERRER_SHARE_PCT
    referrer_share_pct = max(0, min(95, int(referrer_share_pct)))
    fee_rate_pct = _fee_rate_pct(gross, fee)
    founding = fee_rate_pct == FOUNDING_REFERRER_FEE_PERCENT
    referrer_pct = referrer_share_pct + (
        GROUP_PLATFORM_SHARE_PERCENT if founding else 0)
    referrer_net = (base * Decimal(referrer_pct) / 100).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    platform_share = Decimal('0') if founding else (
        base * Decimal(GROUP_PLATFORM_SHARE_PERCENT) / 100
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    admin_amount = base - referrer_net - platform_share
    if admin_amount < 0:
        admin_amount = Decimal('0')
        platform_share = base - referrer_net
    return referrer_net, admin_amount, platform_share


# ---------------------------------------------------------------------------
# Checkout (escrow authorization)
# ---------------------------------------------------------------------------

def create_checkout_session(success_url, cancel_url, amount_cents,
                            description, metadata=None, capture_method='automatic',
                            idempotency_key=None):
    """Create a Stripe Checkout session (CAD) and return its URL, or
    None when Stripe is unavailable. ``capture_method='manual'``
    authorizes without capturing — the escrow flow for securing a
    need. Upgrades stay immediate-capture ('automatic').
    ``idempotency_key`` (when given) makes a double-click or a
    retried request return the SAME session instead of creating a
    second charge — pass a deterministic key for flows where a
    duplicate session would orphan money (escrow)."""
    if not stripe_enabled():
        return None
    if not _set_api_key():
        return None
    params = {
        'payment_method_types': ['card'],
        'line_items': [{
            'price_data': {
                'currency': CURRENCY,
                'product_data': {'name': description},
                'unit_amount': int(amount_cents),
            },
            'quantity': 1,
        }],
        'mode': 'payment',
        'success_url': success_url,
        'cancel_url': cancel_url,
        'metadata': metadata or {},
    }
    if capture_method == 'manual':
        params['payment_intent_data'] = {'capture_method': 'manual'}
    if idempotency_key:
        params['idempotency_key'] = idempotency_key
    try:
        session = stripe.checkout.Session.create(**params)
    except stripe.error.StripeError as exc:
        logger.error('Checkout session creation failed: %s', exc)
        return None
    return _stripe_get(session, 'url')


def create_subscription_checkout_session(success_url, cancel_url,
                                         amount_cents, description,
                                         metadata=None, interval='month',
                                         idempotency_key=None):
    """Create a Stripe Checkout session in subscription mode (M3: Pro
    $9/month, recurring bumps $5/month). The price is built inline
    (no pre-created Price in the Stripe dashboard), so the code works
    the moment the platform account is approved. Returns the Checkout
    URL, or None when Stripe is unavailable. ``idempotency_key``
    (when given) makes a double-click return the SAME session
    instead of creating a second subscription that would keep
    charging with no local row."""
    if not stripe_enabled():
        return None
    if not _set_api_key():
        return None
    try:
        session = stripe.checkout.Session.create(
            payment_method_types=['card'],
            line_items=[{
                'price_data': {
                    'currency': CURRENCY,
                    'product_data': {'name': description},
                    'unit_amount': int(amount_cents),
                    'recurring': {'interval': interval},
                },
                'quantity': 1,
            }],
            mode='subscription',
            success_url=success_url,
            cancel_url=cancel_url,
            metadata=metadata or {},
            **({'idempotency_key': idempotency_key} if idempotency_key else {}),
        )
    except stripe.error.StripeError as exc:
        logger.error('Subscription checkout creation failed: %s', exc)
        return None
    return _stripe_get(session, 'url')


def cancel_subscription_at_period_end(subscription_id):
    """Set cancel_at_period_end on a Stripe subscription (access runs
    to the end of the paid period). Returns (ok, error)."""
    if not stripe_enabled():
        return False, 'Payments are currently unavailable.'
    if not _set_api_key():
        return False, 'Stripe is not configured.'
    try:
        stripe.Subscription.modify(
            subscription_id,
            cancel_at_period_end=True,
        )
    except stripe.error.StripeError as exc:
        logger.error(
            'Subscription cancel failed for %s: %s', subscription_id, exc
        )
        return False, str(exc)
    return True, None


# ---------------------------------------------------------------------------
# Connect Express onboarding
# ---------------------------------------------------------------------------

def create_connect_account(user):
    """Create a Stripe Express account for a referrer and store the
    local mirror row. Returns (ConnectAccount, error)."""
    existing = ConnectAccount.query.filter_by(user_id=user.id).first()
    if existing:
        return existing, None
    if not stripe_enabled():
        return None, 'Payments are currently unavailable.'
    if not _set_api_key():
        return None, 'Stripe is not configured.'
    try:
        account = stripe.Account.create(
            type='express',
            country='CA',
            email=user.email,
            capabilities={
                'card_payments': {'requested': True},
                'transfers': {'requested': True},
            },
            metadata={'user_id': user.id},
            # One Connect account per user: a double-clicked setup
            # returns the same Stripe account instead of creating an
            # orphaned second one.
            idempotency_key=f'connect-{user.id}',
        )
    except stripe.error.StripeError as exc:
        logger.error('Connect account creation failed for %s: %s', user.id, exc)
        return None, str(exc)
    connect = ConnectAccount(
        user_id=user.id,
        stripe_account_id=_stripe_get(account, 'id'),
        onboarding_status='pending',
    )
    db.session.add(connect)
    try:
        db.session.flush()
    except IntegrityError:
        # Two simultaneous setups raced past the existing-row check
        # — the loser reuses the winner's row (user_id is unique)
        # instead of 500ing.
        db.session.rollback()
        existing = ConnectAccount.query.filter_by(user_id=user.id).first()
        if existing is None:
            raise
        return existing, None
    return connect, None


def create_account_link(connect_account, return_url, refresh_url):
    """Create an onboarding link for a Connect account. Returns the
    URL, or None on failure."""
    if not _set_api_key():
        return None
    try:
        link = stripe.AccountLink.create(
            account=connect_account.stripe_account_id,
            refresh_url=refresh_url,
            return_url=return_url,
            type='account_onboarding',
        )
    except stripe.error.StripeError as exc:
        logger.error(
            'AccountLink creation failed for %s: %s',
            connect_account.stripe_account_id, exc,
        )
        return None
    return _stripe_get(link, 'url')


def _sync_connect_account(connect, account_obj):
    """Copy the live Stripe account state onto the local mirror row.
    Returns True when payouts became newly enabled."""
    was_ready = connect.is_ready
    connect.charges_enabled = bool(_stripe_get(account_obj, 'charges_enabled'))
    connect.payouts_enabled = bool(_stripe_get(account_obj, 'payouts_enabled'))
    connect.details_submitted = bool(_stripe_get(account_obj, 'details_submitted'))
    requirements = _stripe_get(account_obj, 'requirements') or {}
    due = _stripe_get(requirements, 'currently_due') or []
    connect.requirements_due = json.dumps(due) if due else None
    if connect.payouts_enabled:
        connect.onboarding_status = 'complete'
    elif connect.details_submitted and due:
        connect.onboarding_status = 'restricted'
    else:
        connect.onboarding_status = 'pending'
    db.session.flush()
    return connect.is_ready and not was_ready


def refresh_connect_account(connect):
    """Re-read a Connect account from Stripe and sync the local row.
    Returns (ok, newly_ready)."""
    if not _set_api_key():
        return False, False
    try:
        account = stripe.Account.retrieve(connect.stripe_account_id)
    except stripe.error.StripeError as exc:
        logger.error(
            'Connect account retrieve failed for %s: %s',
            connect.stripe_account_id, exc,
        )
        return False, False
    return True, _sync_connect_account(connect, account)


# ---------------------------------------------------------------------------
# PaymentIntent capture / cancel / refund
# ---------------------------------------------------------------------------

def ensure_captured(payment_intent_id, amount_to_capture=None):
    """Capture a PaymentIntent if it is still awaiting capture.
    Returns (ok, error). A PI that is already captured (pre-M2
    immediate-capture payments) counts as success. Loads the API
    key first — earlier versions relied on whatever key a previous
    call in the same process had set, so in a fresh worker the
    capture failed even with keys configured.

    ``amount_to_capture`` (cents) is a PARTIAL capture: Stripe
    captures only that much of the authorized amount and the
    remainder auto-releases on Stripe's clock. Phase 1 deals use
    it — a rewarded gig with no referrer captures only the price,
    never the reward. None (the default) captures in full, which
    is the bounty behaviour and stays unchanged."""
    if not _set_api_key():
        return False, 'Stripe is not configured.'
    try:
        intent = stripe.PaymentIntent.retrieve(payment_intent_id)
    except stripe.error.StripeError as exc:
        return False, str(exc)
    status = _stripe_get(intent, 'status')
    if status == 'succeeded':
        return True, None
    if status != 'requires_capture':
        return False, f'Payment is {status!r} — it cannot be captured.'
    try:
        if amount_to_capture is not None:
            stripe.PaymentIntent.capture(
                payment_intent_id,
                amount_to_capture=int(amount_to_capture))
        else:
            stripe.PaymentIntent.capture(payment_intent_id)
    except stripe.error.StripeError as exc:
        return False, str(exc)
    return True, None


def cancel_authorization(payment_intent_id):
    """Cancel an uncaptured PaymentIntent (releases the hold on the
    poster's card). Returns (ok, error). A captured PI cannot be
    cancelled — refund it instead. Loads the API key first (see
    ensure_captured)."""
    if not _set_api_key():
        return False, 'Stripe is not configured.'
    try:
        intent = stripe.PaymentIntent.retrieve(payment_intent_id)
    except stripe.error.StripeError as exc:
        return False, str(exc)
    status = _stripe_get(intent, 'status')
    if status == 'canceled':
        return True, None
    if status == 'succeeded':
        return False, 'Payment was already captured — refund it instead.'
    try:
        stripe.PaymentIntent.cancel(payment_intent_id)
    except stripe.error.StripeError as exc:
        return False, str(exc)
    return True, None


def payment_intent_status(payment_intent_id):
    """The current status of a PaymentIntent (e.g. 'requires_capture',
    'succeeded', 'canceled'), or None when Stripe cannot be reached."""
    if not _set_api_key():
        return None
    try:
        intent = stripe.PaymentIntent.retrieve(payment_intent_id)
    except stripe.error.StripeError:
        return None
    return _stripe_get(intent, 'status')


def payment_intent_amounts(payment_intent_id):
    """(status, amount_cents, amount_received_cents) for a
    PaymentIntent, or (None, None, None) when Stripe cannot be
    reached. ``amount`` is what the PI authorized; ``amount_received``
    is what was actually captured (0 until a capture lands, and the
    step amount after a partial capture of a step + 3% hold). A
    field Stripe does not report comes back None, so callers can
    tell 'unreadable' from 'zero' — a missing amount_received must
    never be read as 'nothing was captured'."""
    if not _set_api_key():
        return None, None, None
    try:
        intent = stripe.PaymentIntent.retrieve(payment_intent_id)
    except stripe.error.StripeError:
        return None, None, None
    return (
        _stripe_get(intent, 'status'),
        _stripe_get(intent, 'amount'),
        _stripe_get(intent, 'amount_received'),
    )


def charge_transferred_cents(payment_intent_id):
    """Cents already transferred OUT of the charge behind this
    PaymentIntent — 0 when nothing drew on it, None when Stripe
    cannot be reached (fail closed: callers must refuse the
    refund, never guess). A transfer that was later fully
    reversed does not count (its money came back, so a refund
    of the charge is safe again); a partially reversed transfer
    counts for the unreversed remainder.

    Why this exists: a release can crash AFTER Transfer.create
    but before the commit that records the payout row — the
    transfer exists at Stripe, the database knows nothing. A
    cancel or upheld dispute that refunds the succeeded PI in
    full at that moment double-pays (poster refunded, provider
    keeps the transfer). Every refund path checks this first
    and refuses while a transfer is outstanding; the
    transfer.paid webhook's orphan reconciliation then completes
    the books.

    Mechanism: real Stripe's Transfer.list has NO
    source_transaction filter (only created / destination /
    transfer_group / pagination), so the recent transfers are
    listed and matched client-side by source_transaction. This
    codebase always passes the PaymentIntent id as
    source_transaction; real Stripe records the CHARGE id there
    instead, so both the PI id and the PI's latest_charge are
    matched. The list is most-recent-first and the transfer in
    question is by construction recent (it landed between the
    capture and the cancel), so a bounded page walk (5 pages of
    100) covers it — and if the walk is still paginated after
    the cap, the answer is None (unverifiable), never a partial
    total that could miss the transfer and green-light a
    double-pay."""
    if not _set_api_key():
        return None
    try:
        intent = stripe.PaymentIntent.retrieve(payment_intent_id)
    except stripe.error.StripeError:
        return None
    latest_charge = _stripe_get(intent, 'latest_charge')
    if isinstance(latest_charge, dict):
        latest_charge = _stripe_get(latest_charge, 'id')
    sources = {payment_intent_id}
    if latest_charge:
        sources.add(latest_charge)
    total = 0
    starting_after = None
    saw_end = False
    try:
        for _page in range(5):
            kwargs = {'limit': 100}
            if starting_after is not None:
                kwargs['starting_after'] = starting_after
            page = stripe.Transfer.list(**kwargs)
            transfers = _stripe_get(page, 'data') or []
            for transfer in transfers:
                source = _stripe_get(transfer, 'source_transaction')
                if isinstance(source, dict):
                    source = _stripe_get(source, 'id')
                if source not in sources:
                    continue
                amount = _stripe_get(transfer, 'amount') or 0
                reversed_amount = (
                    _stripe_get(transfer, 'amount_reversed') or 0)
                total += max(
                    0, int(amount) - int(reversed_amount))
            if not _stripe_get(page, 'has_more'):
                saw_end = True
                break
            if not transfers:
                # Contradictory page (claims more, shows none) —
                # the walk cannot prove it saw everything.
                return None
            starting_after = _stripe_get(transfers[-1], 'id')
    except stripe.error.StripeError:
        return None
    except Exception as exc:  # noqa: BLE001 - refund guard fails closed
        logger.warning(
            'charge_transferred_cents(%s): unexpected error listing '
            'transfers (%s) — treating payout status as unverifiable',
            payment_intent_id, exc)
        return None
    if not saw_end:
        # The walk hit the page cap with more transfers behind
        # it: the total may have missed the transfer in question,
        # so the payout status is unverifiable — fail closed.
        return None
    return total


def create_refund(payment_intent_id, amount_cents):
    """Refund a captured PaymentIntent (partial refunds allowed).
    Returns (refund_id, error). Idempotent: the same
    (payment_intent, amount) refunded twice within Stripe's 24h
    idempotency window creates only ONE refund, so a double-clicked
    cancel or a retried request cannot refund the poster twice."""
    if not _set_api_key():
        return None, 'Stripe is not configured.'
    try:
        refund = stripe.Refund.create(
            payment_intent=payment_intent_id,
            amount=int(amount_cents),
            idempotency_key=f'refund-{payment_intent_id}-{int(amount_cents)}',
        )
    except stripe.error.StripeError as exc:
        return None, str(exc)
    return _stripe_get(refund, 'id'), None


# ---------------------------------------------------------------------------
# Escrow release (capture + transfer)
# ---------------------------------------------------------------------------

def _locked_payout_amounts(match):
    """(gross, fee, net) for a match, honoring the fee locked in at
    match creation. confirm_match records match.platform_fee /
    match.payout_amount when the match is created; those figures
    are what the referrer was promised. Recomputing from the
    CURRENT fee setting would silently change the payout if an
    admin changed the rate (or the referrer's founding flag)
    between the first and second confirmation. Legacy matches
    with no recorded fee fall back to the current rate."""
    if match.platform_fee is not None and match.payout_amount is not None:
        gross = Decimal(str(match.payout_amount))
        fee = Decimal(str(match.platform_fee))
        return gross, fee, gross - fee
    return compute_payout_amounts(
        float(match.bounty.reward_amount or 0), fee_rate_for(match.hunter)
    )


def _resolve_group_admin(match):
    """The (admin_id, amount) for a group-attributed match, or None.
    The admin is the group admin of the hire's need — never the
    poster (paying the poster a share of their own reward would be
    a rebate). The amount is the admin's share of the post-fee
    split base — whatever is left of the 95% after the referrer's
    share, as set by the group admin and locked on the need at
    posting (locked_referrer_share_pct)."""
    bounty = match.bounty
    if bounty is None or not getattr(bounty, 'group_id', None):
        return None
    group = db.session.get(Group, bounty.group_id)
    if group is None or not group.admin_id:
        return None
    if group.admin_id == bounty.poster_id:
        return None
    gross, fee, _net = _locked_payout_amounts(match)
    amount = compute_group_admin_amount(
        gross, fee, locked_referrer_share_pct(bounty))
    if amount <= 0:
        return None
    return group.admin_id, amount


def expected_group_admin_amount(match):
    """The group admin's share for a match, after the rounding plug
    (see split_group_hire_amounts) — the amount the admin route
    compares a manual payout against. None when there is no group
    admin to pay (no group, no admin, the poster is the admin, or a
    zero share)."""
    if _resolve_group_admin(match) is None:
        return None
    gross, fee, _net = _locked_payout_amounts(match)
    return split_group_hire_amounts(
        gross, fee, locked_referrer_share_pct(match.bounty))[1]


def _find_or_create_payouts(match):
    """The (referrer, chain, group_admin) Payout rows for a match,
    creating them (with the fee locked in at the current rate) when
    they do not exist yet. The chain payout exists only when the
    referral came through a valid share (utils/chains.resolve_chain_sharer).
    The group-admin payout exists only when the hire's need is
    group-attributed (Bounty.group_id) and the group has an admin who
    is not the poster. A group hire splits the POST-FEE base (the
    reward minus Stripe's fee, compute_split_base) even when no admin
    row is created (no admin, or the poster is the admin): the
    referrer gets the share the group admin set for the group
    (locked on the need at posting — see locked_referrer_share_pct),
    the admin gets whatever is left of the 95% after that, and
    Paid2Match always keeps 5% of the base (0% for a founding
    referrer, whose 5 points go to the referrer instead), so the
    three shares always sum to the base exactly. The admin is the
    plug for rounding (see split_group_hire_amounts).
    The referrer payout's platform_fee records that retained share
    (for a non-group hire it is the locked fee, as before); the match keeps the NOMINAL locked fee
    (match.platform_fee — the rate, not the retained share), so a
    retry recomputes the same split. The chain and group payouts'
    fees are 0. The split is decided once, at creation: a referrer
    payout created without a chain or a group admin never gains one
    later (the referrer was already promised the full net).
    Returns (referrer_payout, chain_payout_or_None,
    group_payout_or_None, created)."""
    referrer_payout = Payout.query.filter_by(
        match_id=match.id, kind='referral'
    ).first()
    chain_payout = Payout.query.filter_by(
        match_id=match.id, kind='chain_share'
    ).first()
    # A group-admin row can only exist when the hire's need carries
    # a group (Bounty.group_id, stamped at posting and never
    # changed) — skip the lookup entirely for non-group needs, so
    # the common case pays no extra query.
    group_payout = None
    if getattr(match.bounty, 'group_id', None):
        group_payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin'
        ).first()
    if referrer_payout is not None:
        return referrer_payout, chain_payout, group_payout, False
    gross, fee, net = _locked_payout_amounts(match)
    # Group-attributed hire: the post-fee base splits by the rate
    # the group admin set, locked on the need at posting
    # (locked_referrer_share_pct) — referrer's share / admin's
    # share / platform's 5% (0% for a founding referrer). The
    # referrer's share of the base is the locked rate; the
    # platform keeps the residual.
    group_admin = _resolve_group_admin(match)
    # A group-attributed hire ALWAYS splits the post-fee base
    # (split_group_hire_amounts), whether or not an admin payout row
    # is created: the referrer's share must not depend on who the
    # group admin is. When _resolve_group_admin returns None (no
    # admin, or the poster is the admin — paying the poster would be
    # a rebate, or a zero share), no admin row is created and the
    # platform keeps the residual, including the unassigned admin
    # share.
    # The admin row, when created, carries the plugged amount from
    # the helper — not _resolve_group_admin's raw figure — so the
    # three shares sum to the base exactly.
    if getattr(match.bounty, 'group_id', None):
        base = compute_split_base(gross)
        referrer_net, group_admin_amount, platform_share = \
            split_group_hire_amounts(
                gross, fee, locked_referrer_share_pct(match.bounty))
        if group_admin is not None:
            group_admin_id, _raw_admin_amount = group_admin
            group_payout = Payout(
                match_id=match.id,
                referrer_id=group_admin_id,
                bounty_id=match.bounty_id,
                kind='group_admin',
                gross_amount=group_admin_amount,
                platform_fee=Decimal('0'),
                amount=group_admin_amount,
                currency=CURRENCY,
                method='stripe',
                status='pending',
            )
            db.session.add(group_payout)
        else:
            # No admin row (no admin, the poster is the admin, or a
            # zero share): the unassigned admin share stays with the
            # platform instead of the admin.
            platform_share = base - referrer_net
    else:
        referrer_net = net
        platform_share = fee
    sharer_id = resolve_chain_sharer(match)
    if sharer_id:
        referrer_amount, sharer_amount = compute_chain_split(referrer_net)
        chain_payout = Payout(
            match_id=match.id,
            referrer_id=sharer_id,
            bounty_id=match.bounty_id,
            kind='chain_share',
            gross_amount=sharer_amount,
            platform_fee=Decimal('0'),
            amount=sharer_amount,
            currency=CURRENCY,
            method='stripe',
            status='pending',
        )
        db.session.add(chain_payout)
    else:
        referrer_amount = referrer_net
    referrer_payout = Payout(
        match_id=match.id,
        referrer_id=match.hunter_id,
        bounty_id=match.bounty_id,
        kind='referral',
        gross_amount=gross,
        platform_fee=platform_share,
        amount=referrer_amount,
        currency=CURRENCY,
        method='stripe',
        status='pending',
    )
    db.session.add(referrer_payout)
    match.platform_fee = fee
    match.payout_amount = gross
    try:
        # SAVEPOINT, not a bare flush: two simultaneous releases
        # race here, and the loser must fall back to the winner's
        # rows without rolling back the caller's other work (a
        # session rollback in retry_pending_payouts would discard
        # earlier releases in the same loop).
        with db.session.begin_nested():
            db.session.flush()
    except IntegrityError:
        # Lost the race — another process created the payouts
        # first (uq_payouts_match_kind). Expunge the failed rows
        # (they stay pending in the session after the savepoint
        # rolls back, and a later flush would re-raise) and use
        # the winner's rows.
        logger.info(
            'Payout creation raced for match %s — using existing rows',
            match.id,
        )
        db.session.expunge(referrer_payout)
        if chain_payout is not None:
            db.session.expunge(chain_payout)
        if group_payout is not None:
            db.session.expunge(group_payout)
        referrer_payout = Payout.query.filter_by(
            match_id=match.id, kind='referral'
        ).first()
        chain_payout = Payout.query.filter_by(
            match_id=match.id, kind='chain_share'
        ).first()
        group_payout = None
        if getattr(match.bounty, 'group_id', None):
            group_payout = Payout.query.filter_by(
                match_id=match.id, kind='group_admin'
            ).first()
        if referrer_payout is None:
            # The flush failed for some other reason than a race
            # (no winner exists) — hiding that would return
            # (None, None) and crash release_escrow, so re-raise.
            raise
        return referrer_payout, chain_payout, group_payout, False
    return referrer_payout, chain_payout, group_payout, True


def release_escrow(match):
    """Release escrow for a dual-confirmed match: capture the
    authorized PaymentIntent, then transfer each payout to its
    recipient's Connect account — the referrer's share, the
    sharer's cut when the referral came through a share (M4 chains),
    and the group admin's 15% when the hire's need is
    group-attributed (gap 2, of the post-fee remainder — see
    _find_or_create_payouts). Returns (ok, message). Idempotent — safe to call twice; a retry
    after a failed transfer never re-captures (``captured_at`` guards
    it) and never re-transfers a payout that already went out (each
    transfer carries an idempotency key derived from the payout id,
    so even a crash between the Stripe call and the DB commit cannot
    double-pay). A payout whose recipient has not finished Connect
    onboarding waits without blocking the other payouts. Does not
    commit."""
    if not (match.hunter_confirmed and match.employer_confirmed):
        return False, 'Match is not confirmed by both sides yet.'
    bounty = match.bounty
    reward = float(bounty.reward_amount or 0) if bounty else 0
    if reward <= 0:
        if match.payout_status != 'completed':
            match.set_payout_status('completed')
        return True, 'Free need — nothing to pay out.'

    # An open dispute freezes the money: releasing escrow while the
    # match is contested would defeat the dispute process (the
    # referrer would already have been paid before the admin
    # rules). The payout resumes once the dispute is resolved.
    open_dispute = Dispute.query.filter_by(
        match_id=match.id, status='open'
    ).first()
    if open_dispute is not None:
        return False, (
            'This match has an open dispute — the payout is on hold '
            'until the dispute is resolved.'
        )

    referrer_payout, chain_payout, group_payout, created = _find_or_create_payouts(match)
    payouts = [p for p in (referrer_payout, chain_payout, group_payout) if p is not None]
    to_transfer = [p for p in payouts if p.status in ('pending', 'failed')]
    if not to_transfer:
        if referrer_payout.status == 'completed':
            return True, 'Payout already completed.'
        return True, 'Payout already in progress.'

    # The referrer must have finished Stripe Connect onboarding
    # before their payout can move. (The sharer's onboarding is
    # checked separately below — it never blocks the referrer.)
    referrer_account = None
    if referrer_payout in to_transfer:
        referrer_account = ConnectAccount.query.filter_by(
            user_id=match.hunter_id
        ).first()
        if not referrer_account or not referrer_account.is_ready:
            referrer_payout.failure_reason = (
                'Awaiting referrer payout setup '
                '(Stripe Connect onboarding not complete).'
            )
            if created:
                notify(
                    match.hunter_id,
                    'payout_pending',
                    'Your payout is waiting on payout setup',
                    'Your referral was confirmed, but your payout is on hold '
                    'until you finish setting up Stripe payouts.',
                    link_url='/payments/connect',
                )
            return False, 'Referrer has not completed payout setup yet.'

    # The sharer's share waits on the sharer's own onboarding.
    sharer_waiting = False
    chain_account = None
    if chain_payout is not None and chain_payout in to_transfer:
        chain_account = ConnectAccount.query.filter_by(
            user_id=chain_payout.referrer_id
        ).first()
        if not chain_account or not chain_account.is_ready:
            chain_payout.failure_reason = (
                'Awaiting sharer payout setup '
                '(Stripe Connect onboarding not complete).'
            )
            if created:
                notify(
                    chain_payout.referrer_id,
                    'payout_pending',
                    'Your share payout is waiting on payout setup',
                    'A share of yours led to a paid hire, but your cut is '
                    'on hold until you finish setting up Stripe payouts.',
                    link_url='/payments/connect',
                )
            to_transfer.remove(chain_payout)
            sharer_waiting = True
            if not to_transfer:
                return False, 'Sharer has not completed payout setup yet.'

    # The group admin's share waits on the admin's own onboarding —
    # it never blocks the referrer (or the capture). The 15% is
    # recorded as a pending payout either way; it is never dropped,
    # never paid to the platform, never paid to the wrong person.
    admin_waiting = False
    group_account = None
    if group_payout is not None and group_payout in to_transfer:
        group_account = ConnectAccount.query.filter_by(
            user_id=group_payout.referrer_id
        ).first()
        if not group_account or not group_account.is_ready:
            group_payout.failure_reason = (
                'Awaiting group admin payout setup '
                '(Stripe Connect onboarding not complete).'
            )
            if created:
                notify(
                    group_payout.referrer_id,
                    'payout_pending',
                    'Your group admin share is waiting on payout setup',
                    'A hire from your Facebook group was confirmed, but '
                    'your group admin share is on hold until you finish setting '
                    'up Stripe payouts.',
                    link_url='/payments/connect',
                )
            to_transfer.remove(group_payout)
            admin_waiting = True
            if not to_transfer:
                return False, 'Group admin has not completed payout setup yet.'

    if not stripe_enabled():
        for payout in to_transfer:
            payout.failure_reason = 'Payments are currently disabled.'
        return False, 'Payments are currently disabled.'
    if not _set_api_key():
        for payout in to_transfer:
            payout.failure_reason = 'Stripe is not configured.'
        return False, 'Stripe is not configured.'
    if not bounty.stripe_payment_intent:
        for payout in to_transfer:
            payout.failure_reason = 'No payment was secured for this need.'
            payout.set_status('failed')
        if referrer_payout in to_transfer:
            match.set_payout_status('failed')
        return False, 'No payment was secured for this need.'

    # Capture the authorization (no-op if already captured).
    ok, error = ensure_captured(bounty.stripe_payment_intent)
    if not ok:
        for payout in to_transfer:
            payout.failure_reason = f'Payment capture failed: {error}'
            payout.set_status('failed')
        if referrer_payout in to_transfer:
            match.set_payout_status('failed')
        return False, f'Payment capture failed: {error}'
    if referrer_payout.captured_at is None:
        referrer_payout.captured_at = utc_now()

    # Transfer each payout to its recipient's Connect account. The
    # platform fee stays in the platform balance — it is the
    # difference between the captured amount and the transfers.
    accounts = {referrer_payout.id: referrer_account}
    if chain_payout is not None:
        accounts[chain_payout.id] = chain_account
    if group_payout is not None:
        accounts[group_payout.id] = group_account
    succeeded = []
    first_error = None
    for payout in to_transfer:
        account = accounts.get(payout.id)
        if account is None:
            # Defensive: both accounts were fetched above for every
            # payout in to_transfer. This cannot happen.
            continue
        try:
            # Idempotency key: one payout row can only ever create
            # one transfer — with one exception (see below). Without
            # it, a crash between the Stripe call and the DB commit
            # would make the retry transfer the same payout a second
            # time (the row still says 'pending' — the transfer id
            # was never persisted).
            #
            # The exception: a payout whose recorded transfer
            # FAILED or was REVERSED (stripe_transfer_id is set and
            # the status is 'failed'). Retrying that payout under
            # the same key returns Stripe's cached response for the
            # dead transfer inside its 24h idempotency window — the
            # code would record the old transfer id again and mark
            # the payout 'processing' while no money moves. A new
            # attempt needs a fresh key, scoped to the dead transfer
            # id so each failed attempt gets exactly one new key.
            # (A Transfer.create that raised before creating anything
            # records no transfer id, so its retry correctly reuses
            # the base key — see the mirror case above.)
            transfer_key = f'payout-{payout.id}'
            if payout.stripe_transfer_id:
                transfer_key = (
                    f'payout-{payout.id}-{payout.stripe_transfer_id}'
                )
            transfer = stripe.Transfer.create(
                amount=to_cents(payout.amount),
                currency=CURRENCY,
                destination=account.stripe_account_id,
                source_transaction=bounty.stripe_payment_intent,
                metadata={'match_id': match.id, 'payout_id': payout.id},
                idempotency_key=transfer_key,
            )
        except stripe.error.StripeError as exc:
            # The money was captured but the transfer failed — the
            # platform holds the funds. Fail loudly so an admin
            # resolves it; a retry skips the capture thanks to
            # captured_at. The other payout still gets its chance.
            payout.failure_reason = f'Transfer failed after capture: {exc}'
            payout.set_status('failed')
            if payout is referrer_payout:
                match.set_payout_status('failed')
            if first_error is None:
                first_error = exc
            continue
        payout.stripe_transfer_id = _stripe_get(transfer, 'id')
        payout.failure_reason = None
        payout.set_status('processing')
        succeeded.append(payout)

    if not succeeded:
        return False, f'Transfer failed: {first_error}'
    if referrer_payout in succeeded:
        match.set_payout_status('processing')
    if sharer_waiting and admin_waiting:
        return True, (
            'Payout in progress. The sharer share and the group admin '
            'share are waiting on their payout setup.'
        )
    if sharer_waiting:
        return True, (
            'Payout in progress. The sharer share is waiting on '
            'their payout setup.'
        )
    if admin_waiting:
        return True, (
            'Payout in progress. The group admin share is waiting on '
            'their payout setup.'
        )
    return True, 'Payout in progress.'


def retry_pending_payouts(user_id):
    """Re-attempt release for all pending/failed Stripe payouts of one
    referrer (called when their Connect onboarding completes).
    Returns a list of (payout_id, ok, message). Does not commit."""
    account = ConnectAccount.query.filter_by(user_id=user_id).first()
    if not account or not account.is_ready:
        return []
    payouts = (
        Payout.query
        .filter_by(referrer_id=user_id, method='stripe')
        .filter(Payout.status.in_(['pending', 'failed']))
        .all()
    )
    results = []
    for payout in payouts:
        match = db.session.get(Match, payout.match_id)
        if not match or not (match.hunter_confirmed and match.employer_confirmed):
            continue
        ok, msg = release_escrow(match)
        results.append((payout.id, ok, msg))
    return results


# ---------------------------------------------------------------------------
# Manual (Interac) payouts — interim path before Connect is approved
# ---------------------------------------------------------------------------

def record_manual_payout(match, amount, reference, admin_user,
                         payout_kind='referral'):
    """Record an Interac payout the admin already made to the referrer
    (``payout_kind='referral'``), to the sharer's cut of a
    two-level chain (``payout_kind='chain_share'`` — requires a chain
    sharer, else ValueError), or to the Facebook-group admin's 15%
    share (``payout_kind='group_admin'`` — requires a group-attributed
    need with an admin who is not the poster, else ValueError).
    Marks the payout completed and notifies the recipient. Also captures the escrow PaymentIntent when
    possible (so the platform receives the poster's money) — but a
    capture failure never blocks the record: the recipient was paid,
    and the capture can be retried separately. The match status
    mirrors the referrer payout — a chain or group payout never completes the
    match on its own. Returns (payout, capture_note). Does not
    commit."""
    if payout_kind not in ('referral', 'chain_share', 'group_admin'):
        raise ValueError(f'unknown payout kind {payout_kind!r}')
    # An open dispute freezes the money (see release_escrow) — an
    # admin records a manual payout only once it is resolved.
    open_dispute = Dispute.query.filter_by(
        match_id=match.id, status='open'
    ).first()
    if open_dispute is not None:
        raise ValueError(
            'This match has an open dispute — resolve it before '
            'recording a payout.'
        )
    payout = Payout.query.filter_by(
        match_id=match.id, kind=payout_kind
    ).first()
    amount = Decimal(str(amount))
    if payout is None:
        if payout_kind == 'chain_share':
            sharer_id = resolve_chain_sharer(match)
            if sharer_id is None:
                raise ValueError('This match has no chain sharer to pay.')
            payout = Payout(
                match_id=match.id,
                referrer_id=sharer_id,
                bounty_id=match.bounty_id,
                kind='chain_share',
                gross_amount=amount,
                platform_fee=Decimal('0'),
                amount=amount,
                currency=CURRENCY,
                method='manual',
                status='pending',
            )
        elif payout_kind == 'group_admin':
            group_admin = _resolve_group_admin(match)
            if group_admin is None:
                raise ValueError('This match has no group admin to pay.')
            payout = Payout(
                match_id=match.id,
                referrer_id=group_admin[0],
                bounty_id=match.bounty_id,
                kind='group_admin',
                gross_amount=amount,
                platform_fee=Decimal('0'),
                amount=amount,
                currency=CURRENCY,
                method='manual',
                status='pending',
            )
        else:
            gross, fee, _net = _locked_payout_amounts(match)
            payout = Payout(
                match_id=match.id,
                referrer_id=match.hunter_id,
                bounty_id=match.bounty_id,
                kind='referral',
                gross_amount=gross,
                platform_fee=fee,
                amount=amount,
                currency=CURRENCY,
                method='manual',
                status='pending',
            )
            match.platform_fee = fee
            match.payout_amount = gross
        db.session.add(payout)
        try:
            # SAVEPOINT: two admins recording the same payout at
            # once race here — the loser falls back to the
            # winner's row (uq_payouts_match_kind) instead of
            # 500ing.
            with db.session.begin_nested():
                db.session.flush()
        except IntegrityError:
            db.session.expunge(payout)
            payout = Payout.query.filter_by(
                match_id=match.id, kind=payout_kind
            ).first()
            if payout is None:
                raise
    # Defense in depth (the admin route checks this too): recording
    # a manual payout over a completed or in-flight Stripe payout
    # would pay the referrer twice and corrupt the ledger.
    if payout.status in ('completed', 'processing'):
        raise ValueError('This payout is already completed or in progress.')
    payout.method = 'manual'
    payout.amount = amount
    payout.manual_reference = reference or None
    payout.manual_paid_at = utc_now()
    payout.recorded_by_id = admin_user.id
    payout.failure_reason = None
    payout.set_status('completed')
    if payout_kind == 'referral':
        match.set_payout_status('completed')

    # Best-effort escrow capture (skipped when payments are disabled —
    # that is the point of the interim path). The capture happens once
    # per match, whichever payout records it first.
    capture_note = None
    bounty = match.bounty
    already_captured = (
        Payout.query.filter_by(match_id=match.id)
        .filter(Payout.captured_at.isnot(None))
        .first()
        is not None
    )
    if (bounty and bounty.stripe_payment_intent and stripe_enabled()
            and _set_api_key() and not already_captured):
        ok, error = ensure_captured(bounty.stripe_payment_intent)
        if ok:
            payout.captured_at = utc_now()
        else:
            capture_note = (
                f'Note: escrow capture failed ({error}) — the recipient '
                'is paid, but the platform has not received the '
                'poster\u2019s money yet.'
            )

    if payout_kind == 'chain_share':
        notify(
            payout.referrer_id,
            'payment_released',
            'Your share payout was sent',
            f'Your cut of ${amount:,.2f} CAD for a share that led to a '
            'hire was sent by Interac.',
            link_url='/payments/payouts',
        )
    elif payout_kind == 'group_admin':
        # The notification states the ACTUAL share for this hire
        # (95 minus the referrer's share locked on the need), not a
        # fixed 15% — the admin sets the split for their group.
        admin_pct = 95 - locked_referrer_share_pct(match.bounty)
        notify(
            payout.referrer_id,
            'payment_released',
            'Your group admin share was sent',
            f'Your group admin share of ${amount:,.2f} CAD '
            f'({admin_pct}% of what was left after payment fees) '
            'for a hire from your Facebook group was sent by Interac.',
            link_url='/payments/payouts',
        )
    else:
        notify(
            match.hunter_id,
            'payment_released',
            'Your payout was sent',
            f'Your payout of ${amount:,.2f} CAD was sent by Interac.',
            link_url='/payments/payouts',
        )
    return payout, capture_note


# ---------------------------------------------------------------------------
# Connect webhook handlers
# ---------------------------------------------------------------------------

def on_connect_ready(connect):
    """Side effects when a referrer's Connect account becomes ready:
    notify them and retry their pending payouts. Does not commit."""
    notify(
        connect.user_id,
        'connect_ready',
        'Payout setup complete!',
        'Your Stripe payout account is ready — payouts can now be '
        'sent to you.',
        link_url='/payments/payouts',
    )
    retry_pending_payouts(connect.user_id)
    # Tips: a tip paid while this user had no Connect account waits
    # as a pending tip — pay it out now that onboarding is complete
    # (same hook as the payout retry above; lazy import — utils.tips
    # imports utils.payments, so a top-level import would be circular).
    from utils.tips import retry_pending_tips
    retry_pending_tips(connect.user_id)
    # Paid spaces: same — a space-owner share that waited as
    # 'pending_stripe' while the owner had no Connect account is
    # transferred now that onboarding is complete (same hook as the
    # retries above; lazy import — utils.paid_spaces imports
    # utils.payments, so a top-level import would be circular).
    from utils.paid_spaces import retry_pending_space_payouts
    retry_pending_space_payouts(connect.user_id)
    # Protected Deals: a deal payout that waited as 'pending' while
    # this user had no Connect account is released now that
    # onboarding is complete (same hook as the retries above; lazy
    # import — utils.deals imports utils.payments, so a top-level
    # import would be circular).
    from utils.deals import retry_deal_payouts
    retry_deal_payouts(connect.user_id)


def handle_account_updated(account_obj):
    """Sync a ConnectAccount from an ``account.updated`` event. Retries
    pending payouts when payouts become enabled. Returns the account,
    or None when it is not one of ours. Does not commit."""
    account_id = _stripe_get(account_obj, 'id')
    connect = ConnectAccount.query.filter_by(stripe_account_id=account_id).first()
    if connect is None:
        logger.info('account.updated for unknown Stripe account %s', account_id)
        return None
    newly_ready = _sync_connect_account(connect, account_obj)
    if newly_ready:
        on_connect_ready(connect)
    return connect


def _handle_deal_transfer_event(event_type, payout):
    """``transfer.paid`` / ``transfer.failed`` / ``transfer.reversed``
    for a DealPayout — the same transitions as for a match Payout.
    Completing the last outstanding payout of a deal completes the
    deal (see utils.deals._maybe_complete_deal); a FAILED payout
    does not — the deal stays in awaiting_confirmation so the
    sweep or a manual retry from the payouts page can pay it out.
    A failure that lands AFTER the deal already completed (a
    transfer reported paid, then failed/reversed — the money never
    arrived) REOPENS the deal to awaiting_confirmation and returns
    the group-buy share to held, so the sweep/retry can actually
    re-release it; otherwise the failed payout would be stranded
    on a terminal deal no retry path touches. The failure
    notification tells the recipient to retry it from their payouts
    page, which lists DealPayouts and retries them
    (see payments.retry_payout). Idempotent: a duplicate event is
    a no-op because the status is already there. Does not commit."""
    from flask_babel import gettext as _
    from utils.deals import _maybe_complete_deal
    if event_type == 'transfer.paid':
        if payout.status != 'completed':
            payout.set_status('completed')
            payout.failure_reason = None
            notify(
                payout.recipient_id,
                'payment_released',
                _('Your payout was sent'),
                _('Your payout of $%(amount)s CAD is on its way to your '
                  'Stripe account.', amount=f'{payout.amount:,.2f}'),
                link_url='/payments/payouts',
            )
            deal = payout.deal
            if deal is not None:
                _maybe_complete_deal(deal)
    elif event_type in ('transfer.failed', 'transfer.reversed'):
        if payout.status != 'failed':
            payout.set_status('failed')
            payout.failure_reason = (
                f'Stripe transfer {event_type.split(".")[1]}.'
            )
            notify(
                payout.recipient_id,
                'payout_failed',
                _('Your payout failed'),
                _('Stripe could not send your payout. Please check your '
                  'payout details, then retry it from your payouts page.'),
                link_url='/payments/payouts',
            )
            deal = payout.deal
            if deal is not None:
                # A group-buy share whose transfer failed goes back
                # to held: the money was captured but never left,
                # so the retry must be able to release it again —
                # otherwise the share would sit 'released' with a
                # failed payout forever.
                if payout.contribution_id:
                    contribution = db.session.get(
                        DealContribution, payout.contribution_id)
                    if (contribution is not None
                            and contribution.status == 'released'):
                        contribution.status = 'held'
                # A milestone step whose transfer failed goes back
                # to awaiting confirmation: the step's share was
                # captured but never arrived, so the sweep/retry
                # must be able to release it again — otherwise
                # the step would sit 'released' with a failed
                # payout forever.
                if payout.milestone_id:
                    from models.deal_milestone import DealMilestone
                    milestone = db.session.get(
                        DealMilestone, payout.milestone_id)
                    if (milestone is not None
                            and milestone.status == 'released'):
                        milestone.status = 'awaiting_confirmation'
                if deal.status == 'completed':
                    # The transfer was reported paid, the deal
                    # completed — and now Stripe says the money
                    # never arrived. Reopen the deal so the
                    # payout is retryable (the sweep and
                    # retry_deal_payouts both skip completed
                    # deals); the money is still captured, so the
                    # payment goes back to 'secured'. The
                    # auto-release deadline already passed, so
                    # the sweep retries on its next run. A
                    # milestone deal reopens to 'active', not
                    # awaiting_confirmation — milestone deals never
                    # enter that status (the steps carry their own
                    # clocks).
                    if deal.kind == 'milestone':
                        deal.set_status('active')
                    else:
                        deal.set_status('awaiting_confirmation')
                    # A milestone deal never carries a deal-level
                    # hold (one hold per step), so its
                    # payment_status stays 'unsecured' — marking
                    # it 'secured' here would claim money held
                    # that does not exist at the deal level.
                    if deal.kind != 'milestone':
                        deal.payment_status = 'secured'
                _maybe_complete_deal(deal)
    # transfer.created: the payout is already 'processing' — nothing to do.
    return payout


def _mark_orphan_payout_paid(payout, transfer_id):
    """Complete a payout whose transfer landed at Stripe but was
    never recorded (see _reconcile_orphan_transfer): the transfer
    proves the capture landed too, so captured_at is set when it
    is missing, and the recipient hears the same 'payout sent'
    notice as a normally-delivered transfer.paid. Returns False
    when the payout is already completed under a DIFFERENT
    transfer id — a second transfer for an already-paid payout
    is anomalous and is left alone for an admin to look at. The
    same refusal applies to a payout that already carries ANY
    transfer id: a spurious second transfer carrying copied
    metadata must never overwrite a processing payout's
    stripe_transfer_id (its own transfer.paid will complete it
    through the fast path)."""
    if payout.status == 'completed':
        if payout.stripe_transfer_id == transfer_id:
            return True
        logger.warning(
            'Orphan transfer %s matches payout %s, which already '
            'completed under transfer %s — leaving it alone',
            transfer_id, payout.id, payout.stripe_transfer_id)
        return False
    if (payout.stripe_transfer_id
            and payout.stripe_transfer_id != transfer_id):
        logger.warning(
            'Orphan transfer %s matches payout %s, which already '
            'carries transfer %s — leaving it alone',
            transfer_id, payout.id, payout.stripe_transfer_id)
        return False
    from flask_babel import gettext as _
    payout.stripe_transfer_id = transfer_id
    if payout.captured_at is None:
        payout.captured_at = utc_now()
    payout.failure_reason = None
    payout.set_status('completed')
    notify(
        payout.recipient_id,
        'payment_released',
        _('Your payout was sent'),
        _('Your payout of $%(amount)s CAD is on its way to your '
          'Stripe account.', amount=f'{payout.amount:,.2f}'),
        link_url='/payments/payouts',
    )
    return True


def _reconcile_orphan_transfer(transfer_id, transfer_obj):
    """Match a transfer.paid event for an unknown transfer id to
    the payout it paid, by the transfer's metadata — every
    Transfer.create in this codebase stamps the ids that identify
    the payout: milestone transfers carry deal_id + milestone_id,
    pooled (group buy / event / collection) transfers carry
    deal_id + contribution_id, deal-level (gig / sale / deposit)
    transfers carry deal_id + payout_id (the payout_id is the
    rolled-back row's id, so the deal-level match falls back to
    the transfer amount, which must match exactly one payout of
    the deal). The payout row is created when it is missing (the
    crash rolled it back) and marked paid; the step/share is
    marked released and the next milestone step advances, so a
    later release retry sees 'already completed' instead of
    creating a second transfer, and a later cancel cannot refund
    money the provider already kept. Returns the reconciled
    DealPayout, or None when nothing matches. Does not commit."""
    from models.deal import Deal
    from models.deal_milestone import DealMilestone
    from utils.deals import (
        _advance_milestone_step,
        _find_or_create_deal_payouts,
        _find_or_create_group_buy_payout,
        _find_or_create_milestone_payout,
        _maybe_complete_deal,
    )

    metadata = _stripe_get(transfer_obj, 'metadata') or {}
    amount_cents = _stripe_get(transfer_obj, 'amount')
    if not metadata:
        # The event object carries no metadata (a test double, or
        # an older event shape) — retrieve the transfer itself.
        if not _set_api_key():
            logger.warning(
                'Orphan transfer %s: Stripe unreachable, cannot '
                'retrieve it for reconciliation', transfer_id)
            return None
        try:
            transfer = stripe.Transfer.retrieve(transfer_id)
        except stripe.error.StripeError as exc:
            logger.warning(
                'Orphan transfer %s: retrieve failed (%s), cannot '
                'reconcile it', transfer_id, exc)
            return None
        metadata = _stripe_get(transfer, 'metadata') or {}
        if amount_cents is None:
            amount_cents = _stripe_get(transfer, 'amount')
    deal_id = metadata.get('deal_id')
    milestone_id = metadata.get('milestone_id')
    contribution_id = metadata.get('contribution_id')
    if not deal_id:
        logger.warning(
            'Orphan transfer %s: metadata names no deal (%s)',
            transfer_id, metadata)
        return None
    deal = db.session.get(Deal, deal_id)
    if deal is None:
        logger.warning(
            'Orphan transfer %s: metadata names unknown deal %s',
            transfer_id, deal_id)
        return None

    def _amount_matches(payout):
        # No amount on the transfer means there is nothing to
        # match against — an amount-less transfer NEVER matches
        # (the old code read None as "matches anything", so a
        # transfer carrying only copied metadata could claim a
        # payout it never paid).
        if amount_cents is None:
            return False
        return int(amount_cents) == to_cents(payout.amount)

    payout = None
    if milestone_id:
        milestone = db.session.get(DealMilestone, milestone_id)
        if milestone is None or milestone.deal_id != deal.id:
            logger.warning(
                'Orphan transfer %s: metadata names unknown '
                'milestone %s for deal %s',
                transfer_id, milestone_id, deal.id)
            return None
        if milestone.status not in (
                'awaiting_confirmation', 'released'):
            logger.warning(
                'Orphan transfer %s: milestone %s is %s, not '
                'awaiting payment — leaving it alone',
                transfer_id, milestone.id, milestone.status)
            return None
        payout = _find_or_create_milestone_payout(deal, milestone)
        if payout is None:
            return None
        if payout.stripe_transfer_id:
            # The payout already carries a transfer — a second
            # transfer naming the same step must not overwrite
            # it (its own transfer.paid completes it through the
            # fast path). A payout whose transfer failed keeps
            # its id too; the retry re-records its own transfer,
            # it is not reconciled here.
            logger.warning(
                'Orphan transfer %s: milestone payout %s already '
                'carries transfer %s — leaving it alone',
                transfer_id, payout.id, payout.stripe_transfer_id)
            return None
        if not _amount_matches(payout):
            logger.warning(
                'Orphan transfer %s: amount %s does not match '
                'milestone payout %s (%s) — leaving it alone',
                transfer_id, amount_cents, payout.id,
                to_cents(payout.amount))
            return None
        if not _mark_orphan_payout_paid(payout, transfer_id):
            return None
        if milestone.status == 'awaiting_confirmation':
            milestone.status = 'released'
            _advance_milestone_step(deal)
        _maybe_complete_deal(deal)
        logger.info(
            'Orphan transfer %s reconciled to milestone payout %s '
            '(deal %s, milestone %s)',
            transfer_id, payout.id, deal.id, milestone.id)
        return payout
    if contribution_id:
        contribution = db.session.get(
            DealContribution, contribution_id)
        if contribution is None or contribution.deal_id != deal.id:
            logger.warning(
                'Orphan transfer %s: metadata names unknown '
                'contribution %s for deal %s',
                transfer_id, contribution_id, deal.id)
            return None
        if contribution.status not in ('held', 'released'):
            logger.warning(
                'Orphan transfer %s: contribution %s is %s, not '
                'held — leaving it alone',
                transfer_id, contribution.id, contribution.status)
            return None
        payout = _find_or_create_group_buy_payout(deal, contribution)
        if payout is None:
            return None
        if payout.stripe_transfer_id:
            # Same exclusion as the milestone branch: a payout
            # that already carries a transfer is never
            # re-matched by an orphan.
            logger.warning(
                'Orphan transfer %s: contribution payout %s already '
                'carries transfer %s — leaving it alone',
                transfer_id, payout.id, payout.stripe_transfer_id)
            return None
        if not _amount_matches(payout):
            logger.warning(
                'Orphan transfer %s: amount %s does not match '
                'contribution payout %s (%s) — leaving it alone',
                transfer_id, amount_cents, payout.id,
                to_cents(payout.amount))
            return None
        if not _mark_orphan_payout_paid(payout, transfer_id):
            return None
        contribution.status = 'released'
        _maybe_complete_deal(deal)
        logger.info(
            'Orphan transfer %s reconciled to contribution payout '
            '%s (deal %s, contribution %s)',
            transfer_id, payout.id, deal.id, contribution.id)
        return payout
    # Deal-level (gig / sale / deposit): the metadata carries no
    # step or share id — only the deal and the rolled-back payout
    # id. Match by the transfer amount, which must pick out
    # exactly one payout of the deal; anything else is ambiguous
    # and is left alone for an admin.
    if amount_cents is None:
        logger.warning(
            'Orphan transfer %s: deal-level transfer with no '
            'amount to match against deal %s payouts',
            transfer_id, deal.id)
        return None
    _seller, _referral, _admin, _created = (
        _find_or_create_deal_payouts(deal))
    candidates = [
        p for p in DealPayout.query.filter_by(
            deal_id=deal.id).all()
        if p.status in ('pending', 'failed', 'processing')
        and not p.stripe_transfer_id
        and to_cents(p.amount) == int(amount_cents)
    ]
    if len(candidates) != 1:
        logger.warning(
            'Orphan transfer %s: %d payouts of deal %s match '
            'amount %s — leaving it alone',
            transfer_id, len(candidates), deal.id, amount_cents)
        return None
    payout = candidates[0]
    if not _mark_orphan_payout_paid(payout, transfer_id):
        return None
    _maybe_complete_deal(deal)
    logger.info(
        'Orphan transfer %s reconciled to deal payout %s '
        '(deal %s, kind %s)',
        transfer_id, payout.id, deal.id, payout.kind)
    return payout


def handle_transfer_event(event_type, transfer_obj):
    """``transfer.created`` / ``transfer.paid`` / ``transfer.failed`` /
    ``transfer.reversed``. Marks the payout (and its match) completed
    or failed and notifies the referrer. Idempotent: a duplicate event
    is a no-op because the status is already there. Does not commit."""
    transfer_id = _stripe_get(transfer_obj, 'id')
    payout = Payout.query.filter_by(stripe_transfer_id=transfer_id).first()
    if payout is None:
        # Protected Deals: the transfer may be a DealPayout, not a
        # match Payout — same paid → completed / failed|reversed →
        # failed transitions, and completing the last outstanding
        # payout of a deal completes the deal.
        deal_payout = DealPayout.query.filter_by(
            stripe_transfer_id=transfer_id).first()
        if deal_payout is None:
            if event_type == 'transfer.paid':
                # A transfer.paid for a transfer id the app never
                # recorded: the release crashed between
                # Transfer.create and the commit that records the
                # payout row, so the payout is missing, not
                # unpaid. Reconcile it from the transfer's
                # metadata instead of dropping the event — dropping
                # it leaves the provider paid at Stripe with the
                # step still awaiting, and a later cancel refunds
                # the poster for money the provider already kept
                # (double pay). transfer.failed/reversed orphans
                # need no reconciliation: the money never left, so
                # the release retry (which re-checks the capture)
                # recovers on its own.
                reconciled = _reconcile_orphan_transfer(
                    transfer_id, transfer_obj)
                if reconciled is not None:
                    return reconciled
                logger.warning(
                    'transfer.paid for unknown transfer %s — '
                    'no payout matched its metadata, event dropped',
                    transfer_id)
            else:
                logger.info(
                    'transfer event %s for unknown transfer %s',
                    event_type, transfer_id)
            return None
        return _handle_deal_transfer_event(event_type, deal_payout)
    if event_type == 'transfer.paid':
        if payout.status != 'completed':
            payout.set_status('completed')
            payout.failure_reason = None
            match = payout.match
            # The match status mirrors the referrer payout — a chain
            # payout completing never completes the match on its own.
            if (match is not None and payout.kind == 'referral'
                    and match.payout_status != 'completed'):
                match.set_payout_status('completed')
            if payout.kind == 'chain_share':
                notify(
                    payout.referrer_id,
                    'payment_released',
                    'Your share earned you money',
                    f'Your cut of ${payout.amount:,.2f} CAD for a share '
                    'that led to a hire is on its way to your Stripe '
                    'account.',
                    link_url='/payments/payouts',
                )
            else:
                notify(
                    payout.referrer_id,
                    'payment_released',
                    'Your payout was sent',
                    f'Your payout of ${payout.amount:,.2f} CAD is on its way '
                    'to your Stripe account.',
                    link_url='/payments/payouts',
                )
    elif event_type in ('transfer.failed', 'transfer.reversed'):
        if payout.status != 'failed':
            payout.set_status('failed')
            payout.failure_reason = (
                f'Stripe transfer {event_type.split(".")[1]}.'
            )
            match = payout.match
            if (match is not None and payout.kind == 'referral'
                    and match.payout_status != 'failed'):
                match.set_payout_status('failed')
            notify(
                payout.referrer_id,
                'payout_failed',
                'Your payout failed',
                'Stripe could not send your payout. Please check your '
                'payout details, then retry it from your payouts page.',
                link_url='/payments/payouts',
            )
    # transfer.created: the payout is already 'processing' — nothing to do.
    return payout


def handle_payout_event(event_type, payout_obj, connected_account_id=None):
    """``payout.paid`` / ``payout.failed`` — Stripe paying the
    referrer's bank from their Connect balance. Informational for us
    (the money was already released at ``transfer.paid``): record the
    last bank payout, and warn the referrer if their bank payout
    failed. Does not commit."""
    if not connected_account_id:
        return None
    connect = ConnectAccount.query.filter_by(
        stripe_account_id=connected_account_id
    ).first()
    if connect is None:
        return None
    if event_type == 'payout.paid':
        amount = _stripe_get(payout_obj, 'amount')
        if amount is not None:
            connect.last_payout_amount = Decimal(amount) / 100
        arrival = _stripe_get(payout_obj, 'arrival_date')
        if arrival:
            connect.last_payout_at = datetime.fromtimestamp(
                arrival, tz=timezone.utc
            ).replace(tzinfo=None)
        else:
            connect.last_payout_at = utc_now()
    elif event_type == 'payout.failed':
        failure_code = _stripe_get(payout_obj, 'failure_code') or 'unknown'
        notify(
            connect.user_id,
            'payout_failed',
            'Your bank payout failed',
            f'Stripe could not pay out to your bank account '
            f'({failure_code}). Please check your payout details in '
            'Stripe.',
            link_url='/payments/connect',
        )
    return connect
