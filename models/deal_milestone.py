"""Deal milestone model (Phase 0: Protected Deals).

Table lands now; routes/UI land in Phase 5. A milestone job holds
ONE payment on the deal and releases it in parts: each milestone is
partially captured as it completes, so the model must carry its own
amount and status — a milestone's release never re-holds money.
"""
from extensions import db
from models import generate_uuid, utc_now


class DealMilestone(db.Model):
    """One payment stage of a milestone deal."""
    __tablename__ = 'deal_milestones'

    VALID_STATUSES = ['pending', 'released', 'refunded']

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    deal_id = db.Column(db.String(36), db.ForeignKey('deals.id'), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending')
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=utc_now)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    def __repr__(self):
        return f'<DealMilestone {self.title} {self.status} {self.amount}>'

    def to_dict(self):
        return {
            'id': self.id,
            'deal_id': self.deal_id,
            'title': self.title,
            'amount': float(self.amount) if self.amount else None,
            'status': self.status,
            'sort_order': self.sort_order,
        }
