"""Facebook-group invite links (gap 2).

GET /join/g/<code> is the shareable link a group admin posts in
their Facebook group. It stashes the group in the session and sends
the visitor to sign-in; the OAuth signup stamps the new user with
the group (see auth._apply_group_attribution), and the group then
carries onto the needs they post (Bounty.group_id) — the hire's
need is what earns the admin's 15% (utils/payments). Attribution is
first-signup only: an existing account keeps its attribution, and a
signed-in visitor is sent straight to the board.
"""
from flask import Blueprint, flash, redirect, session, url_for

from models.group import Group

groups_bp = Blueprint('groups', __name__)


@groups_bp.route('/g/<code>')
def join(code):
    """GET /join/g/<code> — a Facebook group's invite link."""
    code = (code or '').strip().lower()
    group = Group.query.filter_by(code=code).first() if code else None
    if group is None:
        flash('That invite link is not valid.', 'warning')
        return redirect(url_for('bounties.board'))
    session['group_code'] = group.code
    return redirect(url_for('auth.login'))
