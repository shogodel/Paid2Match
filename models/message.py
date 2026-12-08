"""Message model."""
from extensions import db
from models import generate_uuid, utc_now

# Longest message body accepted on any send path (thread, compose,
# legacy reply, referral thread). No cap existed: a multi-megabyte
# POST was stored verbatim. 5000 chars is generous for a DM — the
# app's other user-text caps are 1000–2000 (pitch message, bio).
MAX_MESSAGE_LENGTH = 5000


class Message(db.Model):
    """Messaging between users."""
    __tablename__ = 'messages'

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    sender_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=False, index=True)
    recipient_id = db.Column(db.String(36), db.ForeignKey('users.id'), nullable=False, index=True)
    bounty_id = db.Column(db.String(36), db.ForeignKey('bounties.id'), nullable=True, index=True)
    pitch_id = db.Column(db.String(36), db.ForeignKey('pitches.id'), nullable=True, index=True)
    # Phase 0 Protected Deals: the deal this message belongs to
    # (deal threads live on the deal detail page).
    deal_id = db.Column(db.String(36), db.ForeignKey('deals.id'), nullable=True, index=True)
    content = db.Column(db.Text, nullable=False)
    is_read = db.Column(db.Boolean, default=False)
    read_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=utc_now, index=True)

    def __repr__(self):
        return f'<Message {self.id}>'

    def to_dict(self):
        return {
            'id': self.id,
            'sender_id': self.sender_id,
            'recipient_id': self.recipient_id,
            'bounty_id': self.bounty_id,
            'pitch_id': self.pitch_id,
            'deal_id': self.deal_id,
            'content': self.content,
            'is_read': self.is_read,
            'read_at': self.read_at.isoformat() if self.read_at else None,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }