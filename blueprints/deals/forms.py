"""Deal forms (Phase 0: Protected Deals)."""
import logging
from datetime import date, datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

from flask_wtf import FlaskForm
from wtforms import (
    BooleanField, DateField, DecimalField, IntegerField,
    MultipleFileField, SelectField, StringField, SubmitField,
    TextAreaField, TimeField,
)
from flask_babel import lazy_gettext as _l
from wtforms.validators import (
    DataRequired, Length, NumberRange, Optional, ValidationError,
)

from models.deal import (
    Deal, MAX_MILESTONE_COUNT, MIN_COLLECTION_TARGET_CAD,
    MIN_CONTRIBUTION_CAD, MIN_DEPOSIT_PRICE_CAD,
    MIN_EVENT_PRICE_CAD, MIN_GIG_PRICE_CAD, MIN_GROUP_BUY_PRICE_CAD,
    MIN_MILESTONE_AMOUNT_CAD, MIN_MILESTONE_COUNT,
    MIN_MILESTONE_PRICE_CAD, MIN_REFERRAL_DEAL_CAD, MIN_SALE_PRICE_CAD,
)
from utils.currency import CURRENCY_SYMBOLS, DEFAULT_CURRENCY

#: Photo extensions for sale listings — the same set as post
#: photos (blueprints/social/routes.py POST_PHOTO_EXTENSIONS):
#: extension-only check, same known limitation.
DEAL_PHOTO_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

#: A listing carries at most 5 photos (the 16MB request cap bounds
#: the total size anyway).
MAX_DEAL_PHOTOS = 5

#: The user's home timezone. The service-date past-check compares
#: against the Montreal date, not the server-local (UTC) date —
#: from 19:00 to midnight EST, UTC is already tomorrow and today's
#: Montreal date would be falsely rejected. If tzdata is missing
#: the module used to crash on import (a bare ZoneInfo call); it
#: now falls back to a FIXED UTC-5 offset (Montreal standard
#: time, no DST — at most ~1h off, on the late side) and logs,
#: mirroring utils/deals.py MONTREAL_TZ.
try:
    MONTREAL_TZ = ZoneInfo('America/Toronto')
except Exception:
    logger.warning(
        'MONTREAL_TZ: America/Toronto timezone unavailable '
        '(tzdata missing?) — falling back to a fixed UTC-5 offset '
        '(approximate, no DST)',
        exc_info=True)
    from datetime import timezone as _timezone, timedelta as _timedelta
    MONTREAL_TZ = _timezone(_timedelta(hours=-5))


def montreal_today():
    """Today's date in Montreal (America/Toronto), falling back to
    the fixed UTC-5 offset when the timezone database is missing
    (MONTREAL_TZ above), and to the server-local date only when
    even that fails. The fallback is logged: a missing tzdata
    silently shifts the past-date check by a day in the evening,
    so a fallback in production means tzdata needs installing on
    the server."""
    try:
        return datetime.now(MONTREAL_TZ).date()
    except Exception:
        logger.warning(
            'montreal_today: America/Toronto timezone unavailable '
            '(tzdata missing?) — falling back to the server-local date',
            exc_info=True)
        return date.today()


def allowed_deal_photo(filename):
    """Extension check for a listing photo (same rule as post
    photos — extension only)."""
    return '.' in (filename or '') and filename.rsplit('.', 1)[1].lower() in DEAL_PHOTO_EXTENSIONS


def contains_prohibited(text):
    """Case-insensitive keyword screen against the banned lists.
    Returns the matched keyword, or None."""
    haystack = (text or '').lower()
    for keyword in Deal.PROHIBITED_ITEMS + Deal.PROHIBITED_SERVICES:
        if keyword.lower() in haystack:
            return keyword
    return None


def _category_choices(kind):
    """Choices for one kind's categories (keys are unique per kind
    except 'other')."""
    return [
        (key, label)
        for key, label in Deal.CATEGORIES.get(kind, {}).items()
    ]


