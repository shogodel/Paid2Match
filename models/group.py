"""Facebook-group invite links (gap 2): one trackable link per group.

A Group is a Facebook group whose admin partnered with Paid2Match.
The founder creates the link (admin panel); members join through
/join/g/<code>; the code stamps the new user (User.referred_by_group_id)
and carries onto the needs they post (Bounty.group_id) — the hire's
need is what earns the admin a share (see utils/payments): after
Stripe's fee, Paid2Match always keeps 5% of what's left, and the
other 95% is divided between the referrer and the admin as the
admin sets it on the group's settings page (default 80/15). A
dedicated Space per group is phase 2 and is deliberately NOT part
of this model.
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
    # The group admin who earns a share on hires from this group's
    # needs. Must be a Paid2Match user (they connect their bank
    # through Stripe Connect like any referrer).
    admin_id = db.Column(db.String(36), db.ForeignKey('users.id', name='fk_groups_admin_id'), nullable=True, index=True)
    # The referrer's share OF THE POST-FEE BASE (the reward minus
    # Stripe's fee) for hires from this group's needs, in whole
    # percents, 0-95. The admin sets it on the group's settings
    # page (Remus, 2026-12-05: full flexibility — the only thing
    # imposed is the platform's 5%). The admin's share is
    # 95 - referrer_share_pct; Paid2Match always keeps 5% of the
    # base (0% for a founding referrer, whose 5 points go to the
    # referrer instead). Default 80 — the old fixed 80/15 deal.
    # The rate that applies to a hire is the one LOCKED on the need
    # when it was posted (Bounty.referrer_share_pct), never this
    # live value — changing it never affects a need already posted.
    referrer_share_pct = db.Column(db.Integer, nullable=False, default=80, server_default='80')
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
    # Phase 0 Protected Deals: the group's deals (the group space
    # board) — Group views, not a Space row. viewonly: Deal already
    # defines its own `group` relationship.
    deals = db.relationship(
        'Deal', foreign_keys='Deal.group_id', lazy='dynamic',
        viewonly=True)

    def __repr__(self):
        return f'<Group {self.name} {self.code}>'

    @property
    def admin_share_pct(self):
        """The admin's share of the post-fee base: whatever is left
        of the 95% after the referrer's share (95 - referrer)."""
        share = self.referrer_share_pct
        if share is None:
            share = 80
        return max(0, 95 - int(share))

    @property
    def invite_url(self):
        """The shareable invite link (needs a request context)."""
        from flask import url_for
        return url_for('groups.join', code=self.code, _external=True)
