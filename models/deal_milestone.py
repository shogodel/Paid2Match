"""Deal milestone model (Phase 0: Protected Deals).

Table lands now; routes/UI land in Phase 5. REDESIGN (one hold
per step, 2026-12-08): each step gets its OWN manual-capture
hold (PaymentIntent) when it becomes current — the old design's
single full-price hold could never pay steps 2+ in real Stripe
(a partial capture succeeds the PI and auto-releases the
remainder). The step's PI lives here, on the milestone row
(payment_intent_id), never on the deal row.

Step statuses: a step is 'pending' while it waits its turn;
'awaiting_funding' while it is current and the poster still has
to fund it (its hold does not exist yet); 'pending' again once
funded (the hold is secured and the provider can mark it done);
'awaiting_confirmation' while the poster has 3 days to confirm
(or dispute) it; 'released' once its share is paid out;
'refunded' when an upheld dispute refunds the remaining hold;
and 'cancelled' when the job is cancelled or its hold dies
before the step pays. auto_release_at is the step's own 3-day
deadline — the sweep finds overdue steps by it (the deal itself
stays 'active' while steps remain, so the deal-level clock never
runs for milestone jobs).
"""
from extensions import db
from models import generate_uuid, utc_now


class DealMilestone(db.Model):
    """One payment stage of a milestone deal."""
    __tablename__ = 'deal_milestones'

    VALID_STATUSES = [
        'pending', 'awaiting_funding', 'awaiting_confirmation',
        'released', 'refunded', 'cancelled',
    ]

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    deal_id = db.Column(db.String(36), db.ForeignKey('deals.id'), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='pending')
    sort_order = db.Column(db.Integer, nullable=False, default=0)
    # The step's own auto-release deadline: set when the provider
    # marks the step done (now + 3 days, the gig default). The
    # sweep releases the step when this passes with the poster
    # silent and no open dispute on the deal. Null until marked.
    auto_release_at = db.Column(db.DateTime, nullable=True)
    # The step's OWN manual-capture hold (one hold per step):
    # the PaymentIntent the poster funded for this step alone.
    # Null until the poster funds the step; cleared again when
    # the hold dies (expiry / uncapturable capture) and the step
    # returns to awaiting_funding for a fresh hold. The deal-level
    # stripe_payment_intent is NEVER used for milestone holds.
    payment_intent_id = db.Column(db.String(100), nullable=True)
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
            'auto_release_at': (
                self.auto_release_at.isoformat()
                if self.auto_release_at else None),
        }
