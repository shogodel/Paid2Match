"""Phase 4: group buys.

Revision ID: protected_deals_phase4_group_buy
Revises: protected_deals_phase3b_deposit_fixes
Create Date: 2026-12-08

* deals.max_participants — the optional cap on a group buy
  (null = unlimited). No minimum, no join deadline in Phase 4.
* deal_contributions.transaction_fee — the 3% transaction fee
  collected on top of a participant's share at Checkout, so a
  refund returns exactly share + fee.
* deal_disputes.contribution_id — a group-buy dispute is
  per-participant, so the dispute names the contribution it
  freezes (null on every other kind, where disputes are
  deal-wide).
* deal_payouts.contribution_id — a group buy pays one 'seller'
  payout per contribution to the organizer, so the uniqueness
  moves from (deal_id, kind) to (deal_id, kind,
  contribution_id). contribution_id is NULL on every other kind
  and NULLs never collide, so the old one-per-kind rule is
  unchanged there.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'protected_deals_phase4_group_buy'
down_revision = 'protected_deals_phase3b_deposit_fixes'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('deals') as batch_op:
        batch_op.add_column(
            sa.Column('max_participants', sa.Integer(), nullable=True)
        )
    with op.batch_alter_table('deal_contributions') as batch_op:
        batch_op.add_column(
            sa.Column(
                'transaction_fee', sa.Numeric(12, 2), nullable=True)
        )
    with op.batch_alter_table('deal_disputes') as batch_op:
        batch_op.add_column(
            sa.Column('contribution_id', sa.String(36), nullable=True)
        )
        batch_op.create_foreign_key(
            'fk_deal_disputes_contribution_id',
            'deal_contributions', ['contribution_id'], ['id'],
        )
    with op.batch_alter_table('deal_payouts') as batch_op:
        batch_op.add_column(
            sa.Column('contribution_id', sa.String(36), nullable=True)
        )
        batch_op.create_foreign_key(
            'fk_deal_payouts_contribution_id',
            'deal_contributions', ['contribution_id'], ['id'],
        )
        batch_op.drop_constraint(
            'uq_deal_payouts_deal_kind', type_='unique')
        batch_op.create_unique_constraint(
            'uq_deal_payouts_deal_kind_contribution',
            ['deal_id', 'kind', 'contribution_id'],
        )


def downgrade():
    with op.batch_alter_table('deal_payouts') as batch_op:
        batch_op.drop_constraint(
            'uq_deal_payouts_deal_kind_contribution', type_='unique')
        batch_op.create_unique_constraint(
            'uq_deal_payouts_deal_kind', ['deal_id', 'kind'],
        )
        batch_op.drop_constraint(
            'fk_deal_payouts_contribution_id', type_='foreignkey')
        batch_op.drop_column('contribution_id')
    with op.batch_alter_table('deal_disputes') as batch_op:
        batch_op.drop_constraint(
            'fk_deal_disputes_contribution_id', type_='foreignkey')
        batch_op.drop_column('contribution_id')
    with op.batch_alter_table('deal_contributions') as batch_op:
        batch_op.drop_column('transaction_fee')
    with op.batch_alter_table('deals') as batch_op:
        batch_op.drop_column('max_participants')
