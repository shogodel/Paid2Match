"""Deal review model (Phase 0: Protected Deals).

Mirrors Review (double-blind, two dimensions, 14-day reveal) but
tied to a Deal. reviewee_role is 'buyer', 'seller' or 'referrer'
(the deal's sides are buyer/seller rather than poster/referrer).
Only revealed deal reviews feed the trust score (see
utils/trust.py, alongside match reviews).
"""
from datetime import timedelta

from sqlalchemy import func
from sqlalchemy.orm import validates

from extensions import db
from flask_babel import lazy_gettext as _l
from models import generate_uuid, utc_now


class DealReview(db.Model):
    """One side's review of the other after a completed deal."""
    __tablename__ = 'deal_reviews'
    __table_args__ = (
        db.UniqueConstraint(
            'deal_id', 'reviewer_id', name='uq_deal_review_deal_reviewer'
        ),
    )

    REVIEWEE_ROLES = ['buyer', 'seller', 'referrer']
    DIMENSION_LABELS = {
        'buyer': (_l('Communication & speed'), _l('Payment reliability')),
        'seller': (_l('Quality of work'), _l('Communication')),
        'referrer': (_l('Referral quality'), _l('Communication')),
    }
    REVEAL_DAYS = 14

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    deal_id = db.Column(db.String(36), db.ForeignKey('deals.id'), nullable=False, index=True)
    reviewer_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=False, index=True)
    reviewee_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=False, index=True)
    reviewee_role = db.Column(db.String(10), nullable=False)
    rating_primary = db.Column(db.Integer, nullable=False)
    rating_secondary = db.Column(db.Integer, nullable=False)
    comment = db.Column(db.Text, nullable=True)
    revealed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)

    reviewer = db.relationship('User', foreign_keys=[reviewer_id])
    reviewee = db.relationship('User', foreign_keys=[reviewee_id])

    def __repr__(self):
        return f'<DealReview {self.reviewer_id} -> {self.reviewee_id} ({self.deal_id})>'

    @validates('rating_primary', 'rating_secondary')
    def _validate_rating(self, key, value):
        """Both dimensions are 1–5 stars (Review has no such check;
        DealReview gets one so a bad write cannot poison the trust
        score)."""
        if value is not None and (value < 1 or value > 5):
            raise ValueError(
                f"deal review {key} must be between 1 and 5, got {value!r}"
            )
        return value

    @property
    def average(self):
        return (self.rating_primary + self.rating_secondary) / 2

    @property
    def dimension_labels(self):
        return self.DIMENSION_LABELS.get(
            self.reviewee_role, ('Rating', 'Rating')
        )

    def is_revealed(self):
        """True when this review may be shown: explicitly revealed,
        the other side has submitted, or 14 days elapsed since the
        first review for this deal."""
        if self.revealed_at is not None:
            return True
        sibling = DealReview.query.filter_by(deal_id=self.deal_id).filter(
            DealReview.id != self.id
        ).first()
        if sibling is not None:
            return True
        earliest = db.session.query(func.min(DealReview.created_at)).filter_by(
            deal_id=self.deal_id
        ).scalar()
        if earliest is None:
            return False
        if earliest.tzinfo is None:
            earliest = earliest.replace(tzinfo=utc_now().tzinfo)
        return utc_now() >= earliest + timedelta(days=self.REVEAL_DAYS)

    def to_dict(self):
        return {
            'id': self.id,
            'deal_id': self.deal_id,
            'reviewer_id': self.reviewer_id,
            'reviewee_id': self.reviewee_id,
            'reviewee_role': self.reviewee_role,
            'rating_primary': self.rating_primary,
            'rating_secondary': self.rating_secondary,
            'comment': self.comment,
            'revealed': self.is_revealed(),
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


def maybe_reveal_deal_reviews(deal_id):
    """If both sides have now reviewed a deal, mark both reviews
    revealed and return True. Does not commit — the caller commits."""
    reviews = DealReview.query.filter_by(deal_id=deal_id).all()
    if len(reviews) < 2:
        return False
    now = utc_now()
    revealed_any = False
    for review in reviews:
        if review.revealed_at is None:
            review.revealed_at = now
            revealed_any = True
    return revealed_any


def revealed_deal_reviews_for_user(user_id):
    """Deal reviews received by this user that are visible (for the
    trust score and the profile page)."""
    return [r for r in DealReview.query.filter_by(reviewee_id=user_id).all()
            if r.is_revealed()]
