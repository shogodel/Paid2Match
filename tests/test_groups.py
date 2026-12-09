"""Gap 2 tests — Facebook-group invite links, attribution, and the
admin-set payout split (Remus, 2026-12-05): after Stripe fees, the
platform always keeps 5% of the remainder and the group admin sets
how the other 95% splits between referrer and admin (default 80/15).
The rate locks on each need at posting time.

All Stripe calls are mocked (unittest.mock.patch on the stripe module) —
no network calls, no real keys.
"""
from types import SimpleNamespace
from decimal import Decimal, ROUND_HALF_UP
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from extensions import db
from models import (
    AdminSettings,
    ConnectAccount,
    Group,
    Match,
    Payout,
    User,
)
from models.bounty import Bounty
from models.group import generate_group_code
from models.pitch import Pitch
from models.profile import Profile
from models.referral import Referral
from models import utc_now
from blueprints.auth.routes import _complete_oauth_login
from utils.earnings import get_earnings_summary
from models.post import Post, Share
from utils.feed import create_need_post
from utils.payments import (
    compute_group_admin_amount,
    compute_split_base,
    locked_referrer_share_pct,
    record_manual_payout,
    release_escrow,
    retry_pending_payouts,
    split_group_hire_amounts,
)


# ---------------------------------------------------------------------------
# Helpers (mirroring tests/test_m4_verticals_chains.py)
# ---------------------------------------------------------------------------

def _set_stripe_keys():
    AdminSettings.set('STRIPE_SECRET_KEY', 'sk_test_fake')
    AdminSettings.set('STRIPE_PUBLISHABLE_KEY', 'pk_test_fake')
    AdminSettings.set('STRIPE_WEBHOOK_SECRET', 'whsec_fake')
    db.session.commit()


def _make_user(app, email, name, founding=False):
    user = User(
        email=email,
        full_name=name,
        password_hash=generate_password_hash('TestPass123!'),
        role='user',
        is_active=True,
        email_verified=True,
        founding_referrer=founding,
        founding_referrer_since=utc_now() if founding else None,
    )
    db.session.add(user)
    db.session.commit()
    db.session.refresh(user)
    return user


def _make_group(app, admin, name='Montreal Jobs & Referrals'):
    group = Group(
        name=name,
        facebook_url='https://www.facebook.com/groups/montreal-jobs',
        admin_id=admin.id,
        code=generate_group_code(),
    )
    db.session.add(group)
    db.session.commit()
    db.session.refresh(group)
    return group


def _secured_paid_bounty(app, poster, reward=100, group_id=None):
    bounty = Bounty(
        poster_id=poster.id,
        group_id=group_id,
        title='Paid need',
        description='A detailed description of the need, long enough to pass validation checks.',
        bounty_type='recruitment',
        bounty_direction='seeking_opportunity',
        reward_amount=reward,
        status='open',
        payment_status='secured',
        stripe_payment_intent='pi_test_escrow',
        location='Remote',
    )
    db.session.add(bounty)
    db.session.commit()
    db.session.refresh(bounty)
    return bounty


def _confirmed_match(app, bounty, hunter, poster, fee_percent=0.20,
                     via_share_id=None):
    pitch = Pitch(bounty_id=bounty.id, hunter_id=hunter.id,
                  candidate_teaser='x' * 60, status='accepted',
                  via_share_id=via_share_id)
    db.session.add(pitch)
    db.session.flush()
    match = Match(
        bounty_id=bounty.id, pitch_id=pitch.id,
        hunter_id=hunter.id, employer_id=poster.id,
        hunter_confirmed=True, employer_confirmed=True,
        payout_amount=float(bounty.reward_amount or 0),
        platform_fee=float(bounty.reward_amount or 0) * fee_percent,
        payout_status='pending',
    )
    db.session.add(match)
    db.session.commit()
    db.session.refresh(match)
    return match


def _connect_account(app, user, stripe_id, ready=True):
    account = ConnectAccount(
        user_id=user.id,
        stripe_account_id=stripe_id,
        onboarding_status='complete' if ready else 'pending',
        charges_enabled=ready,
        payouts_enabled=ready,
        details_submitted=ready,
    )
    db.session.add(account)
    db.session.commit()
    return account


def _mock_pi(status='requires_capture'):
    return SimpleNamespace(id='pi_test_escrow', status=status)


def _need_post(app, bounty):
    post = create_need_post(bounty)
    db.session.commit()
    db.session.refresh(post)
    return post


def _share(app, user, post, comment='Sharing this — great opportunity!'):
    share = Share(user_id=user.id, post_id=post.id, comment=comment)
    db.session.add(share)
    db.session.commit()
    db.session.refresh(share)
    return share


def _release(match):
    # One fresh transfer per call, however many payouts the split
    # produces (2 for a plain group hire, 3 with a chain share).
    with patch('stripe.PaymentIntent.retrieve', return_value=_mock_pi()), \
         patch('stripe.PaymentIntent.capture'), \
         patch('stripe.Transfer.create',
               side_effect=lambda **kw: SimpleNamespace(
                   id='tr_' + kw.get('destination', 'x'))) as tc:
        ok, msg = release_escrow(match)
        db.session.commit()
    return ok, msg, tc


# ---------------------------------------------------------------------------
# Invite links + attribution
# ---------------------------------------------------------------------------

class TestGroupInviteLinks:
    def test_join_link_stashes_code_and_redirects_to_login(
            self, client, app, sample_admin):
        group = _make_group(app, sample_admin)
        r = client.get(f'/join/g/{group.code}')
        assert r.status_code == 302
        assert '/auth/login' in r.location
        with client.session_transaction() as sess:
            assert sess.get('group_code') == group.code

    def test_join_link_invalid_code_goes_to_board(self, client):
        r = client.get('/join/g/nope12')
        assert r.status_code == 302
        assert '/auth/login' not in r.location
        with client.session_transaction() as sess:
            assert sess.get('group_code') is None

    def test_oauth_signup_stamps_group_and_never_overwrites(
            self, app, sample_admin):
        admin_b = _make_user(app, 'adminb@example.com', 'Admin B')
        group_a = _make_group(app, sample_admin, name='Group A')
        group_b = _make_group(app, admin_b, name='Group B')
        with app.test_request_context():
            from flask import session
            session['group_code'] = group_a.code
            _resp, err = _complete_oauth_login(
                'newmember@example.com', 'New Member')
        assert err is None
        user = User.query.filter_by(email='newmember@example.com').first()
        assert user.referred_by_group_id == group_a.id
        # A later sign-in through a different group's link does not
        # overwrite the first attribution.
        with app.test_request_context():
            from flask import session
            session['group_code'] = group_b.code
            _resp, err = _complete_oauth_login(
                'newmember@example.com', 'New Member')
        assert err is None
        user = User.query.filter_by(email='newmember@example.com').first()
        assert user.referred_by_group_id == group_a.id

    def test_posted_need_carries_group(
            self, client, app, sample_admin, login_as):
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        member.referred_by_group_id = group.id
        db.session.commit()
        login_as(client, 'member@example.com')
        r = client.post('/needs/post', data={
            'title': 'A Brand New Free Bounty For Testing Purposes',
            'description': 'This is a detailed description for a free bounty that should pass all validations and be created successfully as an open bounty.',
            'bounty_type': 'recruitment',
            'bounty_direction': 'seeking_opportunity',
            'reward_amount': '0',
            'is_free': '1',
        }, follow_redirects=False)
        assert r.status_code == 302
        bounty = Bounty.query.filter_by(poster_id=member.id).first()
        assert bounty is not None
        assert bounty.group_id == group.id

    def test_posted_need_without_group_has_no_group(
            self, client, app, sample_user, login_as):
        login_as(client, 'testuser@example.com')
        r = client.post('/needs/post', data={
            'title': 'A Brand New Free Bounty For Testing Purposes',
            'description': 'This is a detailed description for a free bounty that should pass all validations and be created successfully as an open bounty.',
            'bounty_type': 'recruitment',
            'bounty_direction': 'seeking_opportunity',
            'reward_amount': '0',
            'is_free': '1',
        }, follow_redirects=False)
        assert r.status_code == 302
        bounty = Bounty.query.filter_by(poster_id=sample_user.id).first()
        assert bounty is not None
        assert bounty.group_id is None

    def test_referral_carries_group(
            self, client, app, sample_user, sample_admin, login_as):
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        member.referred_by_group_id = group.id
        db.session.commit()
        bounty = _secured_paid_bounty(app, sample_user, reward=100)
        login_as(client, 'member@example.com')
        r = client.post(f'/referrals/new/{bounty.id}', data={
            'referred_name': 'Some Candidate',
            'referred_email': 'candidate@example.com',
            'message': 'This person fits the need really well and has the exact experience the poster is looking for.',
        }, follow_redirects=False)
        assert r.status_code == 302
        referral = Referral.query.filter_by(
            referrer_id=member.id, bounty_id=bounty.id).first()
        assert referral is not None
        assert referral.group_id == group.id


# ---------------------------------------------------------------------------
# The admin-set split (default 80/15, platform always 5%)
# ---------------------------------------------------------------------------

class TestGroupPayoutSplit:
    def test_compute_split_base_and_admin_amount(self, app):
        # $100 reward: Stripe takes 2.9% + $0.30 = $3.20, so the
        # split base is $96.80.
        assert float(compute_split_base(100)) == 96.80
        assert float(compute_split_base(50)) == 48.25
        assert float(compute_split_base(0)) == 0.0
        # The admin's share is whatever is left of the 95% after
        # the referrer's 80% — the old cap (admin <= the platform's
        # fee-rate share of the base) is gone: the split is defined
        # by the group's setting now, not by the fee rate. So the
        # fee passed in only decides founding (15) vs standard.
        assert float(compute_group_admin_amount(100, 20)) == 14.52
        assert float(compute_group_admin_amount(100, 15)) == 14.52
        assert float(compute_group_admin_amount(100, 10)) == 14.52
        assert float(compute_group_admin_amount(50, 10)) == 7.24
        assert float(compute_group_admin_amount(0, 0)) == 0.0

    def test_group_hire_splits_80_15_5_of_post_fee_base(
            self, app, sample_user, sample_hunter, sample_admin):
        # $100 reward: Stripe takes $3.20, the $96.80 remainder
        # splits 80/15/5 -> $77.44 / $14.52 / $4.84.
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        match = _confirmed_match(app, bounty, sample_hunter, member)
        _connect_account(app, sample_hunter, 'acct_referrer')
        _connect_account(app, sample_admin, 'acct_admin')
        ok, msg, tc = _release(match)
        assert ok is True
        assert msg == 'Payout in progress.'
        assert tc.call_count == 2
        calls = [(c.kwargs['amount'], c.kwargs['destination'])
                 for c in tc.call_args_list]
        assert (7744, 'acct_referrer') in calls
        assert (1452, 'acct_admin') in calls
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert float(referrer.amount) == 77.44
        assert float(referrer.platform_fee) == 4.84
        assert referrer.status == 'processing'
        admin_payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert admin_payout is not None
        assert admin_payout.referrer_id == sample_admin.id
        assert float(admin_payout.amount) == 14.52
        assert float(admin_payout.platform_fee) == 0.0
        assert admin_payout.status == 'processing'
        assert db.session.get(Match, match.id).payout_status == 'processing'
        # The admin's share shows in their earnings as pending.
        earnings = get_earnings_summary(sample_admin.id)
        assert earnings['group_pending'] == 14.52
        assert earnings['group_paid'] == 0.0

    def test_admin_without_connect_keeps_pending_15(
            self, app, sample_hunter, sample_admin):
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        match = _confirmed_match(app, bounty, sample_hunter, member)
        _connect_account(app, sample_hunter, 'acct_referrer')
        # The admin has no Connect account at all.
        with patch('stripe.PaymentIntent.retrieve', return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_referrer')) as tc:
            ok, msg = release_escrow(match)
            db.session.commit()
        assert ok is True
        assert 'group admin share is waiting' in msg
        assert tc.call_count == 1
        assert tc.call_args.kwargs['amount'] == 7744
        admin_payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert admin_payout is not None
        assert float(admin_payout.amount) == 14.52
        assert admin_payout.status == 'pending'
        assert 'Awaiting group admin payout setup' in admin_payout.failure_reason
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert referrer.status == 'processing'

    def test_admin_retry_after_onboarding_releases_admin_share(
            self, app, sample_hunter, sample_admin):
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        match = _confirmed_match(app, bounty, sample_hunter, member)
        _connect_account(app, sample_hunter, 'acct_referrer')
        with patch('stripe.PaymentIntent.retrieve', return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_referrer')):
            release_escrow(match)
            db.session.commit()
        # The admin finishes onboarding; the retry releases only the
        # admin share (no second capture — the PI is already captured).
        _connect_account(app, sample_admin, 'acct_admin')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.PaymentIntent.capture') as capture, \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_admin')) as tc:
            results = retry_pending_payouts(sample_admin.id)
            db.session.commit()
        assert len(results) == 1
        assert results[0][1] is True
        capture.assert_not_called()
        assert tc.call_count == 1
        assert tc.call_args.kwargs['amount'] == 1452
        assert tc.call_args.kwargs['destination'] == 'acct_admin'
        admin_payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert admin_payout.status == 'processing'

    def test_non_group_hire_stays_80_20(
            self, app, sample_user, sample_hunter):
        _set_stripe_keys()
        bounty = _secured_paid_bounty(app, sample_user, reward=100)
        match = _confirmed_match(app, bounty, sample_hunter, sample_user)
        _connect_account(app, sample_hunter, 'acct_referrer')
        ok, msg, tc = _release(match)
        assert ok is True
        assert tc.call_count == 1
        assert tc.call_args.kwargs['amount'] == 8000
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert float(referrer.amount) == 80.0
        assert float(referrer.platform_fee) == 20.0
        assert Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first() is None
        assert Payout.query.filter_by(match_id=match.id).count() == 1

    def test_group_split_sums_to_base_for_every_amount(self, app):
        # Admin-set split (2026-12-05): for every cent amount
        # $50-$1000, at every referrer share the admin can set and
        # both fee rates, the three shares sum to the post-fee base
        # exactly; the referrer is the direct (share)% x base,
        # never trimmed by the plug (founding referrers get their
        # share + the platform's 5 points); the platform is 5% of
        # the base (0% founding) within a cent; the admin is the
        # plug, within a cent of its advertised (95 - share)% —
        # and never negative. The plug fires when the two rounded
        # shares overshoot the base by a cent (both hit .5c); at
        # referrer 95 with both other shares hitting exactly .5c
        # the admin would go a cent negative, so it floors at 0
        # and the platform gives up that cent instead.
        cent = Decimal('0.01')
        for cents in range(5000, 100001):
            gross = Decimal(cents) / 100
            base = compute_split_base(gross)
            for rate in (15, 20):
                fee = (gross * Decimal(rate) / 100).quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP)
                founding = rate == 15
                for share in (0, 50, 70, 80, 85, 95):
                    referrer, admin, platform = split_group_hire_amounts(
                        gross, fee, share)
                    assert referrer + admin + platform == base, (
                        f'gross={gross} rate={rate} share={share}: '
                        f'{referrer} + {admin} + {platform} != '
                        f'base {base}')
                    referrer_pct = share + 5 if founding else share
                    want_referrer = (base * Decimal(referrer_pct) / 100).quantize(
                        cent, rounding=ROUND_HALF_UP)
                    assert referrer == want_referrer, (
                        f'gross={gross} rate={rate} share={share}: '
                        f'referrer {referrer} != direct {want_referrer} '
                        '(the plug must never trim the referrer)')
                    want_admin = (base * Decimal(95 - share) / 100).quantize(
                        cent, rounding=ROUND_HALF_UP)
                    assert admin in (want_admin - cent, want_admin,
                                     want_admin + cent), (
                        f'gross={gross} rate={rate} share={share}: '
                        f'admin {admin} != advertised {want_admin}')
                    assert admin >= 0, (
                        f'gross={gross} rate={rate} share={share}: '
                        f'admin {admin} is negative')
                    if founding:
                        assert platform == 0, (
                            f'gross={gross} share={share}: founding '
                            f'platform {platform} != 0')
                    else:
                        want_platform = (base * Decimal(5) / 100).quantize(
                            cent, rounding=ROUND_HALF_UP)
                        assert platform in (want_platform,
                                           want_platform - cent), (
                            f'gross={gross} share={share}: platform '
                            f'{platform} != 5% of base {want_platform}')

    def test_headline_numbers_unchanged_at_default(self, app):
        # The default 80/15 split keeps the exact headline numbers
        # the money explainer quotes (base = reward - Stripe fee).
        assert tuple(float(x) for x in split_group_hire_amounts(
            100, 20)) == (77.44, 14.52, 4.84)
        assert tuple(float(x) for x in split_group_hire_amounts(
            100, 15)) == (82.28, 14.52, 0.0)
        assert tuple(float(x) for x in split_group_hire_amounts(
            50, 10)) == (38.60, 7.24, 2.41)

    def test_custom_share_70_on_100(self, app):
        # The admin set referrer 70: on a $100 reward the $96.80
        # base splits $67.76 referrer / $24.20 admin / $4.84
        # platform (70% / 25% / 5%).
        assert tuple(float(x) for x in split_group_hire_amounts(
            100, 20, 70)) == (67.76, 24.20, 4.84)
        assert float(compute_group_admin_amount(100, 20, 70)) == 24.20

    def test_founding_custom_share_70(self, app):
        # Founding referrer + custom share: the platform's 5
        # points go to the referrer (70 + 5 = 75%), the admin
        # still gets its 25%, the platform gets 0.
        assert tuple(float(x) for x in split_group_hire_amounts(
            100, 15, 70)) == (72.60, 24.20, 0.0)

    def test_custom_share_70_end_to_end(
            self, app, sample_hunter, sample_admin):
        # The group's setting flows through to the real payouts.
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        group.referrer_share_pct = 70
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        bounty.referrer_share_pct = 70
        db.session.commit()
        match = _confirmed_match(app, bounty, sample_hunter, member)
        _connect_account(app, sample_hunter, 'acct_referrer')
        _connect_account(app, sample_admin, 'acct_admin')
        ok, msg, tc = _release(match)
        assert ok is True
        calls = [(c.kwargs['amount'], c.kwargs['destination'])
                 for c in tc.call_args_list]
        assert (6776, 'acct_referrer') in calls
        assert (2420, 'acct_admin') in calls
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert float(referrer.amount) == 67.76
        assert float(referrer.platform_fee) == 4.84
        admin_payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert float(admin_payout.amount) == 24.20

    def test_lock_in_survives_setting_change(
            self, app, sample_hunter, sample_admin):
        # The need was posted when the group set referrer 70; the
        # admin then changes the setting to 50 — the existing
        # need's hire still uses the locked 70.
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        group.referrer_share_pct = 70
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        bounty.referrer_share_pct = 70
        db.session.commit()
        group.referrer_share_pct = 50
        db.session.commit()
        assert locked_referrer_share_pct(bounty) == 70
        match = _confirmed_match(app, bounty, sample_hunter, member)
        _connect_account(app, sample_hunter, 'acct_referrer')
        _connect_account(app, sample_admin, 'acct_admin')
        ok, msg, tc = _release(match)
        assert ok is True
        calls = [(c.kwargs['amount'], c.kwargs['destination'])
                 for c in tc.call_args_list]
        assert (6776, 'acct_referrer') in calls
        assert (2420, 'acct_admin') in calls
        admin_payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert float(admin_payout.amount) == 24.20

    def test_posting_locks_group_rate(
            self, client, app, sample_admin, login_as):
        # Posting a need stamps the group's live setting onto the
        # need — that is what the lock-in above reads.
        group = _make_group(app, sample_admin)
        group.referrer_share_pct = 70
        member = _make_user(app, 'member@example.com', 'Group Member')
        member.referred_by_group_id = group.id
        db.session.commit()
        login_as(client, 'member@example.com')
        r = client.post('/needs/post', data={
            'title': 'A Brand New Free Bounty For Testing Purposes',
            'description': 'This is a detailed description for a free bounty that should pass all validations and be created successfully as an open bounty.',
            'bounty_type': 'recruitment',
            'bounty_direction': 'seeking_opportunity',
            'reward_amount': '0',
            'is_free': '1',
        }, follow_redirects=False)
        assert r.status_code == 302
        bounty = Bounty.query.filter_by(poster_id=member.id).first()
        assert bounty is not None
        assert bounty.group_id == group.id
        assert bounty.referrer_share_pct == 70
        # The group setting moves on; the need keeps its lock.
        group.referrer_share_pct = 50
        db.session.commit()
        assert locked_referrer_share_pct(bounty) == 70

    def test_admin_is_poster_gets_no_admin_share(
            self, app, sample_hunter, sample_admin):
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        # The poster IS the group admin — paying them 15% of their
        # own reward would be a rebate, so no admin row is created.
        # But the hire still splits the post-fee base: the referrer
        # gets 80% of what's left after Stripe fees ($77.44) and the
        # platform keeps the residual, including the unassigned 15%
        # ($19.36) — the referrer's share does not depend on who the
        # group admin is (finding 3).
        bounty = _secured_paid_bounty(
            app, sample_admin, reward=100, group_id=group.id)
        match = _confirmed_match(app, bounty, sample_hunter, sample_admin)
        _connect_account(app, sample_hunter, 'acct_referrer')
        ok, msg, tc = _release(match)
        assert ok is True
        assert tc.call_count == 1
        assert tc.call_args.kwargs['amount'] == 7744
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert float(referrer.amount) == 77.44
        assert float(referrer.platform_fee) == 19.36
        assert Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first() is None

    def test_group_hire_without_admin_splits_base(
            self, app, sample_hunter):
        # Finding 3: a group with no admin — the referrer still gets
        # the base split ($77.44 on $100) and the platform keeps the
        # residual ($19.36). No admin row is created.
        _set_stripe_keys()
        group = Group(
            name='Orphan Group',
            facebook_url='https://www.facebook.com/groups/orphan',
            admin_id=None,
            code=generate_group_code(),
        )
        db.session.add(group)
        db.session.commit()
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        match = _confirmed_match(app, bounty, sample_hunter, member)
        _connect_account(app, sample_hunter, 'acct_referrer')
        ok, msg, tc = _release(match)
        assert ok is True
        assert tc.call_count == 1
        assert tc.call_args.kwargs['amount'] == 7744
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert float(referrer.amount) == 77.44
        assert float(referrer.platform_fee) == 19.36
        assert Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first() is None

    def test_zero_fee_group_hire_splits_base(
            self, app, sample_hunter, sample_admin):
        # Finding 3, amount-<=0 sub-case — UPDATED for the admin-set
        # split (2026-12-05): the split is defined by the group's
        # setting, not by the match's fee rate — the rate only
        # decides founding (15%) vs standard. A 0% fee rate is
        # not founding, so this is the standard 80/15/5 split of
        # the base: referrer $77.44, admin $14.52, platform $4.84.
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        match = _confirmed_match(
            app, bounty, sample_hunter, member, fee_percent=0.0)
        _connect_account(app, sample_hunter, 'acct_referrer')
        _connect_account(app, sample_admin, 'acct_admin')
        ok, msg, tc = _release(match)
        assert ok is True
        assert tc.call_count == 2
        calls = [(c.kwargs['amount'], c.kwargs['destination'])
                 for c in tc.call_args_list]
        assert (7744, 'acct_referrer') in calls
        assert (1452, 'acct_admin') in calls
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert float(referrer.amount) == 77.44
        assert float(referrer.platform_fee) == 4.84
        admin_payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert float(admin_payout.amount) == 14.52

    def test_founding_group_hire_trims_admin_by_a_cent(
            self, app, sample_admin):
        # Finding 1: a $55 founding hire — the referrer rounds to
        # $45.14 and the raw admin share to $7.97, which together
        # overshoot the $53.10 base by a cent. The admin absorbs it:
        # $7.96, platform $0.00, total exactly $53.10.
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        hunter = _make_user(
            app, 'founding@example.com', 'Founding Hunter', founding=True)
        bounty = _secured_paid_bounty(
            app, member, reward=55, group_id=group.id)
        match = _confirmed_match(
            app, bounty, hunter, member, fee_percent=0.15)
        _connect_account(app, hunter, 'acct_founding')
        _connect_account(app, sample_admin, 'acct_admin')
        ok, msg, tc = _release(match)
        assert ok is True
        calls = [(c.kwargs['amount'], c.kwargs['destination'])
                 for c in tc.call_args_list]
        assert (4514, 'acct_founding') in calls
        assert (796, 'acct_admin') in calls
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert float(referrer.amount) == 45.14
        assert float(referrer.platform_fee) == 0.0
        admin_payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert float(admin_payout.amount) == 7.96

    def test_founding_referrer_group_hire(
            self, app, sample_admin):
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        hunter = _make_user(
            app, 'founding@example.com', 'Founding Hunter', founding=True)
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        # confirm_match locks the founding 15% fee, not the standard
        # 20% — the admin's 15% then leaves the platform 0%.
        match = _confirmed_match(
            app, bounty, hunter, member, fee_percent=0.15)
        _connect_account(app, hunter, 'acct_founding')
        _connect_account(app, sample_admin, 'acct_admin')
        ok, msg, tc = _release(match)
        assert ok is True
        calls = [(c.kwargs['amount'], c.kwargs['destination'])
                 for c in tc.call_args_list]
        assert (8228, 'acct_founding') in calls
        assert (1452, 'acct_admin') in calls
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert float(referrer.amount) == 82.28
        assert float(referrer.platform_fee) == 0.0
        admin_payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert float(admin_payout.amount) == 14.52

    def test_group_hire_via_share_splits_chain_then_admin(
            self, app, sample_user, sample_hunter, sample_admin):
        # A group hire that came through a share: the post-fee
        # referrer amount ($77.44) splits 70/30 — referrer $54.21,
        # sharer $23.23 — and the admin still gets $14.52.
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        sharer = _make_user(app, 'sharer@example.com', 'Sharer')
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        post = _need_post(app, bounty)
        share = _share(app, sharer, post)
        match = _confirmed_match(
            app, bounty, sample_hunter, member, via_share_id=share.id)
        _connect_account(app, sample_hunter, 'acct_referrer')
        _connect_account(app, sharer, 'acct_sharer')
        _connect_account(app, sample_admin, 'acct_admin')
        ok, msg, tc = _release(match)
        assert ok is True
        assert tc.call_count == 3
        calls = [(c.kwargs['amount'], c.kwargs['destination'])
                 for c in tc.call_args_list]
        assert (5421, 'acct_referrer') in calls
        assert (2323, 'acct_sharer') in calls
        assert (1452, 'acct_admin') in calls
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert float(referrer.amount) == 54.21
        assert float(referrer.platform_fee) == 4.84
        sharer_payout = Payout.query.filter_by(
            match_id=match.id, kind='chain_share').first()
        assert float(sharer_payout.amount) == 23.23
        admin_payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert float(admin_payout.amount) == 14.52

    def test_manual_group_admin_payout(
            self, app, sample_hunter, sample_admin):
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        match = _confirmed_match(app, bounty, sample_hunter, member)
        payout, _note = record_manual_payout(
            match, 14.52, 'interac-ref-g', sample_admin,
            payout_kind='group_admin',
        )
        db.session.commit()
        assert payout.kind == 'group_admin'
        assert payout.referrer_id == sample_admin.id
        assert float(payout.amount) == 14.52
        assert payout.status == 'completed'
        # A group payout never completes the match on its own.
        assert db.session.get(Match, match.id).payout_status == 'pending'


# ---------------------------------------------------------------------------
# Manual group-admin payout: the confirm gate (finding 4)
# ---------------------------------------------------------------------------

class TestManualGroupAdminPayoutConfirm:
    def _setup(self, app, sample_hunter, sample_admin):
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        return _confirmed_match(app, bounty, sample_hunter, member)

    def test_wrong_amount_blocked_without_confirmation(
            self, client, app, sample_hunter, sample_admin, login_as):
        match = self._setup(app, sample_hunter, sample_admin)
        login_as(client, 'admin@example.com')
        r = client.post(
            f'/admin/payouts/{match.id}/record-manual',
            data={'payout_kind': 'group_admin', 'amount': '145.20',
                  'reference': 'typo-test'},
            follow_redirects=True)
        assert r.status_code == 200
        assert b'Group admin share for this hire is $14.52' in r.data
        assert b'you entered $145.20' in r.data
        assert Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first() is None

    def test_wrong_amount_recorded_with_confirmation(
            self, client, app, sample_hunter, sample_admin, login_as):
        match = self._setup(app, sample_hunter, sample_admin)
        login_as(client, 'admin@example.com')
        r = client.post(
            f'/admin/payouts/{match.id}/record-manual',
            data={'payout_kind': 'group_admin', 'amount': '145.20',
                  'reference': 'confirmed-typo',
                  'confirm_different_amount': '1'},
            follow_redirects=True)
        assert r.status_code == 200
        payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert payout is not None
        assert float(payout.amount) == 145.20
        assert payout.status == 'completed'

    def test_correct_amount_records_without_confirmation(
            self, client, app, sample_hunter, sample_admin, login_as):
        match = self._setup(app, sample_hunter, sample_admin)
        login_as(client, 'admin@example.com')
        r = client.post(
            f'/admin/payouts/{match.id}/record-manual',
            data={'payout_kind': 'group_admin', 'amount': '14.52',
                  'reference': 'exact'},
            follow_redirects=True)
        assert r.status_code == 200
        payout = Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first()
        assert payout is not None
        assert float(payout.amount) == 14.52
        assert payout.status == 'completed'

    def test_wrong_amount_uses_locked_custom_share(
            self, client, app, sample_hunter, sample_admin, login_as):
        # The confirm gate compares against the LOCKED custom share
        # ($24.20 at referrer 70), not the old fixed 15% ($14.52):
        # entering the old default is blocked as a wrong amount.
        group = _make_group(app, sample_admin)
        group.referrer_share_pct = 70
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        bounty.referrer_share_pct = 70
        db.session.commit()
        match = _confirmed_match(app, bounty, sample_hunter, member)
        login_as(client, 'admin@example.com')
        r = client.post(
            f'/admin/payouts/{match.id}/record-manual',
            data={'payout_kind': 'group_admin', 'amount': '14.52',
                  'reference': 'old-default'},
            follow_redirects=True)
        assert r.status_code == 200
        assert b'Group admin share for this hire is $24.20' in r.data
        assert Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first() is None

    def test_payouts_page_shows_confirm_box_for_group_admin(
            self, client, app, sample_hunter, sample_admin, login_as):
        match = self._setup(app, sample_hunter, sample_admin)
        payout = Payout(
            match_id=match.id, referrer_id=sample_admin.id,
            bounty_id=match.bounty_id, kind='group_admin',
            gross_amount=Decimal('14.52'), platform_fee=Decimal('0'),
            amount=Decimal('14.52'), currency='CAD',
            method='stripe', status='pending')
        db.session.add(payout)
        db.session.commit()
        login_as(client, 'admin@example.com')
        r = client.get('/admin/payouts')
        assert r.status_code == 200
        assert b'Confirm a different amount' in r.data


# ---------------------------------------------------------------------------
# Admin groups page
# ---------------------------------------------------------------------------

class TestAdminGroupsPage:
    def test_groups_page_lists_and_create_works(
            self, client, app, sample_admin, login_as):
        login_as(client, 'admin@example.com')
        r = client.get('/admin/groups')
        assert r.status_code == 200
        assert b'Facebook Groups' in r.data
        r = client.post('/admin/groups/create', data={
            'name': 'Montreal Jobs & Referrals',
            'facebook_url': 'https://www.facebook.com/groups/montreal-jobs',
            'admin_email': 'admin@example.com',
        }, follow_redirects=False)
        assert r.status_code == 302
        group = Group.query.filter_by(
            name='Montreal Jobs & Referrals').first()
        assert group is not None
        assert group.admin_id == sample_admin.id
        assert group.code
        r = client.get('/admin/groups')
        assert r.status_code == 200
        assert f'/join/g/{group.code}'.encode() in r.data
        assert b'admin@example.com' in r.data

    def test_create_rejects_unknown_admin_email(
            self, client, app, sample_admin, login_as):
        login_as(client, 'admin@example.com')
        r = client.post('/admin/groups/create', data={
            'name': 'Ghost Group',
            'facebook_url': 'https://www.facebook.com/groups/ghost',
            'admin_email': 'nobody@example.com',
        }, follow_redirects=False)
        assert r.status_code == 302
        assert Group.query.filter_by(name='Ghost Group').first() is None

    def test_non_admin_cannot_access_groups(
            self, client, app, sample_user, login_as):
        login_as(client, 'testuser@example.com')
        r = client.get('/admin/groups')
        assert r.status_code == 302


# ---------------------------------------------------------------------------
# Group admin's settings page (admin-set split)
# ---------------------------------------------------------------------------

class TestGroupSettingsPage:
    def _group(self, app, sample_admin, share=80):
        group = _make_group(app, sample_admin)
        group.referrer_share_pct = share
        db.session.commit()
        return group

    def test_admin_opens_settings(
            self, client, app, sample_admin, login_as):
        group = self._group(app, sample_admin)
        login_as(client, 'admin@example.com')
        r = client.get(f'/join/{group.code}/settings')
        assert r.status_code == 200
        assert b'How the split works' in r.data
        assert b'80' in r.data

    def test_non_admin_gets_403(
            self, client, app, sample_admin, sample_user, login_as):
        group = self._group(app, sample_admin)
        login_as(client, 'testuser@example.com')
        r = client.get(f'/join/{group.code}/settings')
        assert r.status_code == 403

    def test_unknown_code_gets_404(
            self, client, app, sample_admin, login_as):
        login_as(client, 'admin@example.com')
        r = client.get('/join/nope12/settings')
        assert r.status_code == 404

    def test_post_valid_updates(
            self, client, app, sample_admin, login_as):
        group = self._group(app, sample_admin)
        login_as(client, 'admin@example.com')
        r = client.post(f'/join/{group.code}/settings',
                        data={'referrer_share_pct': '70'},
                        follow_redirects=True)
        assert r.status_code == 200
        assert db.session.get(Group, group.id).referrer_share_pct == 70
        assert b'70 percent' in r.data

    def test_post_rejects_96(
            self, client, app, sample_admin, login_as):
        group = self._group(app, sample_admin)
        login_as(client, 'admin@example.com')
        r = client.post(f'/join/{group.code}/settings',
                        data={'referrer_share_pct': '96'},
                        follow_redirects=True)
        assert r.status_code == 200
        assert db.session.get(Group, group.id).referrer_share_pct == 80
        assert b'Enter a whole number from 0 to 95.' in r.data

    def test_post_rejects_minus_1(
            self, client, app, sample_admin, login_as):
        group = self._group(app, sample_admin)
        login_as(client, 'admin@example.com')
        r = client.post(f'/join/{group.code}/settings',
                        data={'referrer_share_pct': '-1'},
                        follow_redirects=True)
        assert r.status_code == 200
        assert db.session.get(Group, group.id).referrer_share_pct == 80
        assert b'Enter a whole number from 0 to 95.' in r.data

    def test_post_rejects_non_numeric(
            self, client, app, sample_admin, login_as):
        group = self._group(app, sample_admin)
        login_as(client, 'admin@example.com')
        r = client.post(f'/join/{group.code}/settings',
                        data={'referrer_share_pct': 'abc'},
                        follow_redirects=True)
        assert r.status_code == 200
        assert db.session.get(Group, group.id).referrer_share_pct == 80
        assert b'Enter a whole number from 0 to 95.' in r.data

    def test_post_accepts_0_and_95(
            self, client, app, sample_admin, login_as):
        group = self._group(app, sample_admin)
        login_as(client, 'admin@example.com')
        r = client.post(f'/join/{group.code}/settings',
                        data={'referrer_share_pct': '0'},
                        follow_redirects=False)
        assert r.status_code == 302
        assert db.session.get(Group, group.id).referrer_share_pct == 0
        r = client.post(f'/join/{group.code}/settings',
                        data={'referrer_share_pct': '95'},
                        follow_redirects=False)
        assert r.status_code == 302
        assert db.session.get(Group, group.id).referrer_share_pct == 95

    def test_founder_panel_shows_setting(
            self, client, app, sample_admin, login_as):
        group = self._group(app, sample_admin)
        login_as(client, 'admin@example.com')
        r = client.get('/admin/groups')
        assert r.status_code == 200
        assert b'80% / 15%' in r.data

    def test_profile_my_groups_card_links_settings(
            self, client, app, sample_admin, login_as):
        group = self._group(app, sample_admin)
        db.session.add(Profile(
            user_id=sample_admin.id, profile_type='independent',
            display_name='Admin User', reputation_score=0))
        db.session.commit()
        login_as(client, 'admin@example.com')
        r = client.get('/profile/')
        assert r.status_code == 200
        assert b'Groups you admin' in r.data
        assert f'/join/{group.code}/settings'.encode() in r.data


# ---------------------------------------------------------------------------
# Transparency: the referrer sees the locked rate before referring
# ---------------------------------------------------------------------------

class TestGroupSplitTransparency:
    def _locked_bounty(self, app, sample_admin, share=70):
        group = _make_group(app, sample_admin)
        group.referrer_share_pct = share
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        bounty.referrer_share_pct = share
        db.session.commit()
        return group, member, bounty

    def test_need_page_shows_locked_rate(
            self, client, app, sample_admin, sample_user, login_as):
        _group, _member, bounty = self._locked_bounty(app, sample_admin)
        login_as(client, 'testuser@example.com')
        r = client.get(f'/needs/{bounty.url_slug}')
        assert r.status_code == 200
        assert b'In this group, the referrer keeps' in r.data
        assert b'70%' in r.data
        assert b'Paid2Match keeps' in r.data
        assert b'always keeps' not in r.data

    def test_refer_form_shows_locked_rate(
            self, client, app, sample_admin, sample_user, login_as):
        _group, _member, bounty = self._locked_bounty(app, sample_admin)
        login_as(client, 'testuser@example.com')
        r = client.get(f'/referrals/new/{bounty.id}')
        assert r.status_code == 200
        assert b'In this group, the referrer keeps' in r.data
        assert b'70%' in r.data

    def test_refer_form_non_group_shows_standard_80(
            self, client, app, sample_user, sample_hunter, login_as):
        bounty = _secured_paid_bounty(app, sample_user, reward=100)
        # The poster cannot refer for their own need — view it as
        # another user.
        login_as(client, 'hunter@example.com')
        r = client.get(f'/referrals/new/{bounty.id}')
        assert r.status_code == 200
        assert b'In this group' not in r.data
        assert b'80%' in r.data

    def test_post_page_shows_group_rate(
            self, client, app, sample_admin, login_as):
        group = _make_group(app, sample_admin)
        group.referrer_share_pct = 70
        member = _make_user(app, 'member@example.com', 'Group Member')
        member.referred_by_group_id = group.id
        db.session.commit()
        login_as(client, 'member@example.com')
        r = client.get('/needs/post')
        assert r.status_code == 200
        assert b'In this group, the referrer keeps' in r.data
        assert b'70%' in r.data
