"""Facebook-group invite links + the 80/15/5 payout split (gap 2).

Revision ID: group_invite_links
Revises: tips_paid_communities
Create Date: 2026-12-04

- groups: one row per partner Facebook group — name, facebook_url,
  admin_id (FK users; the admin who earns the 15% share), code
  (unique, the /join/g/<code> invite link), created_at.
- users.referred_by_group_id: the group a user joined through
  (stamped once at OAuth signup). Nullable — every existing user
  keeps NULL (no attribution).
- bounties.group_id: the group the poster joined through (stamped
  at posting). The hire's need carries the group — that is what
  earns the admin's 15% (utils/payments).
- referrals.group_id: the group the referrer joined through
  (tracking only).

No backfill: existing rows have no group, which is exactly the
non-group behavior (referrer 80%, platform 20%).

Batch mode throughout (the repo pattern — see currency_bounty):
SQLite has no ALTER support for constraints, so a plain
op.add_column with an inline FK fails the whole chain; batch mode
keeps this working on SQLite and PostgreSQL alike.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'group_invite_links'
down_revision = 'tips_paid_communities'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'groups',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('facebook_url', sa.String(length=500), nullable=True),
        sa.Column('admin_id', sa.String(length=36), nullable=True),
        sa.Column('code', sa.String(length=16), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['admin_id'], ['users.id'], name='fk_groups_admin_id'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('code'),
    )
    op.create_index('ix_groups_admin_id', 'groups', ['admin_id'], unique=False)
    op.create_index('ix_groups_code', 'groups', ['code'], unique=False)

    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(sa.Column(
            'referred_by_group_id', sa.String(length=36),
            sa.ForeignKey('groups.id', name='fk_users_referred_by_group_id'), nullable=True,
        ))
        batch_op.create_index(
            'ix_users_referred_by_group_id', ['referred_by_group_id'],
            unique=False,
        )

    with op.batch_alter_table('bounties', schema=None) as batch_op:
        batch_op.add_column(sa.Column(
            'group_id', sa.String(length=36),
            sa.ForeignKey('groups.id', name='fk_bounties_group_id'), nullable=True,
        ))
        batch_op.create_index(
            'ix_bounties_group_id', ['group_id'], unique=False,
        )

    with op.batch_alter_table('referrals', schema=None) as batch_op:
        batch_op.add_column(sa.Column(
            'group_id', sa.String(length=36),
            sa.ForeignKey('groups.id', name='fk_referrals_group_id'), nullable=True,
        ))
        batch_op.create_index(
            'ix_referrals_group_id', ['group_id'], unique=False,
        )


def downgrade():
    with op.batch_alter_table('referrals', schema=None) as batch_op:
        batch_op.drop_index('ix_referrals_group_id')
        batch_op.drop_column('group_id')

    with op.batch_alter_table('bounties', schema=None) as batch_op:
        batch_op.drop_index('ix_bounties_group_id')
        batch_op.drop_column('group_id')

    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_index('ix_users_referred_by_group_id')
        batch_op.drop_column('referred_by_group_id')

    op.drop_index('ix_groups_code', table_name='groups')
    op.drop_index('ix_groups_admin_id', table_name='groups')
    op.drop_table('groups')
