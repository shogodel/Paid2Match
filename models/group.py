"""Facebook-group invite links (gap 2): one trackable link per group.

A Group is a Facebook group whose admin partnered with Paid2Match.
The founder creates the link (admin panel); members join through
/join/g/<code>; the code stamps the new user (User.referred_by_group_id)
and carries onto the needs they post (Bounty.group_id) — the hire's
need is what earns the admin's 15% (see utils/payments). A dedicated
Space per group is phase 2 and is deliberately NOT part of this model.
"""
from extensions import db
from models import generate_uuid, utc_now
from utils.slugs import unique_shortcode


def generate_group_code():
    """A unique invite code for a group link (6 chars, [a-z0-9] —
    the same space as bounty shortcodes, collision-checked)."""
    def _taken(code):
        return Group.query.filter_by(code=code).first() is not None

    return unique_shortcode(_taken)


class Group(db.Model):
    """One partner Facebook group."""
    __tablename__ = 'groups'

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    # The Facebook group's name, as the founder entered it.
    name = db.Column(db.String(200), nullable=False)
    # The group's facebook.com/groups/... URL (may be empty for a
    # private group whose link the founder does not have).
    facebook_url = db.Column(db.String(500), nullable=True)
    # The group admin who earns the 15% share on hires from this
    # group's needs. Must be a Paid2Match user (they connect their
    # bank through Stripe Connect like any referrer).
    admin_id = db.Column(db.String(36), db.ForeignKey('users.id', name='fk_groups_admin_id'), nullable=True, index=True)
    # The invite code in /join/g/<code>. Unique, lowercase [a-z0-9].
    code = db.Column(db.String(16), nullable=False, unique=True, index=True)
    created_at = db.Column(db.DateTime, default=utc_now)

    admin = db.relationship('User', foreign_keys=[admin_id])
    members = db.relationship(
        'User', backref='referred_by_group',
        foreign_keys='User.referred_by_group_id', lazy='dynamic')
    bounties = db.relationship(
        'Bounty', backref='group',
        foreign_keys='Bounty.group_id', lazy='dynamic')

    def __repr__(self):
        return f'<Group {self.name} {self.code}>'

    @property
    def invite_url(self):
        """The shareable invite link (needs a request context)."""
        from flask import url_for
        return url_for('groups.join', code=self.code, _external=True)
