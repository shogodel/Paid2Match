"""DealPhoto model (Phase 2: Goods, pickup only).

One photo on a sale listing. Photos reuse the post-photo upload
path (same storage folder, same serving route, same extension
check — see blueprints/deals/routes.py _save_deal_photo): the
stored value is the public /uploads/posts/... URL, exactly like
Post.photo_url. A listing needs at least one photo (enforced in
the post form); rows are deleted with the deal.
"""
from extensions import db
from models import generate_uuid, utc_now


class DealPhoto(db.Model):
    """One photo on a deal listing."""
    __tablename__ = 'deal_photos'

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    deal_id = db.Column(db.String(36), db.ForeignKey('deals.id'),
                        nullable=False, index=True)
    photo_url = db.Column(db.String(500), nullable=False)
    # Upload order within the listing (0-based): the board card is
    # photos[0]. created_at alone cannot order photos — same-loop
    # saves can share a timestamp.
    position = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now)

    def __repr__(self):
        return f'<DealPhoto {self.deal_id} {self.photo_url}>'
