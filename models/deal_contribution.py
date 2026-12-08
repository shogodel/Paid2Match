"""Deal contribution model (Phase 0: Protected Deals).

Table lands now; used by group buys, events and collections in
Phases 4/6. One contribution is one person's share of a pooled
deal, held (manual capture) until the deal completes, then released
to the poster — or refunded if the deal is cancelled.
"""
from extensions import db
from models import generate_uuid, utc_now


class DealContribution(db.Model):
    """One person's contribution to a pooled deal."""
    __tablename__ = 'deal_contributions'

    VALID_STATUSES = ['pending', 'held', 'released', 'refunded', 'cancelled']

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    deal_id = db.Column(db.String(36), db.ForeignKey('deals.id'), nullable=False, index=True)
    contributor_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    # The 3% transaction fee collected on top of the share at
    # Checkout (the participant pays share + 3%; the share alone
    # is captured at release — see utils/deals
    # contribution_checkout_total). Recorded so a refund returns
    # exactly share + fee, and the fee stays auditable per share.
    transaction_fee = db.Column(db.Numeric(12, 2), nullable=True)
    stripe_payment_intent = db.Column(db.String(100), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='pending')
    created_at = db.Column(db.DateTime, default=utc_now)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    contributor = db.relationship('User', foreign_keys=[contributor_id])

    def __repr__(self):
        return f'<DealContribution {self.id} {self.status} {self.amount}>'

    def to_dict(self):
        return {
            'id': self.id,
            'deal_id': self.deal_id,
            'contributor_id': self.contributor_id,
            'amount': float(self.amount) if self.amount else None,
            'transaction_fee': (
                float(self.transaction_fee)
                if self.transaction_fee else None),
            'status': self.status,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }
