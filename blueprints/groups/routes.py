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

GET /join/<code>/space is the group space (Phase 0 Protected
Deals): the group's public deal board, plus an admin dashboard
(earnings, members, dispute queue) gated to the group admin.
"""
from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from flask_babel import gettext as _
from flask_login import current_user, login_required

from extensions import db
from models.group import Group
from models.deal import Deal
from models.deal_payout import DealPayout
from models.deal_dispute import DealDispute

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


@groups_bp.route('/<code>/space')
def space(code):
    """GET /join/<code>/space — the group space (Phase 0): the
    group's public deal board, plus — for the group admin (or a
    site admin) — an admin dashboard with earnings from completed
    DealPayouts on the group's deals, the member list, and the
    dispute queue with resolve actions. The board is public; the
    admin sections are gated."""
    code = (code or '').strip().lower()
    group = Group.query.filter_by(code=code).first()
    if group is None:
        abort(404)
    deals = Deal.query.filter_by(group_id=group.id).filter(
        Deal.publicly_visible_filter()
    ).order_by(Deal.created_at.desc()).all()
    is_admin = (
        current_user.is_authenticated
        and (group.admin_id == current_user.id
             or getattr(current_user, 'role', None) == 'admin')
    )
    earnings = None
    members = None
    disputes = None
    can_resolve_map = {}
    if is_admin:
        deal_ids = [d.id for d in Deal.query.filter_by(group_id=group.id).all()]
        earnings_rows = []
        if deal_ids:
            # Earnings are the ADMIN's own share only: completed
            # group_admin payouts to this group admin. Summing every
            # completed payout counted the sellers' money as admin
            # earnings.
            earnings_rows = DealPayout.query.filter(
                DealPayout.deal_id.in_(deal_ids),
                DealPayout.status == 'completed',
                DealPayout.kind == 'group_admin',
                DealPayout.recipient_id == group.admin_id,
            ).all()
        earnings = sum(
            (Decimal(str(p.amount)) for p in earnings_rows),
            Decimal('0'),
        )
        members = group.members.all()
        disputes = DealDispute.query.filter(
            DealDispute.deal_id.in_(deal_ids)
        ).order_by(DealDispute.created_at.desc()).all() if deal_ids else []
        if disputes:
            from utils import deals as deal_engine
            deal_by_id = {
                d.id: d
                for d in Deal.query.filter_by(group_id=group.id).all()
            }
            for dispute in disputes:
                dispute_deal = deal_by_id.get(dispute.deal_id)
                can_resolve_map[dispute.id] = bool(
                    dispute_deal is not None
                    and deal_engine.can_resolve_deal_dispute(
                        dispute_deal, current_user)
                )
    return render_template(
        'groups/space.html', group=group, deals=deals,
        is_admin=is_admin, earnings=earnings, members=members,
        disputes=disputes, can_resolve_map=can_resolve_map,
    )
