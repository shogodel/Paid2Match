"""Facebook-group invite links (gap 2).

GET /join/g/<code> is the shareable link a group admin posts in
their Facebook group. It stashes the group in the session and sends
the visitor to sign-in; the OAuth signup stamps the new user with
the group (see auth._apply_group_attribution), and the group then
carries onto the needs they post (Bounty.group_id) — the hire's
need is what earns the admin a share (utils/payments). Attribution is
first-signup only: an existing account keeps its attribution, and a
signed-in visitor is sent straight to the board.

GET/POST /groups/<code>/settings is the group ADMIN's own page for
the split (Remus, 2026-12-05): the admin sets the referrer's share
of the post-fee base (0-95); their own share is 95 minus that;
Paid2Match always keeps 5%. Only the group's admin may open it.
The rate locks on each need at posting time, so changing it never
affects a need already posted.
"""
from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from flask_babel import gettext as _
from flask_login import current_user, login_required

from extensions import db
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


@groups_bp.route('/<code>/settings', methods=['GET', 'POST'])
@login_required
def settings(code):
    """GET/POST /groups/<code>/settings — the group admin sets the
    referrer's share for their group (whole percents, 0-95). Only
    the group's admin may open it (403 otherwise). The rate locks
    on each need at posting time (Bounty.referrer_share_pct), so
    changing it never affects a need already posted."""
    code = (code or '').strip().lower()
    group = Group.query.filter_by(code=code).first()
    if group is None:
        abort(404)
    if group.admin_id != current_user.id:
        abort(403)
    if request.method == 'POST':
        raw = (request.form.get('referrer_share_pct') or '').strip()
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = None
        if value is None or value < 0 or value > 95:
            flash(_('Enter a whole number from 0 to 95.'), 'danger')
            return render_template('groups/settings.html', group=group)
        group.referrer_share_pct = value
        db.session.commit()
        flash(
            _('Saved — referrers in %(name)s now keep %(value)s percent '
              'of what\'s left after payment fees, and you keep '
              '%(admin)s percent. Paid2Match keeps 5 percent.')
            % {'name': group.name, 'value': value, 'admin': 95 - value},
            'success')
        return redirect(url_for('groups.settings', code=group.code))
    return render_template('groups/settings.html', group=group)
