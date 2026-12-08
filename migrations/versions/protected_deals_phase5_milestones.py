"""Phase 5: milestone jobs.

Revision ID: protected_deals_phase5_milestones
Revises: protected_deals_phase4_group_buy
Create Date: 2026-12-08

* deal_milestones.auto_release_at — the step's own 3-day
  auto-release deadline (set when the provider marks the step
  done; the sweep finds overdue steps by it).
* deal_payouts.milestone_id — a milestone job pays one 'seller'
  payout PER MILESTONE to the provider, so the payout names its
  step (null on every other kind). The uniqueness becomes three
  PARTIAL unique indexes instead of one widened constraint: a
  plain UNIQUE on (deal_id, kind, contribution_id, milestone_id)
  cannot enforce this — NULLs never collide, so it would stop
  enforcing one payout per contribution (milestone_id is NULL on
  every group-buy row) and one per kind for plain deals. The
  indexes enforce one-per-kind when both ids are NULL, one per
  contribution when contribution_id is set, and one per milestone
  when milestone_id is set.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'protected_deals_phase5_milestones'
down_revision = 'protected_deals_phase4_group_buy'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('deal_milestones') as batch_op:
        batch_op.add_column(
            sa.Column('auto_release_at', sa.DateTime(), nullable=True)
        )
    with op.batch_alter_table('deal_payouts') as batch_op:
        batch_op.add_column(
            sa.Column('milestone_id', sa.String(36), nullable=True)
        )
        batch_op.create_foreign_key(
            'fk_deal_payouts_milestone_id',
            'deal_milestones', ['milestone_id'], ['id'],
        )
        batch_op.drop_constraint(
            'uq_deal_payouts_deal_kind_contribution', type_='unique')
        batch_op.create_index(
            'uq_deal_payouts_deal_kind',
            ['deal_id', 'kind'], unique=True,
            sqlite_where=sa.text(
                'contribution_id IS NULL AND milestone_id IS NULL'),
            postgresql_where=sa.text(
                'contribution_id IS NULL AND milestone_id IS NULL'),
        )
        batch_op.create_index(
            'uq_deal_payouts_deal_kind_contribution',
            ['deal_id', 'kind', 'contribution_id'], unique=True,
            sqlite_where=sa.text('contribution_id IS NOT NULL'),
            postgresql_where=sa.text('contribution_id IS NOT NULL'),
        )
        batch_op.create_index(
            'uq_deal_payouts_deal_kind_milestone',
            ['deal_id', 'kind', 'milestone_id'], unique=True,
            sqlite_where=sa.text('milestone_id IS NOT NULL'),
            postgresql_where=sa.text('milestone_id IS NOT NULL'),
        )


def downgrade():
    with op.batch_alter_table('deal_payouts') as batch_op:
        batch_op.drop_index('uq_deal_payouts_deal_kind_milestone')
        batch_op.drop_index('uq_deal_payouts_deal_kind_contribution')
        batch_op.drop_index('uq_deal_payouts_deal_kind')
        batch_op.drop_constraint(
            'fk_deal_payouts_milestone_id', type_='foreignkey')
        batch_op.drop_column('milestone_id')
        batch_op.create_unique_constraint(
            'uq_deal_payouts_deal_kind_contribution',
            ['deal_id', 'kind', 'contribution_id'],
        )
    with op.batch_alter_table('deal_milestones') as batch_op:
        batch_op.drop_column('auto_release_at')
