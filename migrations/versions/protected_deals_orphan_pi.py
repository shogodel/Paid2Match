"""Orphaned deal PaymentIntent record.

Revision ID: protected_deals_orphan_pi
Revises: protected_deals_currency
Create Date: 2026-12-08

Adds deals.orphaned_payment_intent: when a late/duplicate deal
checkout lands and its authorization cannot be cancelled (Stripe
unreachable), the PaymentIntent id is recorded on the deal itself
(see utils.deals._record_orphaned_payment_intent) so an admin can
find every orphaned hold with
Deal.query.filter(Deal.orphaned_payment_intent.isnot(None)).
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'protected_deals_orphan_pi'
down_revision = 'protected_deals_currency'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('deals') as batch_op:
        batch_op.add_column(
            sa.Column('orphaned_payment_intent', sa.String(100),
                      nullable=True)
        )


def downgrade():
    with op.batch_alter_table('deals') as batch_op:
        batch_op.drop_column('orphaned_payment_intent')
