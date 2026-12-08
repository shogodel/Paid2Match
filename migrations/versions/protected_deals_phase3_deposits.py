"""Phase 3: deposits & bookings.

Revision ID: protected_deals_phase3_deposits
Revises: protected_deals_phase2_fixes
Create Date: 2026-12-08

* deals.event_time — the booking time for a deposit (HH:MM,
  optional; the booking date lives in event_date). A typed Time
  column: the post form carries a TimeField.
* deals.buyer_no_show — the provider marked the service done and
  said the buyer didn't show up. The 48h auto-release clock runs
  from that mark; a buyer dispute inside the window freezes the
  money for the arbiter.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'protected_deals_phase3_deposits'
down_revision = 'protected_deals_phase2_fixes'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('deals') as batch_op:
        batch_op.add_column(
            sa.Column('event_time', sa.Time(), nullable=True)
        )
        batch_op.add_column(
            sa.Column('buyer_no_show', sa.Boolean(), nullable=True)
        )


def downgrade():
    with op.batch_alter_table('deals') as batch_op:
        batch_op.drop_column('buyer_no_show')
        batch_op.drop_column('event_time')
