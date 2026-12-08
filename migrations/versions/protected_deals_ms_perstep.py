"""Milestone redesign: one hold per step.

Revision ID: protected_deals_ms_perstep
Revises: protected_deals_phase5_milestones
Create Date: 2026-12-08

* deal_milestones.payment_intent_id — the step's OWN
  manual-capture hold (one PaymentIntent per step). The Phase 5
  design held ONE full-price PaymentIntent on the deal and
  partial-captured it per step, which cannot work with real
  Stripe: a partial capture succeeds the PI and auto-releases
  the remainder, so steps 2+ could never be paid (Phase 5 audit
  M1, FATAL). Each step now funds its own hold when it becomes
  current; the hold is captured when the step releases; steps
  never started are never charged. The deal-level
  stripe_payment_intent is never used for milestone holds.

Revision id kept short (27 chars): alembic_version.version_num
is varchar(32) on the live Postgres (see the Phase 3b 35-char
blocker in the progress log).
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'protected_deals_ms_perstep'
down_revision = 'protected_deals_phase5_milestones'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('deal_milestones') as batch_op:
        batch_op.add_column(
            sa.Column('payment_intent_id', sa.String(100), nullable=True)
        )


def downgrade():
    with op.batch_alter_table('deal_milestones') as batch_op:
        batch_op.drop_column('payment_intent_id')
