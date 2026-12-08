"""Deal payout ledger (Phase 0: Protected Deals).

Mirrors Payout, but tied to a Deal — Payout.match_id is NOT NULL
and (match_id, kind) is unique, so it cannot carry a deal payout.
Kinds: 'seller' (the payee's share of the price), 'referral' (an
attached referral reward), 'group_admin' (the group admin's share
of a group deal). One payout of each kind per deal — except a group
buy, which pays one 'seller' payout per contribution (see
contribution_id), and a milestone job, which pays one 'seller'
payout per milestone (see milestone_id).
"""
from sqlalchemy.orm import validates

from extensions import db
from models import generate_uuid, utc_now
from utils.currency import validate_currency


class DealPayout(db.Model):
    """One payout owed for one completed deal."""
    __tablename__ = 'deal_payouts'

    __table_args__ = (
        # One payout of each kind per deal, enforced per scope
        # with PARTIAL unique indexes — a plain UNIQUE constraint
        # cannot do this: NULLs never collide, so widening the
        # old (deal, kind, contribution) constraint with
        # milestone_id silently stopped enforcing one payout per
        # contribution (milestone_id is NULL on every group-buy
        # row, and vice versa). The three scopes:
        #   * both ids NULL: one payout of each kind per deal
        #     (gigs, sales, deposits, referrals);
        #   * contribution set: one 'seller' payout per
        #     contribution (group buys);
        #   * milestone set: one 'seller' payout per milestone.
        db.Index(
            'uq_deal_payouts_deal_kind',
            'deal_id', 'kind', unique=True,
            sqlite_where=db.text(
                'contribution_id IS NULL AND milestone_id IS NULL'),
            postgresql_where=db.text(
                'contribution_id IS NULL AND milestone_id IS NULL'),
        ),
        db.Index(
            'uq_deal_payouts_deal_kind_contribution',
            'deal_id', 'kind', 'contribution_id', unique=True,
            sqlite_where=db.text('contribution_id IS NOT NULL'),
            postgresql_where=db.text('contribution_id IS NOT NULL'),
        ),
        db.Index(
            'uq_deal_payouts_deal_kind_milestone',
            'deal_id', 'kind', 'milestone_id', unique=True,
            sqlite_where=db.text('milestone_id IS NOT NULL'),
            postgresql_where=db.text('milestone_id IS NOT NULL'),
        ),
    )

    VALID_STATUSES = ['pending', 'processing', 'completed', 'failed']
    VALID_METHODS = ['stripe', 'manual']
    VALID_KINDS = ['seller', 'referral', 'group_admin']

    TRANSITIONS = {
        'pending': {'processing', 'completed', 'failed'},
        'processing': {'completed', 'failed'},
        # A completed payout can still FAIL afterwards: Stripe may
        # report transfer.failed / transfer.reversed after
        # transfer.paid (the money never arrived). The webhook
        # reopens the deal so the payout is retryable instead of
        # stranding it on a terminal deal (see
        # utils.payments._handle_deal_transfer_event).
        'completed': {'failed'},
        'failed': {'pending', 'processing', 'completed'},
    }

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    deal_id = db.Column(db.String(36), db.ForeignKey('deals.id'), nullable=False, index=True)
    recipient_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False, default='seller')
    # Group-buy only: the contribution this payout releases. One
    # 'seller' payout per contribution, all to the organizer.
    # Null on every other kind.
    contribution_id = db.Column(
        db.String(36), db.ForeignKey('deal_contributions.id'),
        nullable=True, index=True)
    # Milestone only: the step this payout releases. One 'seller'
    # payout per milestone, all to the provider — a second step
    # must never reuse the first step's payout row. Null on every
    # other kind.
    milestone_id = db.Column(
        db.String(36), db.ForeignKey('deal_milestones.id'),
        nullable=True, index=True)
    gross_amount = db.Column(db.Numeric(12, 2), nullable=False)
    platform_fee = db.Column(db.Numeric(12, 2), nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    currency = db.Column(db.String(3), nullable=False, default='CAD')
    method = db.Column(db.String(10), nullable=False, default='stripe')
    status = db.Column(db.String(20), nullable=False, default='pending')
    stripe_transfer_id = db.Column(db.String(100), nullable=True, index=True)
    stripe_payout_id = db.Column(db.String(100), nullable=True)
    captured_at = db.Column(db.DateTime, nullable=True)
    manual_reference = db.Column(db.Text, nullable=True)
    manual_paid_at = db.Column(db.DateTime, nullable=True)
    recorded_by_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=True)
    failure_reason = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)
    updated_at = db.Column(db.DateTime, default=utc_now, onupdate=utc_now)

    recipient = db.relationship('User', foreign_keys=[recipient_id])
    recorded_by = db.relationship('User', foreign_keys=[recorded_by_id])
    contribution = db.relationship(
        'DealContribution', foreign_keys=[contribution_id])
    milestone = db.relationship(
        'DealMilestone', foreign_keys=[milestone_id])

    def __repr__(self):
        return f'<DealPayout {self.id} {self.kind} {self.status} {self.amount}>'

    @validates('status')
    def _validate_status(self, key, value):
        if value is not None and value not in self.VALID_STATUSES:
            raise ValueError(
                f"deal payout status must be one of {self.VALID_STATUSES}, got {value!r}"
            )
        return value

    @validates('currency')
    def _validate_currency(self, key, value):
        # Deal.currency is 'CAD' (uppercased by validate_currency);
        # DealPayout stored lowercase 'cad' — normalize to 'CAD' so
        # the two agree.
        return validate_currency(value)

    @validates('kind')
    def _validate_kind(self, key, value):
        if value is not None and value not in self.VALID_KINDS:
            raise ValueError(
                f"deal payout kind must be one of {self.VALID_KINDS}, got {value!r}"
            )
        return value

    def set_status(self, new_status):
        """Move to new_status, enforcing the transition map. Raises
        ValueError on an illegal transition (a bug, not user input)."""
        if new_status not in self.VALID_STATUSES:
            raise ValueError(f"unknown deal payout status {new_status!r}")
        allowed = self.TRANSITIONS.get(self.status or 'pending', set())
        if new_status != self.status and new_status not in allowed:
            raise ValueError(
                f"illegal deal payout transition {self.status!r} -> {new_status!r}"
            )
        self.status = new_status

    def to_dict(self):
        return {
            'id': self.id,
            'deal_id': self.deal_id,
            'recipient_id': self.recipient_id,
            'kind': self.kind,
            'gross_amount': float(self.gross_amount) if self.gross_amount else None,
            'platform_fee': float(self.platform_fee) if self.platform_fee else None,
            'amount': float(self.amount) if self.amount else None,
            'currency': self.currency,
            'method': self.method,
            'status': self.status,
            'stripe_transfer_id': self.stripe_transfer_id,
            'manual_reference': self.manual_reference,
            'failure_reason': self.failure_reason,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }
