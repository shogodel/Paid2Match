"""Sale listing photos (Phase 2: Goods, pickup only).

Revision ID: protected_deals_sale_photos
Revises: protected_deals_orphan_pi
Create Date: 2026-12-08

Adds the deal_photos table: one row per photo on a deal listing
(the photo URL is a public /uploads/posts/... URL saved through
the post-photo upload path — see blueprints/deals/routes.py
_save_deal_photo). Rows are deleted with the deal (the ORM
relationship carries cascade='all, delete-orphan'; the FK has no
DB-level cascade, matching the other deal child tables).
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 'protected_deals_sale_photos'
down_revision = 'protected_deals_orphan_pi'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'deal_photos',
        sa.Column('id', sa.String(36), nullable=False),
        sa.Column('deal_id', sa.String(36), nullable=False),
        sa.Column('photo_url', sa.String(500), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['deal_id'], ['deals.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_deal_photos_deal_id', 'deal_photos', ['deal_id'])


def downgrade():
    op.drop_index('ix_deal_photos_deal_id', table_name='deal_photos')
    op.drop_table('deal_photos')
