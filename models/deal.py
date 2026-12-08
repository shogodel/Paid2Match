"""Deal model (Phase 0: Protected Deals).

A Deal is a protected transaction between two sides, with the money
held in Stripe escrow (manual capture) until both sides confirm —
the same escrow shape as the referral (Bounty/Match) flow, but a
separate system: deals never touch Match, Payout, Dispute or Review.

Kinds: referral (a paid referral for something that is not a hire),
gig (a paid service job), sale (a good changing hands), deposit (a
booking deposit), group_buy (a pooled purchase), milestone (a job
paid in stages — see DealMilestone), event (a ticketed / pooled
event), collection (a pooled collection / fundraiser-style pot).

payer_is_poster: True when the poster pays (gig, deposit, milestone,
referral — the poster buys a service / offers a reward); False when
the poster is the payee (sale, group_buy, event, collection — the
poster sells / collects, the other side pays). The default is derived
from the kind when the row is built without an explicit value.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from flask_babel import lazy_gettext as _l
from sqlalchemy import event, select
from sqlalchemy.orm import validates

from extensions import db
from models import generate_uuid, utc_now
from models.bounty import MIN_PAID_BOUNTY_CAD
from utils.currency import DEFAULT_CURRENCY, validate_currency
from utils.slugs import slugify, unique_shortcode

# A paid gig must state at least $20 — below that the Stripe fee
# eats the job. Free ($0 / None) deals stay allowed, like free needs.
MIN_GIG_PRICE_CAD = 20
# A booking deposit must state at least $20, same as a gig — below
# that the Stripe fee eats the deposit. Free ($0 / None) deposits
# stay allowed, like free gigs (a booking with no money held).
MIN_DEPOSIT_PRICE_CAD = 20
# Referral-kind deals reuse the paid-need floor ($50).
MIN_REFERRAL_DEAL_CAD = MIN_PAID_BOUNTY_CAD
# A paid sale must state at least $5 — below that the Stripe fee
# ($0.30 + 2.9%) eats the item. A sale may NOT be free (None or 0)
# at the model level either: a $0 sale row is a bricked listing —
# the post form requires a price of at least $5, the fund route
# refuses free deals, and take_deal refuses all sales, so a free
# sale could never be bought.
MIN_SALE_PRICE_CAD = 5
# A group buy's per-person share must state at least $5 — the
# same floor as a sale, for the same reason (the Stripe fee eats
# anything smaller). A group buy may NOT be free either: a $0
# share is meaningless (nothing to hold, nothing to split), so
# None and 0 are rejected at the model level like a sale.
MIN_GROUP_BUY_PRICE_CAD = 5
# A milestone job's TOTAL price must state at least $20 (gig
# parity — below that the Stripe fee eats the job), and it may
# NOT be free: the milestones split the total, each at least $5,
# so a $0 total could never split. Each milestone step is at
# least $5 (the sale floor — a smaller step is all Stripe fee).
MIN_MILESTONE_PRICE_CAD = 20
MIN_MILESTONE_AMOUNT_CAD = 5
# A milestone job carries 2–5 steps: one step is a gig (post it
# as one), more than five is a project plan, not a deal.
MIN_MILESTONE_COUNT = 2
MAX_MILESTONE_COUNT = 5
# An event's ticket/entry price must state at least $5 (sale
# parity — below that the Stripe fee eats the ticket), and an
# event may NOT be free: a $0 ticket holds nothing and releases
# nothing. A collection's TARGET amount must state at least $20,
# and it may NOT be free either: a $0 target is not a
# collection. Each contribution to a collection is at least $5
# (the sale floor — a smaller contribution is all Stripe fee).
MIN_EVENT_PRICE_CAD = 5
MIN_COLLECTION_TARGET_CAD = 20
MIN_CONTRIBUTION_CAD = 5

# Platform fee on deals: 5% of the post-Stripe-fee base (Remus,
# 2026-12-05 — the only thing imposed is the platform's 5%).
DEAL_PLATFORM_SHARE_PERCENT = 5


class Deal(db.Model):
    """One protected deal."""
    __tablename__ = 'deals'

    VALID_KINDS = [
        'referral', 'gig', 'sale', 'deposit', 'group_buy',
        'milestone', 'event', 'collection',
    ]
    KIND_LABELS = {
        'referral': _l('Referral'),
        'gig': _l('Gig'),
        'sale': _l('Sale'),
        'deposit': _l('Deposit'),
        'group_buy': _l('Group buy'),
        'milestone': _l('Milestone job'),
        'event': _l('Event'),
        'collection': _l('Collection'),
    }
    # Kinds the Phase 0 post flow offers. The model already accepts
    # all eight; the other kinds unlock in their own phases.
    # Phase 2 unlocks sale (pickup only — no shipping).
    # Phase 3 unlocks deposit (booking deposit, gig-shaped flow).
    # Phase 4 unlocks group_buy (pooled purchase, pickup only).
    # Phase 5 unlocks milestone (a job paid in steps) — posting
    # was DISABLED by default until the money-movement redesign
    # (one hold per step) was built, audited and re-audited green;
    # the flag is ON now (see
    # utils.deals.MILESTONE_POSTING_ENABLED).
    # Phase 6 unlocks event (a ticketed event) and collection
    # (a pooled collection / fundraiser-style pot).
    POSTABLE_KINDS = ['referral', 'gig', 'sale', 'deposit', 'group_buy',
                      'milestone', 'event', 'collection']

    VALID_STATUSES = [
        'draft', 'held', 'active', 'awaiting_confirmation',
        'completed', 'disputed', 'refunded', 'cancelled',
    ]
    VALID_PAYMENT_STATUSES = ['unsecured', 'secured', 'released', 'refunded']

    # Legal status transitions (like Payout.TRANSITIONS). A disputed
    # deal returns to the status it had when the dispute was opened
    # (awaiting_confirmation, or active when the buyer disputed
    # pre-handoff) when the dispute is dismissed, or completes /
    # refunds when it is resolved the other way. A deal whose
    # PaymentIntent can no longer be captured is cancelled out of
    # awaiting_confirmation instead of being retried forever.
    # Completed / refunded / cancelled are terminal.
    TRANSITIONS = {
        'draft': {'held', 'cancelled'},
        'held': {'active', 'cancelled', 'refunded'},
        # 'active' -> 'completed' is milestone-only: a milestone
        # job stays 'active' while its steps pay out (the steps
        # carry their own clocks) and completes straight from
        # 'active' once every step is released and paid (see
        # utils.deals._maybe_complete_deal). Every other kind
        # completes from awaiting_confirmation.
        'active': {'awaiting_confirmation', 'disputed', 'cancelled', 'refunded', 'completed'},
        'awaiting_confirmation': {'completed', 'disputed', 'refunded', 'cancelled'},
        # A completed deal reopens to awaiting_confirmation ONLY
        # when a payout Stripe already reported paid is later
        # reported failed/reversed — the money never arrived, so
        # the payout must become retryable instead of stranded
        # on a terminal deal (see
        # utils.payments._handle_deal_transfer_event). A milestone
        # deal reopens to 'active' instead: milestone deals never
        # enter awaiting_confirmation (the steps carry their own
        # clocks), so reopening one there would strand it in a
        # status its own release path refuses. Nothing else moves
        # a completed deal.
        'completed': {'awaiting_confirmation', 'active'},
        'disputed': {'awaiting_confirmation', 'active', 'completed', 'refunded', 'cancelled'},
        'refunded': set(),
        'cancelled': set(),
    }

    # Categories per kind (launch-tight). The post form validates
    # the category against the chosen kind; the model does not know
    # the kind's set at validation time.
    CATEGORIES = {
        'gig': {
            'home_services': _l('Home services'),
            'trades': _l('Trades'),
            'auto': _l('Auto'),
            'moving': _l('Moving'),
            'cleaning': _l('Cleaning'),
            'tutoring': _l('Tutoring'),
            'creative': _l('Creative'),
            'professional': _l('Professional services'),
            'other': _l('Other'),
        },
        'sale': {
            'electronics': _l('Electronics'),
            'home_garden': _l('Home & garden'),
            'vehicles': _l('Vehicles'),
            'clothing': _l('Clothing'),
            'other': _l('Other'),
        },
        'deposit': {
            'home_services': _l('Home services'),
            'trades': _l('Trades'),
            'auto': _l('Auto'),
            'moving': _l('Moving'),
            'cleaning': _l('Cleaning'),
            'tutoring': _l('Tutoring'),
            'creative': _l('Creative'),
            'professional': _l('Professional services'),
            'other': _l('Other'),
        },
        'milestone': {
            'home_services': _l('Home services'),
            'trades': _l('Trades'),
            'auto': _l('Auto'),
            'moving': _l('Moving'),
            'cleaning': _l('Cleaning'),
            'tutoring': _l('Tutoring'),
            'creative': _l('Creative'),
            'professional': _l('Professional services'),
            'other': _l('Other'),
        },
        'group_buy': {
            # Same list as sale: a group buy is a pooled purchase
            # of goods, pickup only — no shipping, like a sale.
            'electronics': _l('Electronics'),
            'home_garden': _l('Home & garden'),
            'vehicles': _l('Vehicles'),
            'clothing': _l('Clothing'),
            'other': _l('Other'),
        },
        'referral': {
            'other': _l('Other'),
        },
        'event': {
            # Same list as sale: an event is a ticketed listing
            # like a sale listing.
            'electronics': _l('Electronics'),
            'home_garden': _l('Home & garden'),
            'vehicles': _l('Vehicles'),
            'clothing': _l('Clothing'),
            'other': _l('Other'),
        },
        'collection': {
            # Same list as sale.
            'electronics': _l('Electronics'),
            'home_garden': _l('Home & garden'),
            'vehicles': _l('Vehicles'),
            'clothing': _l('Clothing'),
            'other': _l('Other'),
        },
    }

    # Kinds where the poster pays (True) vs is paid (False).
    PAYER_IS_POSTER_KINDS = {'referral', 'gig', 'deposit', 'milestone'}

    # Banned goods / services. The form screens title + description
    # against these keywords (case-insensitive) and the poster must
    # attest the deal contains none of them; the full list is shown
    # on /help. Keep the keywords short — the validator matches
    # substrings, so 'gun' would also catch 'gunmetal'; prefer
    # multi-word phrases and unambiguous terms.
    PROHIBITED_ITEMS = [
        'weapon', 'firearm', 'gun', 'ammunition', 'explosive',
        'stolen goods', 'counterfeit', 'fake designer',
        'illegal drugs', 'cocaine', 'heroin', 'methamphetamine',
        'prescription drugs',
    ]
    PROHIBITED_SERVICES = [
        'adult services', 'escort services', 'prostitution',
        'illegal services', 'hacking services', 'forged documents',
        'fake documents', 'money laundering',
    ]

    @validates('kind')
    def _validate_kind(self, key, value):
        if value is not None and value not in self.VALID_KINDS:
            raise ValueError(
                f"deal kind must be one of {self.VALID_KINDS}, got {value!r}"
            )
        return value

    @validates('status')
    def _validate_status(self, key, value):
        if value is not None and value not in self.VALID_STATUSES:
            raise ValueError(
                f"deal status must be one of {self.VALID_STATUSES}, got {value!r}"
            )
        return value

    @validates('payment_status')
    def _validate_payment_status(self, key, value):
        if value is not None and value not in self.VALID_PAYMENT_STATUSES:
            raise ValueError(
                f"deal payment_status must be one of "
                f"{self.VALID_PAYMENT_STATUSES}, got {value!r}"
            )
        return value

    @validates('currency')
    def _validate_currency(self, key, value):
        return validate_currency(value)

    @validates('price')
    def _validate_price(self, key, value):
        """Price floors: a positive gig price must be at least $20;
        a deposit at least $20 (same as a gig); a referral-kind deal
        at least $50 (the paid-need floor); a sale at least $5 — and
        a sale may NOT be free at all (None or 0): a $0 sale row is
        a bricked listing (the form rejects <$5, the fund route
        refuses free deals, take_deal refuses all sales, so a free
        sale could never be bought). A group buy has the same $5
        floor on its per-person share and the same no-free rule: a
        $0 share is meaningless. A milestone job's total is at
        least $20 and never free either: its steps split the total
        at $5+ each. An event's ticket price is at least $5 and
        never free either: a $0 ticket holds nothing. A
        collection's price IS its target amount: at least $20 and
        never free. Free deals (None or 0) pass for every other
        kind. Negative prices are rejected outright.
        NOTE: this reads self.kind, and SQLAlchemy validates in
        __init__ kwarg order — a price set before the kind slips
        past the floors here, so __init__ re-validates once all
        attributes are set."""
        if value is not None and value < 0:
            raise ValueError(
                f"deal price must be 0 (free) or positive, got {value!r}"
            )
        if self.kind == 'sale':
            if value is None or value < MIN_SALE_PRICE_CAD:
                raise ValueError(
                    f"sale price must be at least "
                    f"${MIN_SALE_PRICE_CAD}, got {value!r}"
                )
            return value
        if self.kind == 'group_buy':
            # A group buy's price is the per-person share: it must
            # be at least $5, and a $0 share is meaningless — the
            # same no-free rule as a sale.
            if value is None or value < MIN_GROUP_BUY_PRICE_CAD:
                raise ValueError(
                    f"group buy price must be at least "
                    f"${MIN_GROUP_BUY_PRICE_CAD}, got {value!r}"
                )
            return value
        if self.kind == 'milestone':
            # The total job price: at least $20, and never free —
            # the milestones split the total, each at least $5,
            # so a $0 total could never split.
            if value is None or value < MIN_MILESTONE_PRICE_CAD:
                raise ValueError(
                    f"milestone price must be at least "
                    f"${MIN_MILESTONE_PRICE_CAD}, got {value!r}"
                )
            return value
        if self.kind == 'event':
            # The ticket/entry price: at least $5, and never free
            # — a $0 ticket holds nothing and releases nothing.
            if value is None or value < MIN_EVENT_PRICE_CAD:
                raise ValueError(
                    f"event price must be at least "
                    f"${MIN_EVENT_PRICE_CAD}, got {value!r}"
                )
            return value
        if self.kind == 'collection':
            # The price IS the target amount: at least $20, and
            # never free — a $0 target is not a collection.
            if value is None or value < MIN_COLLECTION_TARGET_CAD:
                raise ValueError(
                    f"collection target must be at least "
                    f"${MIN_COLLECTION_TARGET_CAD}, got {value!r}"
                )
            return value
        if value is not None and value > 0:
            if self.kind == 'gig' and value < MIN_GIG_PRICE_CAD:
                raise ValueError(
                    f"gig price must be 0 (free) or at least "
                    f"${MIN_GIG_PRICE_CAD}, got {value!r}"
                )
            if self.kind == 'deposit' and value < MIN_DEPOSIT_PRICE_CAD:
                raise ValueError(
                    f"deposit price must be 0 (free) or at least "
                    f"${MIN_DEPOSIT_PRICE_CAD}, got {value!r}"
                )
            if self.kind == 'referral' and value < MIN_REFERRAL_DEAL_CAD:
                raise ValueError(
                    f"referral deal price must be 0 (free) or at least "
                    f"${MIN_REFERRAL_DEAL_CAD}, got {value!r}"
                )
        return value

    @validates('max_participants')
    def _validate_max_participants(self, key, value):
        """A cap, when set, is at least 1 (blank = unlimited)."""
        if value is not None and value < 1:
            raise ValueError(
                f"deal max_participants must be at least 1, got {value!r}"
            )
        return value

    @validates('referral_reward')
    def _validate_referral_reward(self, key, value):
        """An attached referral reward is never negative (there was
        no model check at all before this)."""
        if value is not None and value < 0:
            raise ValueError(
                f"deal referral_reward must be 0 or positive, got {value!r}"
            )
        return value

    @validates('goal_amount')
    def _validate_goal_amount(self, key, value):
        """A pooled goal is never negative (there was no model check
        at all before this)."""
        if value is not None and value < 0:
            raise ValueError(
                f"deal goal_amount must be 0 or positive, got {value!r}"
            )
        return value

    @validates('title')
    def _set_slug_from_title(self, key, value):
        if value and not self.slug:
            self.slug = slugify(value)
        return value

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    kind = db.Column(db.String(20), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    slug = db.Column(db.String(120), nullable=False, index=True)
    shortcode = db.Column(db.String(6), nullable=False, unique=True, index=True)
    description = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(30), nullable=True)
    price = db.Column(db.Numeric(12, 2), nullable=True)
    currency = db.Column(db.String(3), nullable=False, default=DEFAULT_CURRENCY)
    transaction_fee = db.Column(db.Numeric(12, 2), nullable=True)
    poster_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=False, index=True)
    # The other side: seller for gig/sale, referrer for referral
    # kind, provider for deposit/milestone. Set when someone takes
    # the deal.
    fulfiller_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=True, index=True)
    # Only when a referral reward is attached to the deal.
    referrer_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=True, index=True)
    group_id = db.Column(db.String(36), db.ForeignKey('groups.id'), nullable=True, index=True)
    # The referrer's share of the post-fee base, locked at posting
    # (copied from the group at posting time, like Bounty).
    referrer_share_pct = db.Column(db.Integer, nullable=True)
    payer_is_poster = db.Column(db.Boolean, nullable=False, default=True)
    location = db.Column(db.String(200), nullable=True)
    pickup_location = db.Column(db.String(200), nullable=True)
    event_date = db.Column(db.DateTime, nullable=True)
    # Booking time for a deposit (HH:MM, optional — the date lives
    # in event_date). A typed Time column, not a string: the form
    # carries a TimeField and the detail page formats it.
    event_time = db.Column(db.Time, nullable=True)
    # Deposit only: the provider marked the service done and said
    # the buyer didn't show up. The 48h auto-release clock runs
    # from that mark; if the buyer disputes in the window the
    # arbiter decides, with the deal thread as the evidence
    # channel. Never reset by a dismissed dispute — it records
    # what the provider claimed at the mark; cleared only by a
    # refund, which rejects the claim (see refund_deal). The
    # migration carries the same server default + non-nullable,
    # so pre-existing rows never read NULL on Postgres.
    buyer_no_show = db.Column(
        db.Boolean, nullable=False, default=False, server_default='false')
    deadline = db.Column(db.DateTime, nullable=True)
    goal_amount = db.Column(db.Numeric(12, 2), nullable=True)
    amount_raised = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal('0'))
    # Group buy only: the maximum number of participants. Null
    # (blank on the form) means unlimited — joining is refused
    # once the count of paid/held contributions reaches this.
    # No minimum participants, no join deadline in Phase 4.
    max_participants = db.Column(db.Integer, nullable=True)
    # Optional reward attached to any deal, paid to the referrer.
    referral_reward = db.Column(db.Numeric(12, 2), nullable=True)
    stripe_payment_intent = db.Column(db.String(100), nullable=True)
    # A late/duplicate checkout whose authorization could NOT be
    # cancelled (Stripe unreachable when it landed): the orphaned
    # PaymentIntent id, so an admin can find and release it — see
    # utils.deals._record_orphaned_payment_intent. Only the latest
    # orphan is kept here; the log keeps the full history.
    orphaned_payment_intent = db.Column(db.String(100), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='draft')
    payment_status = db.Column(db.String(20), nullable=False, default='unsecured')
    auto_release_at = db.Column(db.DateTime, nullable=True)
    buyer_confirmed = db.Column(db.Boolean, nullable=False, default=False)
    seller_confirmed = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    poster = db.relationship('User', foreign_keys=[poster_id])
    fulfiller = db.relationship('User', foreign_keys=[fulfiller_id])
    referrer = db.relationship('User', foreign_keys=[referrer_id])
    group = db.relationship('Group', foreign_keys=[group_id])
    messages = db.relationship('Message', backref='deal', lazy='dynamic')
    milestones = db.relationship(
        'DealMilestone', backref='deal', lazy='dynamic',
        cascade='all, delete-orphan')
    contributions = db.relationship(
        'DealContribution', backref='deal', lazy='dynamic',
        cascade='all, delete-orphan')
    disputes = db.relationship(
        'DealDispute', backref='deal', lazy='dynamic',
        cascade='all, delete-orphan')
    reviews = db.relationship(
        'DealReview', backref='deal', lazy='dynamic',
        cascade='all, delete-orphan')
    payouts = db.relationship(
        'DealPayout', backref='deal', lazy='dynamic',
        cascade='all, delete-orphan')
    # Listing photos (Phase 2, sale deals): public /uploads/posts/...
    # URLs, saved through the post-photo upload path. Ordered by
    # the position set at save time (upload order) — created_at
    # alone is not enough, same-loop saves can share a timestamp
    # and make the board card nondeterministic. photos[0] is the
    # board card image.
    photos = db.relationship(
        'DealPhoto', backref='deal', lazy='select',
        cascade='all, delete-orphan',
        order_by='DealPhoto.position, DealPhoto.created_at')

    def __init__(self, *args, **kwargs):
        # Derive payer_is_poster from the kind when the caller did
        # not set it explicitly.
        if 'payer_is_poster' not in kwargs and kwargs.get('kind') is not None:
            kwargs['payer_is_poster'] = kwargs['kind'] in self.PAYER_IS_POSTER_KINDS
        super().__init__(*args, **kwargs)
        # SQLAlchemy runs @validates in __init__ kwarg order, so a
        # price passed BEFORE the kind was never floor-checked (the
        # validator saw kind None). Re-validate now that every
        # attribute is set — this also catches negative amounts set
        # in any order.
        self._validate_price('price', self.price)
        self._validate_max_participants(
            'max_participants', self.max_participants)
        self._validate_referral_reward(
            'referral_reward', self.referral_reward)
        self._validate_goal_amount('goal_amount', self.goal_amount)

    def __repr__(self):
        return f'<Deal {self.kind} {self.title}>'

    @property
    def url_slug(self):
        if self.slug and self.shortcode:
            return f'{self.slug}-{self.shortcode}'
        return self.id

    @property
    def kind_label(self):
        return self.KIND_LABELS.get(self.kind, self.kind)

    @property
    def category_label(self):
        if not self.category:
            return None
        return self.CATEGORIES.get(self.kind, {}).get(
            self.category, self.category
        )

    @property
    def event_time_display(self):
        """The booking time as 'HH:MM', or None when unset."""
        if not self.event_time:
            return None
        return self.event_time.strftime('%H:%M')

    @property
    def is_free(self):
        return not self.price or self.price == 0

    @property
    def is_publicly_visible(self):
        """A paid deal shows on the board only once its payment is
        secured (held); free deals are always visible. A sale
        listing is the exception: the seller never funds it — the
        BUYER pays after the listing is live — so a sale shows
        from 'held' on, before any payment is secured. A group buy
        is the same exception: the organizer never funds it, the
        PARTICIPANTS pay after it is posted, so it shows from
        'held' on too — otherwise nobody could find it to join.
        Events and collections are the same: the organizer never
        funds them, the attendees / contributors pay after
        posting, so they show from 'held' on too.
        Drafts, cancelled and refunded deals never show. A
        milestone job is the same exception: the poster never
        funds the whole job at posting — each step is funded
        when it becomes current, so the job shows from 'held'
        on, before any step's hold exists."""
        if self.status in ('draft', 'cancelled', 'refunded'):
            return False
        return (self.payment_status == 'secured' or self.is_free
                or self.kind in ('sale', 'group_buy', 'event',
                                 'collection', 'milestone'))

    @classmethod
    def publicly_visible_filter(cls):
        """SQLAlchemy criterion matching is_publicly_visible."""
        from sqlalchemy import and_, or_
        return and_(
            cls.status.notin_(['draft', 'cancelled', 'refunded']),
            or_(
                cls.payment_status == 'secured',
                cls.price.is_(None),
                cls.price <= 0,
                cls.kind.in_(['sale', 'group_buy', 'event',
                              'collection', 'milestone']),
            ),
        )

    @property
    def payer_id(self):
        """The user who pays for this deal: the poster when
        payer_is_poster, otherwise the fulfiller (the buyer)."""
        return self.poster_id if self.payer_is_poster else self.fulfiller_id

    @property
    def payee_id(self):
        """The user who gets paid: the fulfiller when the poster
        pays, otherwise the poster."""
        return self.fulfiller_id if self.payer_is_poster else self.poster_id

    def set_status(self, new_status):
        """Move to new_status, enforcing the transition map. Raises
        ValueError on an illegal transition (a bug, not user input)."""
        if new_status not in self.VALID_STATUSES:
            raise ValueError(f"unknown deal status {new_status!r}")
        allowed = self.TRANSITIONS.get(self.status or 'draft', set())
        if new_status != self.status and new_status not in allowed:
            raise ValueError(
                f"illegal deal transition {self.status!r} -> {new_status!r}"
            )
        self.status = new_status

    def auto_release_delay(self):
        """How long after entering awaiting_confirmation the deal
        auto-releases (no open dispute): 3 days for gigs and
        milestone steps, 48h for goods pickup / group-buy delivery
        and everything else."""
        if self.kind in ('gig', 'milestone'):
            return timedelta(days=3)
        return timedelta(hours=48)

    def to_dict(self):
        return {
            'id': self.id,
            'kind': self.kind,
            'title': self.title,
            'description': self.description,
            'category': self.category,
            'price': float(self.price) if self.price else None,
            'currency': self.currency,
            'poster_id': self.poster_id,
            'fulfiller_id': self.fulfiller_id,
            'referrer_id': self.referrer_id,
            'group_id': self.group_id,
            'status': self.status,
            'payment_status': self.payment_status,
            'location': self.location,
            'event_date': self.event_date.isoformat() if self.event_date else None,
            'event_time': self.event_time_display,
            'buyer_no_show': self.buyer_no_show,
            'max_participants': self.max_participants,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


@event.listens_for(Deal, 'before_insert')
def _ensure_slug_and_shortcode(mapper, connection, target):
    """Mirror of the Bounty backstop: slug from the title, unique
    shortcode via a DB lookup on the event's connection."""
    if not target.slug:
        target.slug = slugify(target.title or '')
    table = Deal.__table__

    def _taken(code):
        if any(
            o is not target and o.shortcode == code
            for o in db.session.new
            if isinstance(o, Deal)
        ):
            return True
        return connection.execute(
            select(table.c.id).where(table.c.shortcode == code)
        ).first() is not None

    if not target.shortcode or _taken(target.shortcode):
        target.shortcode = unique_shortcode(_taken)
