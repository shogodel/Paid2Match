"""Deal dispute model (Phase 0: Protected Deals).

Mirrors Dispute, but tied to a Deal — Dispute.match_id is NOT NULL,
so it cannot carry a deal dispute. The arbiter is the group admin
for group deals, otherwise a platform admin (see utils/deals
resolve_dispute).
"""
from extensions import db
from models import generate_uuid, utc_now


class DealDispute(db.Model):
    """Dispute raised for a deal."""
    __tablename__ = 'deal_disputes'

    VALID_STATUSES = ['open', 'under_review', 'resolved', 'closed']
    VALID_OUTCOMES = ['upheld', 'dismissed']

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    deal_id = db.Column(db.String(36), db.ForeignKey('deals.id'), nullable=False, index=True)
    raised_by_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=False, index=True)
    # Group-buy only: the contribution this dispute freezes. A
    # dispute on a group buy is per-participant — an upheld
    # dispute refunds ONLY this contribution, the others still
    # release — so the dispute must name its share. Null on every
    # other kind, where the dispute is deal-wide.
    contribution_id = db.Column(
        db.String(36), db.ForeignKey('deal_contributions.id'),
        nullable=True, index=True)
    reason = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default='open')
    # The deal's status when the dispute was opened ('active' or
    # 'awaiting_confirmation'): a dismissed dispute restores it
    # instead of jumping straight to awaiting_confirmation — a
    # dispute opened pre-handoff must return the deal to 'active'
    # with its confirmations untouched, not start a fresh 48h
    # auto-release clock on a handoff that never happened.
    pre_dispute_status = db.Column(db.String(20), nullable=True)
    # The deal's auto_release_at when the dispute was opened: a
    # dismissed dispute on a buyer-no-show deal restores this
    # deadline instead of minting a fresh 48h — repeat disputes
    # would otherwise stall the payout forever (see
    # utils/deals.resolve_dispute). Null when the deal had no
    # clock running (a dispute opened from 'active').
    pre_dispute_auto_release_at = db.Column(db.DateTime, nullable=True)
    resolution = db.Column(db.Text, nullable=True)
    outcome = db.Column(db.String(20), nullable=True)
    resolved_by_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)
    resolved_at = db.Column(db.DateTime, nullable=True)

    raised_by = db.relationship('User', foreign_keys=[raised_by_id])
    resolved_by = db.relationship('User', foreign_keys=[resolved_by_id])
    contribution = db.relationship(
        'DealContribution', foreign_keys=[contribution_id])

    def __repr__(self):
        return f'<DealDispute {self.id}>'

    @property
    def is_open(self):
        return self.status in ('open', 'under_review')

    def to_dict(self):
        return {
            'id': self.id,
            'deal_id': self.deal_id,
            'raised_by_id': self.raised_by_id,
            'reason': self.reason,
            'status': self.status,
            'pre_dispute_status': self.pre_dispute_status,
            'resolution': self.resolution,
            'outcome': self.outcome,
            'resolved_by_id': self.resolved_by_id,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'resolved_at': self.resolved_at.isoformat() if self.resolved_at else None,
        }
