"""Phase 2 fix round: dispute status restore + photo ordering.

Revision ID: protected_deals_phase2_fixes
Revises: protected_deals_sale_photos
Create Date: 2026-12-08

* deal_disputes.pre_dispute_status — the deal's status when the
  dispute was opened ('active' or 'awaiting_confirmation'), so a
  dismissed dispute restores it instead of jumping straight to
  awaiting_confirmation with a fresh 48h auto-release clock.
* deal_photos.position — the photo's upload order within the
  listing, so the board card (photos[0]) is deterministic;
  ordering by created_at alone ties when same-loop saves share a
  timestamp.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'protected_deals_phase2_fixes'
down_revision = 'protected_deals_sale_photos'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('deal_disputes') as batch_op:
        batch_op.add_column(
            sa.Column('pre_dispute_status', sa.String(20),
                      nullable=True)
        )
    with op.batch_alter_table('deal_photos') as batch_op:
        batch_op.add_column(
            sa.Column('position', sa.Integer(), nullable=True)
        )


def downgrade():
    with op.batch_alter_table('deal_photos') as batch_op:
        batch_op.drop_column('position')
    with op.batch_alter_table('deal_disputes') as batch_op:
        batch_op.drop_column('pre_dispute_status')
