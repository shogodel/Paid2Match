"""Gap 2 tests — Facebook-group invite links, attribution, and the
80/15/5 payout split.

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
from models.referral import Referral
from models import utc_now
from blueprints.auth.routes import _complete_oauth_login
from utils.earnings import get_earnings_summary
from models.post import Post, Share
from utils.feed import create_need_post
from utils.payments import (
    compute_group_admin_amount,
    compute_split_base,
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
# The 80/15/5 split
# ---------------------------------------------------------------------------

class TestGroupPayoutSplit:
    def test_compute_split_base_and_admin_amount(self, app):
        # $100 reward: Stripe takes 2.9% + $0.30 = $3.20, so the
        # split base is $96.80.
        assert float(compute_split_base(100)) == 96.80
        assert float(compute_split_base(50)) == 48.25
        assert float(compute_split_base(0)) == 0.0
        # 15% of the base, capped at the platform's share of it.
        assert float(compute_group_admin_amount(100, 20)) == 14.52
        assert float(compute_group_admin_amount(100, 15)) == 14.52
        assert float(compute_group_admin_amount(100, 10)) == 9.68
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
        # Findings 1 + 2 (audit 2026-12-04): for every cent amount
        # $50-$1000 at both fee rates, the three shares sum to the
        # post-fee base exactly, and the admin gets the advertised
        # 15% of the base (capped at the platform's share) — the cap
        # never shaves a cent off it. The admin is the plug: when the
        # two rounded shares overshoot the base by a cent, the admin
        # gives up exactly that cent, never more. The referrer is
        # the direct (1 - rate) x base, so the plug fires exactly
        # when both shares hit .5c — base in cents = 10 (mod 20):
        # 4,752 of 95,001 amounts at the founding rate, never at
        # the standard rate (80% + 15% cannot overshoot the base).
        for cents in range(5000, 100001):
            gross = Decimal(cents) / 100
            base = compute_split_base(gross)
            for rate in (15, 20):
                fee = (gross * Decimal(rate) / 100).quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP)
                referrer, admin, platform = split_group_hire_amounts(
                    gross, fee)
                assert referrer + admin + platform == base, (
                    f'gross={gross} rate={rate}: {referrer} + {admin} + '
                    f'{platform} != base {base}')
                want_admin = min(
                    (base * Decimal(15) / 100).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP),
                    (base * Decimal(rate) / 100).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP),
                )
                assert admin in (want_admin,
                                 want_admin - Decimal('0.01')), (
                    f'gross={gross} rate={rate}: admin {admin} != '
                    f'advertised {want_admin}')
                if admin == want_admin - Decimal('0.01'):
                    # The plug fired: the unplugged shares overshot.
                    assert referrer + want_admin > base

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
        # Finding 3, amount-<=0 sub-case: a 0% platform fee means
        # the admin's share is 0 (it comes out of the platform's fee
        # portion), so no admin row — but the hire still splits the
        # base: the referrer gets all of it ($96.80) and the platform
        # keeps $0.
        _set_stripe_keys()
        group = _make_group(app, sample_admin)
        member = _make_user(app, 'member@example.com', 'Group Member')
        bounty = _secured_paid_bounty(
            app, member, reward=100, group_id=group.id)
        match = _confirmed_match(
            app, bounty, sample_hunter, member, fee_percent=0.0)
        _connect_account(app, sample_hunter, 'acct_referrer')
        ok, msg, tc = _release(match)
        assert ok is True
        assert tc.call_count == 1
        assert tc.call_args.kwargs['amount'] == 9680
        referrer = Payout.query.filter_by(
            match_id=match.id, kind='referral').first()
        assert float(referrer.amount) == 96.80
        assert float(referrer.platform_fee) == 0.0
        assert Payout.query.filter_by(
            match_id=match.id, kind='group_admin').first() is None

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
