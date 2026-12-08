"""Phase 3b: deposit fixes (audit follow-up).

Revision ID: protected_deals_phase3b_deposit_fixes
Revises: protected_deals_phase3_deposits
Create Date: 2026-12-08

* deals.buyer_no_show — the Phase 3 migration added the column
  nullable with no server default while the model declares
  nullable=False, default=False, so pre-existing rows read NULL
  on Postgres. Backfill NULLs to false, then set server_default
  'false' + nullable=False to match the model. (No live rows
  exist yet, so the backfill is a no-op in practice.)
* deal_disputes.pre_dispute_auto_release_at — the auto-release
  deadline running when the dispute was opened. A dismissed
  dispute on a buyer-no-show deal restores this deadline instead
  of minting a fresh 48h; without it, repeat disputes could stall
  the payout forever (see utils/deals.resolve_dispute).
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'protected_deals_phase3b_deposit_fixes'
down_revision = 'protected_deals_phase3_deposits'
branch_labels = None
depends_on = None


def upgrade():
    # Backfill first: the column is nullable until this migration,
    # so any row written before it reads NULL.
    op.execute(sa.text(
        "UPDATE deals SET buyer_no_show = false "
        "WHERE buyer_no_show IS NULL"
    ))
    with op.batch_alter_table('deals') as batch_op:
        batch_op.alter_column(
            'buyer_no_show', server_default='false',
            existing_type=sa.Boolean(), nullable=False,
        )
    with op.batch_alter_table('deal_disputes') as batch_op:
        batch_op.add_column(
            sa.Column(
                'pre_dispute_auto_release_at', sa.DateTime(),
                nullable=True)
        )


def downgrade():
    with op.batch_alter_table('deal_disputes') as batch_op:
        batch_op.drop_column('pre_dispute_auto_release_at')
    with op.batch_alter_table('deals') as batch_op:
        batch_op.alter_column(
            'buyer_no_show', server_default=None,
            existing_type=sa.Boolean(), nullable=True,
        )
