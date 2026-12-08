"""Phase 0 Protected Deals foundation.

Revision ID: protected_deals_phase0
Revises: group_referrer_share
Create Date: 2026-12-07

- deals: the Deal model (8 kinds, draft/held/active/
  awaiting_confirmation/completed/disputed/refunded/cancelled,
  escrow via stripe_payment_intent, locked referrer share).
- deal_disputes, deal_reviews, deal_payouts, deal_milestones,
  deal_contributions: the deal-side mirrors of Dispute / Review /
  Payout, plus the Phase 5 milestone table and the Phase 4/6
  contribution table (both land now, routes later).
- messages.deal_id: nullable FK for deal threads.
- users.digest_unsubscribed: weekly-digest opt-out flag, set via
  the tokenized unsubscribe link (default False — everyone is in
  until they opt out).

Batch mode throughout (the repo pattern — see group_invite_links).
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'protected_deals_phase0'
down_revision = 'group_referrer_share'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'deals',
        sa.Column('id', sa.String(36), nullable=False),
        sa.Column('kind', sa.String(20), nullable=False),
        sa.Column('title', sa.String(200), nullable=False),
        sa.Column('slug', sa.String(120), nullable=False),
        sa.Column('shortcode', sa.String(6), nullable=False),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('category', sa.String(30), nullable=True),
        sa.Column('price', sa.Numeric(12, 2), nullable=True),
        sa.Column('currency', sa.String(3), nullable=False, server_default='cad'),
        sa.Column('transaction_fee', sa.Numeric(12, 2), nullable=True),
        sa.Column('poster_id', sa.String(36), nullable=False),
        sa.Column('fulfiller_id', sa.String(36), nullable=True),
        sa.Column('referrer_id', sa.String(36), nullable=True),
        sa.Column('group_id', sa.String(36), nullable=True),
        sa.Column('referrer_share_pct', sa.Integer(), nullable=True),
        sa.Column('payer_is_poster', sa.Boolean(), nullable=False, server_default='1'),
        sa.Column('location', sa.String(200), nullable=True),
        sa.Column('pickup_location', sa.String(200), nullable=True),
        sa.Column('event_date', sa.DateTime(), nullable=True),
        sa.Column('deadline', sa.DateTime(), nullable=True),
        sa.Column('goal_amount', sa.Numeric(12, 2), nullable=True),
        sa.Column('amount_raised', sa.Numeric(12, 2), nullable=False, server_default='0'),
        sa.Column('referral_reward', sa.Numeric(12, 2), nullable=True),
        sa.Column('stripe_payment_intent', sa.String(100), nullable=True),
        sa.Column('status', sa.String(20), nullable=False, server_default='draft'),
        sa.Column('payment_status', sa.String(20), nullable=False, server_default='unsecured'),
        sa.Column('auto_release_at', sa.DateTime(), nullable=True),
        sa.Column('buyer_confirmed', sa.Boolean(), nullable=False, server_default='0'),
        sa.Column('seller_confirmed', sa.Boolean(), nullable=False, server_default='0'),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['poster_id'], ['users.id']),
        sa.ForeignKeyConstraint(['fulfiller_id'], ['users.id']),
        sa.ForeignKeyConstraint(['referrer_id'], ['users.id']),
        sa.ForeignKeyConstraint(['group_id'], ['groups.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('shortcode'),
    )
    op.create_index('ix_deals_created_at', 'deals', ['created_at'])
    op.create_index('ix_deals_kind', 'deals', ['kind'])
    op.create_index('ix_deals_slug', 'deals', ['slug'])
    op.create_index('ix_deals_shortcode', 'deals', ['shortcode'])
    op.create_index('ix_deals_poster_id', 'deals', ['poster_id'])
    op.create_index('ix_deals_fulfiller_id', 'deals', ['fulfiller_id'])
    op.create_index('ix_deals_referrer_id', 'deals', ['referrer_id'])
    op.create_index('ix_deals_group_id', 'deals', ['group_id'])

    op.create_table(
        'deal_disputes',
        sa.Column('id', sa.String(36), nullable=False),
        sa.Column('deal_id', sa.String(36), nullable=False),
        sa.Column('raised_by_id', sa.String(36), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('status', sa.String(20), nullable=False, server_default='open'),
        sa.Column('resolution', sa.Text(), nullable=True),
        sa.Column('outcome', sa.String(20), nullable=True),
        sa.Column('resolved_by_id', sa.String(36), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('resolved_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['deal_id'], ['deals.id']),
        sa.ForeignKeyConstraint(['raised_by_id'], ['users.id']),
        sa.ForeignKeyConstraint(['resolved_by_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_deal_disputes_deal_id', 'deal_disputes', ['deal_id'])
    op.create_index('ix_deal_disputes_raised_by_id', 'deal_disputes', ['raised_by_id'])

    op.create_table(
        'deal_reviews',
        sa.Column('id', sa.String(36), nullable=False),
        sa.Column('deal_id', sa.String(36), nullable=False),
        sa.Column('reviewer_id', sa.String(36), nullable=False),
        sa.Column('reviewee_id', sa.String(36), nullable=False),
        sa.Column('reviewee_role', sa.String(10), nullable=False),
        sa.Column('rating_primary', sa.Integer(), nullable=False),
        sa.Column('rating_secondary', sa.Integer(), nullable=False),
        sa.Column('comment', sa.Text(), nullable=True),
        sa.Column('revealed_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['deal_id'], ['deals.id']),
        sa.ForeignKeyConstraint(['reviewer_id'], ['users.id']),
        sa.ForeignKeyConstraint(['reviewee_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('deal_id', 'reviewer_id', name='uq_deal_review_deal_reviewer'),
    )
    op.create_index('ix_deal_reviews_deal_id', 'deal_reviews', ['deal_id'])
    op.create_index('ix_deal_reviews_reviewer_id', 'deal_reviews', ['reviewer_id'])
    op.create_index('ix_deal_reviews_reviewee_id', 'deal_reviews', ['reviewee_id'])

    op.create_table(
        'deal_payouts',
        sa.Column('id', sa.String(36), nullable=False),
        sa.Column('deal_id', sa.String(36), nullable=False),
        sa.Column('recipient_id', sa.String(36), nullable=False),
        sa.Column('kind', sa.String(20), nullable=False, server_default='seller'),
        sa.Column('gross_amount', sa.Numeric(12, 2), nullable=False),
        sa.Column('platform_fee', sa.Numeric(12, 2), nullable=False),
        sa.Column('amount', sa.Numeric(12, 2), nullable=False),
        sa.Column('currency', sa.String(3), nullable=False, server_default='cad'),
        sa.Column('method', sa.String(10), nullable=False, server_default='stripe'),
        sa.Column('status', sa.String(20), nullable=False, server_default='pending'),
        sa.Column('stripe_transfer_id', sa.String(100), nullable=True),
        sa.Column('stripe_payout_id', sa.String(100), nullable=True),
        sa.Column('captured_at', sa.DateTime(), nullable=True),
        sa.Column('manual_reference', sa.Text(), nullable=True),
        sa.Column('manual_paid_at', sa.DateTime(), nullable=True),
        sa.Column('recorded_by_id', sa.String(36), nullable=True),
        sa.Column('failure_reason', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['deal_id'], ['deals.id']),
        sa.ForeignKeyConstraint(['recipient_id'], ['users.id']),
        sa.ForeignKeyConstraint(['recorded_by_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('deal_id', 'kind', name='uq_deal_payouts_deal_kind'),
    )
    op.create_index('ix_deal_payouts_deal_id', 'deal_payouts', ['deal_id'])
    op.create_index('ix_deal_payouts_recipient_id', 'deal_payouts', ['recipient_id'])
    op.create_index('ix_deal_payouts_stripe_transfer_id', 'deal_payouts', ['stripe_transfer_id'])

    op.create_table(
        'deal_milestones',
        sa.Column('id', sa.String(36), nullable=False),
        sa.Column('deal_id', sa.String(36), nullable=False),
        sa.Column('title', sa.String(200), nullable=False),
        sa.Column('amount', sa.Numeric(12, 2), nullable=False),
        sa.Column('status', sa.String(20), nullable=False, server_default='pending'),
        sa.Column('sort_order', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['deal_id'], ['deals.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_deal_milestones_deal_id', 'deal_milestones', ['deal_id'])

    op.create_table(
        'deal_contributions',
        sa.Column('id', sa.String(36), nullable=False),
        sa.Column('deal_id', sa.String(36), nullable=False),
        sa.Column('contributor_id', sa.String(36), nullable=False),
        sa.Column('amount', sa.Numeric(12, 2), nullable=False),
        sa.Column('stripe_payment_intent', sa.String(100), nullable=True),
        sa.Column('status', sa.String(20), nullable=False, server_default='pending'),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['deal_id'], ['deals.id']),
        sa.ForeignKeyConstraint(['contributor_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_deal_contributions_deal_id', 'deal_contributions', ['deal_id'])
    op.create_index('ix_deal_contributions_contributor_id', 'deal_contributions', ['contributor_id'])

    with op.batch_alter_table('messages', schema=None) as batch_op:
        batch_op.add_column(sa.Column('deal_id', sa.String(36), nullable=True))
        batch_op.create_foreign_key(
            'fk_messages_deal_id', 'deals', ['deal_id'], ['id'])
        batch_op.create_index('ix_messages_deal_id', ['deal_id'])

    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column(
            'digest_unsubscribed', sa.Boolean(), nullable=False,
            server_default='0',
        ))


def downgrade():
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_column('digest_unsubscribed')

    with op.batch_alter_table('messages', schema=None) as batch_op:
        batch_op.drop_index('ix_messages_deal_id')
        batch_op.drop_constraint('fk_messages_deal_id', type_='foreignkey')
        batch_op.drop_column('deal_id')

    op.drop_table('deal_contributions')
    op.drop_table('deal_milestones')
    op.drop_table('deal_payouts')
    op.drop_table('deal_reviews')
    op.drop_table('deal_disputes')
    op.drop_table('deals')
