"""DealPayout currency: 'cad' -> 'CAD'.

Revision ID: protected_deals_currency
Revises: protected_deals_phase0
Create Date: 2026-12-08

Deal.currency is 'CAD' (uppercased by validate_currency) while
DealPayout stored lowercase 'cad' — normalize the payout rows and
the server default to 'CAD' so the two agree.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'protected_deals_currency'
down_revision = 'protected_deals_phase0'
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "UPDATE deal_payouts SET currency = 'CAD' "
        "WHERE currency = 'cad'"
    )
    with op.batch_alter_table('deal_payouts') as batch_op:
        batch_op.alter_column(
            'currency', server_default='CAD',
            existing_type=sa.String(3), existing_nullable=False,
        )


def downgrade():
    op.execute(
        "UPDATE deal_payouts SET currency = 'cad' "
        "WHERE currency = 'CAD'"
    )
    with op.batch_alter_table('deal_payouts') as batch_op:
        batch_op.alter_column(
            'currency', server_default='cad',
            existing_type=sa.String(3), existing_nullable=False,
        )
