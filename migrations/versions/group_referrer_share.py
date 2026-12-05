"""Group admins set their own referrer/admin split (Remus, 2026-12-05).

Revision ID: group_referrer_share
Revises: group_invite_links
Create Date: 2026-12-05

- groups.referrer_share_pct: the referrer's share OF THE POST-FEE
  BASE (the reward minus Stripe's fee) for hires from this group's
  needs, in whole percents, 0-95. The admin's share is 95 minus
  this number; Paid2Match always keeps 5% of the base (0% for a
  founding referrer, whose 5 points go to the referrer instead —
  the founding headline $82.28/$14.52/$0.00 on $100 is unchanged).
  Default 80 (the old fixed 80/15 deal) for every existing and new
  group. The admin sets it on their group's settings page; the
  founder's panel shows it.
- bounties.referrer_share_pct: the rate LOCKED IN when the need was
  posted, copied from the group's setting at posting time. The
  payout split for a hire reads this locked value, never the
  group's live setting — an admin cannot change the split
  mid-hire. NULL for non-group needs and for rows posted before
  this change (readers fall back to the group's live setting,
  then 80). Live needs = 0, so no backfill problem.

Batch mode throughout (the repo pattern — see group_invite_links).
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'group_referrer_share'
down_revision = 'group_invite_links'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('groups', schema=None) as batch_op:
        batch_op.add_column(sa.Column(
            'referrer_share_pct', sa.Integer(),
            server_default='80', nullable=False,
        ))

    with op.batch_alter_table('bounties', schema=None) as batch_op:
        batch_op.add_column(sa.Column(
            'referrer_share_pct', sa.Integer(), nullable=True,
        ))


def downgrade():
    with op.batch_alter_table('bounties', schema=None) as batch_op:
        batch_op.drop_column('referrer_share_pct')

    with op.batch_alter_table('groups', schema=None) as batch_op:
        batch_op.drop_column('referrer_share_pct')