def _all_category_choices():
    choices = [('', 'No category')]
    seen = set()
    for kind in Deal.VALID_KINDS:
        for key, label in Deal.CATEGORIES.get(kind, {}).items():
            if key in seen:
                continue
            seen.add(key)
            choices.append((key, label))
    return choices


class DealForm(FlaskForm):
    """Form for posting a new deal. Referral, gig and sale are
    offered since Phases 0–2, deposit since Phase 3
    (Deal.POSTABLE_KINDS); the model accepts all kinds."""
    kind = SelectField(_l('What kind of deal is this?'), choices=[
        (k, Deal.KIND_LABELS[k]) for k in Deal.POSTABLE_KINDS
    ], validators=[DataRequired(message=_l('Please select a kind'))])
    # validate_choice=False: the route validates the category
    # against the chosen kind.
    category = SelectField(_l('Category'), choices=_all_category_choices(),
                           validate_choice=False)
    title = StringField(_l('Title'), validators=[
        DataRequired(message=_l('Title is required')),
        Length(min=10, max=200, message=_l('Title must be between 10 and 200 characters'))
    ])
    description = TextAreaField(_l('Description'), validators=[
        DataRequired(message=_l('Description is required')),
        Length(min=20, message=_l('Please provide at least 20 characters'))
    ])
    price = DecimalField(_l('Price (CAD)'), validators=[
        Optional(), NumberRange(min=0, max=100000, message=_l('Price must be between $0 and $100,000'))
    ])
    photos = MultipleFileField(_l('Photos'))
    referral_reward = DecimalField(_l('Referral reward (optional, CAD)'), validators=[
        Optional(), NumberRange(min=0, max=100000, message=_l('Referral reward must be between $0 and $100,000'))
    ])
    currency = SelectField(_l('Currency'), choices=[
        ('CAD', f'CAD — {CURRENCY_SYMBOLS["CAD"]}')
    ], default=DEFAULT_CURRENCY)
    location = StringField(_l('Location'), validators=[
        Length(max=200, message=_l('Location must be under 200 characters'))
    ])
    pickup_location = StringField(_l('Pickup location'), validators=[
        Length(max=200, message=_l('Pickup location must be under 200 characters'))
    ])
    event_date = DateField(_l('Service date'), validators=[Optional()])
    # Deposit bookings only: the time of the booking (HH:MM).
    # Optional — a booking with a date but no set time is still a
    # booking; the time can go in the description instead.
    event_time = TimeField(_l('Booking time'), validators=[Optional()])
    deadline = DateField(_l('Deadline'), validators=[Optional()])
    # Group buys only: the maximum number of participants. Blank
    # means unlimited — joining is refused once the count of
    # paid/held shares reaches this.
    max_participants = IntegerField(
        _l('Maximum participants (optional)'), validators=[
            Optional(),
            NumberRange(min=1, max=1000, message=_l(
                'Maximum participants must be between 1 and 1000')),
        ])
    # Milestone jobs only: up to 5 steps, each with a title and an
    # amount. The steps split the total price — the form (and the
    # engine backstop) refuses a set whose amounts do not add up
    # to the price exactly. Fields are numbered so the route can
    # read them in order; blank rows are ignored.
    milestone_title_1 = StringField(_l('Step 1 title'), validators=[
        Optional(), Length(max=200, message=_l(
            'Step title must be under 200 characters'))])
    milestone_amount_1 = DecimalField(_l('Step 1 amount (CAD)'), validators=[
        Optional(), NumberRange(min=0, max=100000, message=_l(
            'Step amount must be between $0 and $100,000'))])
    milestone_title_2 = StringField(_l('Step 2 title'), validators=[
        Optional(), Length(max=200, message=_l(
            'Step title must be under 200 characters'))])
    milestone_amount_2 = DecimalField(_l('Step 2 amount (CAD)'), validators=[
        Optional(), NumberRange(min=0, max=100000, message=_l(
            'Step amount must be between $0 and $100,000'))])
    milestone_title_3 = StringField(_l('Step 3 title'), validators=[
        Optional(), Length(max=200, message=_l(
            'Step title must be under 200 characters'))])
    milestone_amount_3 = DecimalField(_l('Step 3 amount (CAD)'), validators=[
        Optional(), NumberRange(min=0, max=100000, message=_l(
            'Step amount must be between $0 and $100,000'))])
    milestone_title_4 = StringField(_l('Step 4 title'), validators=[
        Optional(), Length(max=200, message=_l(
            'Step title must be under 200 characters'))])
    milestone_amount_4 = DecimalField(_l('Step 4 amount (CAD)'), validators=[
        Optional(), NumberRange(min=0, max=100000, message=_l(
            'Step amount must be between $0 and $100,000'))])
    milestone_title_5 = StringField(_l('Step 5 title'), validators=[
        Optional(), Length(max=200, message=_l(
            'Step title must be under 200 characters'))])
    milestone_amount_5 = DecimalField(_l('Step 5 amount (CAD)'), validators=[
        Optional(), NumberRange(min=0, max=100000, message=_l(
            'Step amount must be between $0 and $100,000'))])
    attestation = BooleanField(_l(
        'I confirm this deal does not contain any prohibited item or '
        'service (weapons, drugs, stolen or counterfeit goods, illegal '
        'services, adult services).'), validators=[
        DataRequired(message=_l('Please confirm your deal contains nothing prohibited'))
    ])
    submit = SubmitField(_l('Post Deal'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Milestone-job posting is gated by
        # utils.deals.MILESTONE_POSTING_ENABLED (ON since the
        # one-hold-per-step redesign passed audit + re-audit;
        # the flag is the kill-switch): 'milestone' is not
        # offered as a kind while the flag is off. The choices
        # are filtered per instance (not at class definition)
        # so tests can toggle the flag and see the choice
        # appear/disappear.
        from utils.deals import MILESTONE_POSTING_ENABLED
        if not MILESTONE_POSTING_ENABLED:
            self.kind.choices = [
                (k, label) for k, label in self.kind.choices
                if k != 'milestone'
            ]

    def milestone_steps(self):
        """The filled-in milestone rows as (title, amount) pairs,
        in order. Blank rows are ignored."""
        steps = []
        for i in range(1, MAX_MILESTONE_COUNT + 1):
            title = (getattr(
                self, f'milestone_title_{i}').data or '').strip()
            amount = getattr(self, f'milestone_amount_{i}').data
            if title or amount:
                steps.append((title, amount))
        return steps

    def validate(self, extra_validators=None):
        """Cross-field checks (the per-field validators run first
        via super()): an event needs a date, a collection needs a
        deadline; a milestone job needs 2–5 steps, each with a
        title and an amount of at least $5, and the step amounts
        must add up to the total price exactly — a mismatch is
        refused, never silently adjusted."""
        if not super().validate(extra_validators=extra_validators):
            return False
        if self.kind.data == 'event' and not self.event_date.data:
            self.event_date.errors.append(
                _l('An event needs a date — pick the day it happens.'))
            return False
        if self.kind.data == 'collection' and not self.event_date.data:
            self.event_date.errors.append(
                _l('A collection needs a deadline — pick the day it closes.'))
            return False
        if self.kind.data != 'milestone':
            return True
        steps = self.milestone_steps()
        for i, (title, amount) in enumerate(steps, start=1):
            if not title:
                getattr(self, f'milestone_title_{i}').errors.append(
                    _l('Each step needs a title.'))
                return False
            if not amount:
                getattr(self, f'milestone_amount_{i}').errors.append(
                    _l('Each step needs an amount.'))
                return False
        if len(steps) < MIN_MILESTONE_COUNT:
            self.milestone_title_1.errors.append(
                _l('A milestone job needs at least %(count)s steps — '
                   'a one-step job is a gig, post it as one.',
                   count=MIN_MILESTONE_COUNT))
            return False
        for i, (_title, amount) in enumerate(steps, start=1):
            if amount < MIN_MILESTONE_AMOUNT_CAD:
                getattr(self, f'milestone_amount_{i}').errors.append(
                    _l('Each step needs at least $%(floor)s.',
                       floor=MIN_MILESTONE_AMOUNT_CAD))
                return False
        total = sum((amount for _t, amount in steps), 0)
        price = self.price.data
        if price and total != price:
            self.price.errors.append(
                _l('The steps must add up to the total price '
                   '($%(total)s of $%(price)s).',
                   total=total, price=price))
            return False
        return True

    def validate_title(self, field):
        bad = contains_prohibited(field.data)
        if bad:
            raise ValidationError(
                _l('This deal mentions something prohibited (%(item)s) — '
                   'prohibited items and services cannot be posted.',
                   item=bad)
            )

    def validate_description(self, field):
        bad = contains_prohibited(field.data)
        if bad:
            raise ValidationError(
                _l('This deal mentions something prohibited (%(item)s) — '
                   'prohibited items and services cannot be posted.',
                   item=bad)
            )

    def validate_event_date(self, field):
        if field.data and field.data < montreal_today():
            raise ValidationError(
                _l('The service date cannot be in the past.')
            )

    def validate_photos(self, field):
        """Sale listings need at least one photo (a listing with no
        photo is a scam vector); every photo must be a PNG, JPG,
        GIF or WEBP, at most 5. Gigs and referrals may carry photos
        too, but they are optional there."""
        files = [f for f in (field.data or []) if f and f.filename]
        for f in files:
            if not allowed_deal_photo(f.filename):
                raise ValidationError(
                    _l('Please use a PNG, JPG, GIF or WEBP photo.')
                )
        if len(files) > MAX_DEAL_PHOTOS:
            raise ValidationError(
                _l('A listing can have at most %(max)s photos.',
                   max=MAX_DEAL_PHOTOS)
            )
        if self.kind.data == 'sale' and not files:
            raise ValidationError(
                _l('A sale listing needs at least one photo — buyers '
                   'need to see what they are buying.')
            )

    def validate_price(self, field):
        if self.kind.data == 'sale':
            # A sale has no payment to hold when it is free, so
            # there is no Buy flow — a sale MUST carry a price of
            # at least $5.
            if not field.data or field.data <= 0:
                raise ValidationError(
                    _l('A sale needs a price of at least $%(floor)s.',
                       floor=MIN_SALE_PRICE_CAD)
                )
            if field.data < MIN_SALE_PRICE_CAD:
                raise ValidationError(
                    _l('A sale needs a price of at least $%(floor)s.',
                       floor=MIN_SALE_PRICE_CAD)
                )
            return
        if self.kind.data == 'group_buy':
            # The price is the per-person share: a $0 share is
            # meaningless (nothing to hold, nothing to split), so
            # a group buy MUST carry a share of at least $5, like
            # a sale.
            if not field.data or field.data <= 0:
                raise ValidationError(
                    _l('A group buy needs a per-person share of at '
                       'least $%(floor)s.',
                       floor=MIN_GROUP_BUY_PRICE_CAD)
                )
            if field.data < MIN_GROUP_BUY_PRICE_CAD:
                raise ValidationError(
                    _l('A group buy needs a per-person share of at '
                       'least $%(floor)s.',
                       floor=MIN_GROUP_BUY_PRICE_CAD)
                )
            return
        if self.kind.data == 'milestone':
            # The price is the TOTAL job price: at least $20, and
            # never free — the steps split it at $5+ each, so a $0
            # total could never split.
            if not field.data or field.data < MIN_MILESTONE_PRICE_CAD:
                raise ValidationError(
                    _l('A milestone job needs a total price of at '
                       'least $%(floor)s.',
                       floor=MIN_MILESTONE_PRICE_CAD)
                )
            return
        if self.kind.data == 'event':
            # The price is the ticket/entry price: at least $5,
            # and never free — a $0 ticket holds nothing.
            if not field.data or field.data < MIN_EVENT_PRICE_CAD:
                raise ValidationError(
                    _l('An event needs a ticket price of at least '
                       '$%(floor)s.',
                       floor=MIN_EVENT_PRICE_CAD)
                )
            return
        if self.kind.data == 'collection':
            # The price IS the target amount: at least $20, and
            # never free — a $0 target is not a collection.
            if not field.data or field.data < MIN_COLLECTION_TARGET_CAD:
                raise ValidationError(
                    _l('A collection needs a target amount of at '
                       'least $%(floor)s.',
                       floor=MIN_COLLECTION_TARGET_CAD)
                )
            return
        if field.data and field.data > 0:
            kind = self.kind.data
            if kind == 'gig' and field.data < MIN_GIG_PRICE_CAD:
                raise ValidationError(
                    _l('A paid gig needs a price of at least $%(floor)s — '
                       'or post it as a free deal ($0).',
                       floor=MIN_GIG_PRICE_CAD)
                )
            if kind == 'deposit' and field.data < MIN_DEPOSIT_PRICE_CAD:
                # Phase 3: a booking deposit has the same $20
                # floor as a gig — below that the Stripe fee eats
                # it. A $0 deposit (a booking with no money held)
                # stays allowed, like a free gig.
                raise ValidationError(
                    _l('A paid deposit needs a price of at least '
                       '$%(floor)s — or post it as a free deal ($0).',
                       floor=MIN_DEPOSIT_PRICE_CAD)
                )
            if kind == 'referral' and field.data < MIN_REFERRAL_DEAL_CAD:
                raise ValidationError(
                    _l('A paid referral deal needs a price of at least '
                       '$%(floor)s — or post it as a free deal ($0).',
                       floor=MIN_REFERRAL_DEAL_CAD)
                )

    def validate_referral_reward(self, field):
        if field.data and field.data > 0:
            if self.kind.data not in ('referral', 'gig'):
                # Phase 1: an attached referral reward is allowed
                # on referral-kind deals and on gigs (the referrer-
                # attachment flow pays it out); the later kinds
                # have no referrer flow yet, so the money would be
                # funded with nobody able to earn it.
                raise ValidationError(
                    _l('A referral reward can only be attached to a '
                       'referral or gig deal.')
                )
            if not self.price.data or self.price.data <= 0:
                # A free deal funds NO Checkout hold, so a reward
                # on it would promise money that never exists.
                # (fund_deal has the same check as a backstop.)
                raise ValidationError(
                    _l('A referral reward needs a paid deal — a free '
                       'deal cannot carry a referral reward.')
                )
            if field.data < MIN_REFERRAL_DEAL_CAD:
                # Same floor as a referral-kind deal: below $50
                # Stripe's fee eats the reward.
                raise ValidationError(
                    _l('A referral reward needs to be at least $%(floor)s.',
                       floor=MIN_REFERRAL_DEAL_CAD)
                )


class DealContributionForm(FlaskForm):
    """The amount a contributor pays into a collection: they
    choose it at join time (at least $5, no top-ups in this
    phase — one contribution per user per collection). Events
    and group buys need no amount (the ticket / share price is
    fixed on the deal), so this form is collection-only."""
    amount = DecimalField(_l('Your contribution (CAD)'), validators=[
        DataRequired(message=_l('Enter an amount')),
        NumberRange(min=5, max=100000, message=_l(
            'A contribution needs to be between $5 and $100,000')),
    ])
    submit = SubmitField(_l('Contribute'))


class DealDisputeForm(FlaskForm):
    """Form for opening a dispute on a deal."""
    reason = TextAreaField(_l('What went wrong?'), validators=[
        DataRequired(message=_l('Please explain what went wrong')),
        Length(min=20, max=2000, message=_l('Please explain in 20 to 2000 characters'))
    ])
    submit = SubmitField(_l('Open Dispute'))


class DealMessageForm(FlaskForm):
    """A message in the deal thread."""
    content = TextAreaField(_l('Message'), validators=[
        DataRequired(message=_l('Write a message first')),
        Length(min=1, max=5000, message=_l('Message must be under 5000 characters'))
    ])
    submit = SubmitField(_l('Send'))
