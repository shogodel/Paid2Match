"""Phase 0 Protected Deals tests — model validation, fee math,
escrow engine (mocked Stripe), dispute freeze, auto-release, board
filters, draft-first posting, group space rules, banned-list
validator, /help explainer in EN/FR/ES, digest unsubscribe.

All Stripe calls are mocked (unittest.mock.patch on the stripe
module) — no network calls, no real keys.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from types import SimpleNamespace
from unittest.mock import patch
import io
import logging
import re
import threading
import uuid

import pytest
import stripe

from extensions import db
from models import AdminSettings, ConnectAccount, utc_now
from models.deal import Deal
from models.deal_contribution import DealContribution
from models.deal_dispute import DealDispute
from models.deal_milestone import DealMilestone
from models.deal_payout import DealPayout
from models.deal_review import (
    DealReview, maybe_reveal_deal_reviews,
    revealed_deal_reviews_for_user,
)
from models.group import Group
from models.message import Message
from models.notification import Notification
from utils.deals import (
    auto_release_sweep, cancel_deal, can_resolve_deal_dispute,
    close_collection,
    compute_deal_referral_split,
    compute_deal_split, confirm_deal, confirm_milestone,
    contribution_checkout_total, contribution_window_closed,
    current_milestone,
    deal_capture_amount,
    deal_funded_amount, deal_referral_token, fund_deal,
    fund_group_buy_contribution, fund_milestone_step,
    join_group_buy, leave_group_buy,
    mark_contribution_secured, mark_done, mark_event_happened,
    mark_milestone_done, mark_milestone_secured,
    mark_deal_secured, mark_group_buy_delivered,
    milestone_released_total, open_dispute,
    refund_contribution, refund_deal, release_deal_escrow,
    release_group_buy_escrow, release_milestone_escrow,
    resolve_dispute, retry_deal_payouts,
    take_deal,
    validate_deal_referrer, validate_milestone_set,
    verify_deal_referral_token,
    _as_aware_utc,
    _find_or_create_deal_payouts, _find_or_create_group_buy_payout,
)
from utils.payments import (
    ensure_captured, handle_transfer_event, stripe_fee_for, to_cents,
)


def _past_booking_datetime():
    """A booking datetime safely in the past (yesterday 14:30
    local): the mark-done booking gate only lets the provider
    mark a deposit done after the booking happened."""
    return datetime.now().replace(
        hour=14, minute=30, second=0, microsecond=0) - timedelta(days=1)


def _future_booking_datetime():
    """A booking datetime safely in the future (30 days out,
    14:30 local): marking done before it must be refused."""
    return datetime.now().replace(
        hour=14, minute=30, second=0, microsecond=0) + timedelta(days=30)


def _set_stripe_keys():
    AdminSettings.set('STRIPE_SECRET_KEY', 'sk_test_fake')
    AdminSettings.set('STRIPE_PUBLISHABLE_KEY', 'pk_test_fake')
    AdminSettings.set('STRIPE_WEBHOOK_SECRET', 'whsec_fake')
    db.session.commit()


def _mock_pi(status='requires_capture'):
    return SimpleNamespace(id='pi_deal_test', status=status)


def _connect_account(user, ready=True, acct='acct_deal_test'):
    account = ConnectAccount(
        user_id=user.id,
        stripe_account_id=acct,
        onboarding_status='complete' if ready else 'pending',
        charges_enabled=ready,
        payouts_enabled=ready,
        details_submitted=ready,
    )
    db.session.add(account)
    db.session.commit()
    return account


def _make_deal(poster, kind='gig', price=100, status='held',
               payment_status='secured', **kwargs):
    deal = Deal(
        kind=kind,
        poster_id=poster.id,
        title=kwargs.pop('title', 'Fix my leaking tap'),
        description=kwargs.pop('description', 'A plumber is needed to fix a leaking tap.'),
        category=kwargs.pop('category', 'home_services'),
        price=price,
        status=status,
        payment_status=payment_status,
        stripe_payment_intent='pi_deal_test' if payment_status == 'secured' else None,
        **kwargs,
    )
    db.session.add(deal)
    db.session.commit()
    db.session.refresh(deal)
    return deal


# ---------------------------------------------------------------------------
# Model validation
# ---------------------------------------------------------------------------

class TestDealModel:
    def test_bad_kind_rejected(self, app, sample_user):
        with pytest.raises(ValueError):
            Deal(kind='teleport', poster_id=sample_user.id,
                 title='x' * 10, description='y' * 30)

    def test_gig_floor(self, app, sample_user):
        with pytest.raises(ValueError):
            Deal(kind='gig', poster_id=sample_user.id, price=19,
                 title='Cheap gig here', description='y' * 30)
        free = Deal(kind='gig', poster_id=sample_user.id, price=0,
                    title='Free gig here', description='y' * 30)
        db.session.add(free)
        db.session.commit()

    def test_referral_floor(self, app, sample_user):
        with pytest.raises(ValueError):
            Deal(kind='referral', poster_id=sample_user.id, price=49,
                 title='Cheap referral', description='y' * 30)

    def test_payer_is_poster_derived(self, app, sample_user):
        gig = Deal(kind='gig', poster_id=sample_user.id,
                   title='Gig deal here', description='y' * 30)
        # A sale must carry a price (>= $5): a $0 sale row is
        # bricked at the model level now, so the derived-flag
        # check uses a priced sale.
        sale = Deal(kind='sale', poster_id=sample_user.id, price=50,
                    title='Sale deal here', description='y' * 30)
        assert gig.payer_is_poster is True
        assert sale.payer_is_poster is False

    def test_slug_and_shortcode_assigned(self, app, sample_user):
        deal = _make_deal(sample_user)
        assert deal.slug == 'fix-my-leaking-tap'
        assert len(deal.shortcode) == 6
        assert deal.url_slug.startswith('fix-my-leaking-tap-')

    def test_illegal_transition_rejected(self, app, sample_user):
        deal = _make_deal(sample_user, status='draft')
        with pytest.raises(ValueError):
            deal.set_status('completed')

    def test_legal_transition_ok(self, app, sample_user):
        deal = _make_deal(sample_user, status='draft')
        deal.set_status('held')
        assert deal.status == 'held'

    def test_public_visibility(self, app, sample_user):
        draft = _make_deal(sample_user, status='draft',
                           payment_status='unsecured', price=100,
                           title='Draft deal here')
        assert draft.is_publicly_visible is False
        free = _make_deal(sample_user, status='held',
                          payment_status='unsecured', price=0,
                          title='Free deal here')
        assert free.is_publicly_visible is True


# ---------------------------------------------------------------------------
# Fee math — exact cents
# ---------------------------------------------------------------------------

class TestDealFeeMath:
    def test_100_gig_split(self, app):
        base, platform, seller = compute_deal_split(100)
        assert base == Decimal('96.80')
        assert platform == Decimal('4.84')
        assert seller == Decimal('91.96')

    def test_20_gig_split(self, app):
        base, platform, seller = compute_deal_split(20)
        assert base == Decimal('19.12')
        assert platform == Decimal('0.96')
        assert seller == Decimal('18.16')

    def test_split_sums_to_price_minus_stripe_fee(self, app):
        for price in (20, 55, 100, 250, 999.99):
            base, platform, seller = compute_deal_split(price)
            assert platform + seller == base
            assert base <= Decimal(str(price))

    def test_referral_split_non_group(self, app, sample_user):
        deal = _make_deal(sample_user, kind='referral', price=100,
                          referral_reward=100)
        referrer, admin, platform = compute_deal_referral_split(deal, 100)
        assert referrer == Decimal('91.96')
        assert admin == Decimal('0')
        assert platform == Decimal('4.84')
        assert referrer + admin + platform == Decimal('96.80')


# ---------------------------------------------------------------------------
# Engine lifecycle (mocked Stripe)
# ---------------------------------------------------------------------------

class TestDealEngine:
    def test_full_gig_lifecycle_releases_escrow(
            self, app, sample_user, second_user):
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, price=100)
        assert take_deal(deal, second_user)[0] is True
        assert deal.status == 'active'
        assert deal.fulfiller_id == second_user.id
        assert mark_done(deal, second_user)[0] is True
        assert deal.status == 'awaiting_confirmation'
        assert deal.auto_release_at is not None
        # Poster confirms first, then the fulfiller — release on the
        # second confirmation.
        assert confirm_deal(deal, sample_user)[0] is True
        assert deal.status == 'awaiting_confirmation'
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture') as capture, \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_deal_1')) as tc:
            ok, _msg = confirm_deal(deal, second_user)
        assert ok is True
        assert capture.called
        assert tc.called
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout is not None
        assert payout.amount == Decimal('91.96')
        assert payout.platform_fee == Decimal('4.84')
        # The transfer is created but not settled yet: the payout is
        # 'processing' and the deal is NOT complete until Stripe
        # reports transfer.paid.
        assert payout.status == 'processing'
        assert deal.status == 'awaiting_confirmation'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_deal_1'))
        db.session.commit()
        assert payout.status == 'completed'
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'

    def test_transfer_failed_marks_payout_failed(
            self, app, sample_user, second_user):
        """A transfer Stripe reports failed (or reversed) fails the
        DealPayout — it never sits in 'processing' forever."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        confirm_deal(deal, sample_user)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_deal_fail')):
            ok, _msg = confirm_deal(deal, second_user)
        assert ok is True
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout.status == 'processing'
        handle_transfer_event(
            'transfer.failed', SimpleNamespace(id='tr_deal_fail'))
        db.session.commit()
        assert payout.status == 'failed'
        assert payout.failure_reason is not None
        # A failed payout is NOT terminal: the deal stays in
        # awaiting_confirmation so the failed payout can still be
        # retried (sweep, onboarding hook, or the payouts page) —
        # completing here would strand the money owed.
        assert deal.status == 'awaiting_confirmation'
        assert deal.payment_status != 'released'

    def test_transfer_reversed_marks_payout_failed(
            self, app, sample_user, second_user):
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        confirm_deal(deal, sample_user)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_deal_rev')):
            ok, _msg = confirm_deal(deal, second_user)
        assert ok is True
        handle_transfer_event(
            'transfer.reversed', SimpleNamespace(id='tr_deal_rev'))
        db.session.commit()
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout.status == 'failed'

    def test_take_own_deal_refused(self, app, sample_user):
        deal = _make_deal(sample_user)
        ok, _msg = take_deal(deal, sample_user)
        assert ok is False

    def test_fund_free_deal_goes_live(self, app, sample_user):
        deal = _make_deal(sample_user, status='draft',
                          payment_status='unsecured', price=0)
        assert fund_deal(deal, None, None) is None
        assert deal.status == 'held'

    def test_fund_paid_deal_creates_manual_capture_session(
            self, app, sample_user):
        _set_stripe_keys()
        deal = _make_deal(sample_user, status='draft',
                          payment_status='unsecured', price=100)
        session = SimpleNamespace(url='https://checkout.stripe.test/x')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            url = fund_deal(deal, 'https://paid2match.work/ok',
                            'https://paid2match.work/cancel')
        assert url == 'https://checkout.stripe.test/x'
        kwargs = create.call_args.kwargs
        assert kwargs['payment_intent_data'] == {'capture_method': 'manual'}
        assert kwargs['metadata'] == {'deal_id': deal.id}
        assert f'deal-{deal.id}-' in kwargs['idempotency_key']

    def test_dispute_freezes_release(self, app, sample_user, second_user):
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        dispute, error = open_dispute(deal, sample_user, 'Work was not done properly at all.')
        assert error is None
        assert dispute is not None
        assert deal.status == 'disputed'
        ok, msg = release_deal_escrow(deal, require_both=False)
        assert ok is False
        assert 'dispute' in msg.lower()

    def test_dispute_dismissed_returns_to_confirmation(
            self, app, sample_user, second_user, sample_admin):
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        dispute, _err = open_dispute(deal, sample_user, 'Work was not done properly at all.')
        ok, _msg = resolve_dispute(dispute, sample_admin, 'dismissed', 'No fault found.')
        assert ok is True
        assert deal.status == 'awaiting_confirmation'
        assert dispute.status == 'resolved'

    def test_dispute_upheld_refunds(self, app, sample_user, second_user,
                                     sample_admin):
        _set_stripe_keys()
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        dispute, _err = open_dispute(deal, sample_user, 'Work was not done properly at all.')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.Refund.create',
                   return_value=SimpleNamespace(id='re_1')), \
             _mock_transfer_list_empty():
            ok, _msg = resolve_dispute(dispute, sample_admin, 'upheld', 'Refund the poster.')
        assert ok is True
        assert deal.status == 'refunded'
        assert deal.payment_status == 'refunded'

    def test_non_arbiter_cannot_resolve(self, app, sample_user, second_user,
                                         third_user):
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        dispute, _err = open_dispute(deal, sample_user, 'Work was not done properly at all.')
        ok, _msg = resolve_dispute(dispute, third_user, 'dismissed')
        assert ok is False

    def test_cancel_releases_uncaptured_hold(
            self, app, sample_user):
        _set_stripe_keys()
        deal = _make_deal(sample_user, price=100)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            ok, _msg = cancel_deal(deal, sample_user)
        assert ok is True
        assert deal.status == 'cancelled'
        assert cancel.called

    def test_auto_release_sweep(self, app, sample_user, second_user):
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        # Push the clock past the auto-release time.
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_auto')):
            released = auto_release_sweep()
        assert deal.id in released
        # The sweep starts the release; the deal only completes once
        # Stripe reports transfer.paid.
        assert deal.status == 'awaiting_confirmation'
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout.status == 'processing'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_auto'))
        db.session.commit()
        assert deal.status == 'completed'

    def test_auto_release_skips_disputed(self, app, sample_user, second_user):
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        open_dispute(deal, sample_user, 'Work was not done properly at all.')
        released = auto_release_sweep()
        assert released == []
        assert deal.status == 'disputed'

    def test_connect_not_ready_blocks_transfer(
            self, app, sample_user, second_user):
        _set_stripe_keys()
        # No Connect account at all for the payee.
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        deal.buyer_confirmed = True
        deal.seller_confirmed = True
        ok, msg = release_deal_escrow(deal)
        assert ok is False
        assert 'payout setup' in msg


# ---------------------------------------------------------------------------
# Reviews (double-blind, 14-day reveal) + trust wiring
# ---------------------------------------------------------------------------

class TestDealReviews:
    def test_double_blind_reveal(self, app, sample_user, second_user):
        deal = _make_deal(sample_user, price=100, status='completed')
        r1 = DealReview(
            deal_id=deal.id, reviewer_id=sample_user.id,
            reviewee_id=second_user.id, reviewee_role='seller',
            rating_primary=5, rating_secondary=4)
        db.session.add(r1)
        db.session.commit()
        assert r1.is_revealed() is False
        r2 = DealReview(
            deal_id=deal.id, reviewer_id=second_user.id,
            reviewee_id=sample_user.id, reviewee_role='buyer',
            rating_primary=5, rating_secondary=5)
        db.session.add(r2)
        db.session.commit()
        assert maybe_reveal_deal_reviews(deal.id) is True
        assert revealed_deal_reviews_for_user(second_user.id) != []
        assert revealed_deal_reviews_for_user(sample_user.id) != []

    def test_deal_reviews_feed_trust(self, app, sample_user, second_user):
        from utils.trust import ratings_summary
        deal = _make_deal(sample_user, price=100, status='completed')
        for reviewer, reviewee in ((sample_user, second_user),
                                   (second_user, sample_user)):
            db.session.add(DealReview(
                deal_id=deal.id, reviewer_id=reviewer.id,
                reviewee_id=reviewee.id, reviewee_role='seller',
                rating_primary=5, rating_secondary=5))
        db.session.commit()
        avg, count, _positive = ratings_summary(second_user.id)
        assert count == 1
        assert avg == 5.0


# ---------------------------------------------------------------------------
# Board, detail, draft-first post, group space, banned list
# ---------------------------------------------------------------------------

class TestDealRoutes:
    def test_board_hides_drafts(self, app, client, sample_user):
        _make_deal(sample_user, status='draft', payment_status='unsecured',
                   title='Hidden draft deal')
        visible = _make_deal(sample_user, status='held',
                             title='Visible held deal')
        resp = client.get('/deals/')
        assert resp.status_code == 200
        assert b'Visible held deal' in resp.data
        assert b'Hidden draft deal' not in resp.data
        assert visible.url_slug.encode() in resp.data

    def test_board_filters(self, app, client, sample_user):
        _make_deal(sample_user, price=100, title='Expensive gig deal',
                   category='home_services')
        _make_deal(sample_user, price=0, title='Free gig deal here',
                   category='cleaning')
        resp = client.get('/deals/?kind=gig&max_price=50')
        assert b'Free gig deal here' in resp.data
        assert b'Expensive gig deal' not in resp.data
        resp = client.get('/deals/?place=Nowhere')
        assert b'Expensive gig deal' not in resp.data

    def test_detail_shows_protection_explainer(
            self, app, client, sample_user):
        deal = _make_deal(sample_user)
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Stripe authorizes the card' in resp.data
        assert b'91.96' in resp.data  # seller keeps on $100

    def test_draft_first_post_flow(
            self, app, client, sample_user, login_as):
        # Anonymous submit: no deal created, draft stashed, sent to
        # sign in with next=/deals/post?draft=1.
        resp = client.post('/deals/post', data={
            'kind': 'gig', 'category': 'cleaning',
            'title': 'Deep clean my apartment',
            'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
            'price': '80', 'currency': 'CAD', 'attestation': 'y',
        })
        assert resp.status_code == 302
        assert '/auth/login' in resp.location
        assert 'draft%3D1' in resp.location
        assert Deal.query.count() == 0
        # Sign in and come back: the draft is restored.
        login_as(client, 'testuser@example.com')
        resp = client.get('/deals/post?draft=1')
        assert resp.status_code == 200
        assert b'Deep clean my apartment' in resp.data
        # Publish: a paid deal goes to fund it.
        resp = client.post('/deals/post', data={
            'kind': 'gig', 'category': 'cleaning',
            'title': 'Deep clean my apartment',
            'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
            'price': '80', 'currency': 'CAD', 'attestation': 'y',
        })
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal is not None
        assert deal.status == 'draft'
        assert '/deals/' in resp.location and '/fund' in resp.location

    def test_post_offers_referral_gig_sale_and_deposit(
            self, app, client, sample_user, monkeypatch):
        """Phase 4 unlocks group_buy in the post kind selector (gig +
        referral + sale + deposit + group_buy); Phase 5 unlocks
        milestone — the Phase 5 audit DISABLED milestone posting
        again while the money-movement redesign was built, and the
        redesign's re-audit flipped the flag back ON; Phase 6
        unlocks event and collection. With the flag off, milestone
        is absent again (the kill-switch still works)."""
        resp = client.get('/deals/post')
        assert resp.status_code == 200
        assert b'value="gig"' in resp.data
        assert b'value="referral"' in resp.data
        assert b'value="sale"' in resp.data
        assert b'value="deposit"' in resp.data
        assert b'value="group_buy"' in resp.data
        assert b'value="event"' in resp.data
        assert b'value="collection"' in resp.data
        assert b'value="milestone"' in resp.data
        import utils.deals as deal_engine
        monkeypatch.setattr(
            deal_engine, 'MILESTONE_POSTING_ENABLED', False)
        resp = client.get('/deals/post')
        assert resp.status_code == 200
        assert b'value="milestone"' not in resp.data

    def test_banned_keyword_refused(self, app, client, sample_user,
                                    login_as):
        login_as(client, 'testuser@example.com')
        resp = client.post('/deals/post', data={
            'kind': 'sale', 'category': 'electronics',
            'title': 'Selling a firearm, barely used',
            'description': 'A barely used firearm for sale, cheap.',
            'price': '500', 'currency': 'CAD', 'attestation': 'y',
        })
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'prohibited' in resp.data.lower()

    def test_attestation_required(self, app, client, sample_user, login_as):
        login_as(client, 'testuser@example.com')
        resp = client.post('/deals/post', data={
            'kind': 'gig', 'category': 'cleaning',
            'title': 'Deep clean my apartment',
            'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
            'price': '80', 'currency': 'CAD',
        })
        assert resp.status_code == 200
        assert Deal.query.count() == 0

    def test_take_mark_done_confirm_via_routes(
            self, app, client, sample_user, second_user, login_as):
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, price=100)
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take')
        assert resp.status_code == 302
        assert db.session.get(Deal, deal.id).status == 'active'
        resp = client.post(f'/deals/{deal.id}/mark-done')
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        login_as(client, 'testuser@example.com')
        client.post(f'/deals/{deal.id}/confirm')
        login_as(client, 'second@example.com')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_route')):
            client.post(f'/deals/{deal.id}/confirm')
        # Transfer created, not settled: still awaiting confirmation.
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_route'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    def test_deal_message_thread(self, app, client, sample_user,
                                 second_user, login_as):
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        db.session.commit()
        login_as(client, 'testuser@example.com')
        resp = client.post(f'/deals/{deal.id}/message', data={
            'content': 'Hi, when can you start?'})
        assert resp.status_code == 302
        assert Message.query.filter_by(deal_id=deal.id).count() == 1


class TestDealWebhook:
    def test_deal_checkout_marks_secured(self, app, client, sample_user):
        _set_stripe_keys()
        deal = _make_deal(sample_user, status='draft',
                          payment_status='unsecured', price=100)
        event = {
            'id': 'evt_deal_1',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': 'cs_deal_1',
                'payment_intent': 'pi_deal_test',
                'metadata': {'deal_id': deal.id},
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            resp = client.post(
                '/bounties/stripe-webhook', data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'})
        assert resp.status_code == 200
        refreshed = db.session.get(Deal, deal.id)
        assert refreshed.payment_status == 'secured'
        assert refreshed.status == 'held'
        assert refreshed.stripe_payment_intent == 'pi_deal_test'

    def test_bounty_webhook_still_works(self, app, client, sample_user):
        # The deal branch must not swallow bounty checkouts.
        from models.bounty import Bounty
        _set_stripe_keys()
        bounty = Bounty(
            poster_id=sample_user.id, title='Need a plumber here',
            description='x' * 60, bounty_type='recruitment',
            bounty_direction='seeking_opportunity', reward_amount=100,
            status='open', payment_status='unsecured')
        db.session.add(bounty)
        db.session.commit()
        event = {
            'id': 'evt_bounty_deal_1',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': 'cs_bounty_1',
                'payment_intent': 'pi_bounty_test',
                'metadata': {'bounty_id': bounty.id},
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            resp = client.post(
                '/bounties/stripe-webhook', data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'})
        assert resp.status_code == 200
        assert db.session.get(Bounty, bounty.id).payment_status == 'secured'


class TestGroupSpace:
    def _make_group(self, admin, code='testgroup'):
        group = Group(name='Test Group', code=code, admin_id=admin.id)
        db.session.add(group)
        db.session.commit()
        return group

    def test_space_board_is_public(self, app, client, sample_user,
                                   second_user):
        group = self._make_group(sample_user)
        _make_deal(sample_user, price=100, group_id=group.id,
                   title='Group gig deal here')
        resp = client.get(f'/join/{group.code}/space')
        assert resp.status_code == 200
        assert b'Group gig deal here' in resp.data
        assert b'Admin dashboard' not in resp.data

    def test_space_admin_dashboard_gated(self, app, client, sample_user,
                                         second_user, login_as):
        group = self._make_group(sample_user)
        deal = _make_deal(sample_user, price=100, group_id=group.id,
                          title='Group gig deal here')
        # A completed SELLER payout is the seller's money, not the
        # admin's — it must not count as admin earnings.
        seller_payout = DealPayout(
            deal_id=deal.id, recipient_id=second_user.id, kind='seller',
            gross_amount=100, platform_fee=Decimal('4.84'),
            amount=Decimal('91.96'), status='completed')
        db.session.add(seller_payout)
        # Only a completed group_admin payout to the group admin
        # counts.
        admin_payout = DealPayout(
            deal_id=deal.id, recipient_id=sample_user.id,
            kind='group_admin',
            gross_amount=Decimal('14.52'), platform_fee=Decimal('0'),
            amount=Decimal('14.52'), status='completed')
        db.session.add(admin_payout)
        db.session.commit()
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/join/{group.code}/space')
        assert resp.status_code == 200
        assert b'Admin dashboard' in resp.data
        assert b'14.52' in resp.data
        assert b'91.96' not in resp.data
        # A non-admin member sees the board only.
        login_as(client, 'second@example.com')
        resp = client.get(f'/join/{group.code}/space')
        assert b'Admin dashboard' not in resp.data

    def test_space_404_for_bad_code(self, app, client):
        assert client.get('/join/nope/space').status_code == 404


# ---------------------------------------------------------------------------
# /help explainer + translations + digest unsubscribe
# ---------------------------------------------------------------------------

class TestDealHelpAndI18n:
    def test_help_has_deal_explainer(self, app, client):
        resp = client.get('/help')
        assert resp.status_code == 200
        assert b'Protected Deals' in resp.data
        assert b'Stripe authorizes the card' in resp.data
        assert b'91.96' in resp.data
        assert b'Weapons' in resp.data

    def test_deal_strings_translated(self, app):
        from babel.messages.pofile import read_po
        from babel.messages.mofile import read_mo
        # read_mo returns plural ids as lists (unhashable) while
        # read_po returns tuples — normalize both to str for the
        # comparison; the wrap-drop check is on the long strings.
        def _catalog(reader, path):
            with open(path, 'rb') as f:
                return {
                    str(m.id): m.string
                    for m in reader(f)
                    if m.id and isinstance(m.id, str)
                }
        for lang in ('fr', 'es'):
            po_path = f'translations/{lang}/LC_MESSAGES/messages.po'
            mo_path = f'translations/{lang}/LC_MESSAGES/messages.mo'
            po = _catalog(read_po, po_path)
            mo = _catalog(read_mo, mo_path)
            # .po and .mo must agree exactly (Babel drops spaces at
            # wrap joins — a grep misses it; this equality check
            # catches it).
            assert po == mo, f'{lang}: .po and .mo disagree'
            for msgid in (
                'Stripe authorizes the card at checkout through '
                'Stripe Connect — the payment is not captured until '
                'both sides confirm. If anything goes wrong, open a '
                'dispute before confirming: capture stays frozen '
                'while an admin reviews. Card authorizations '
                'typically last about 7 days and can expire sooner '
                'depending on the card. If one expires, the funds '
                'are released and the payment must be authorized '
                'again. Paid2Match is software, not an escrow '
                'service.',
                'Protected Deals',
            ):
                assert msgid in po, f'{lang}: missing {msgid!r}'
                assert po[msgid], f'{lang}: untranslated {msgid!r}'
                assert po[msgid] != msgid, f'{lang}: {msgid!r} not translated'

    def test_digest_unsubscribe_flow(self, app, client, sample_user):
        from models.user import User
        from utils.digest import (
            build_digest, digest_recipients, digest_unsubscribe_token,
        )
        assert any(u.id == sample_user.id for u in digest_recipients())
        with app.test_request_context(base_url='https://paid2match.work'):
            user = db.session.get(User, sample_user.id)
            _subject, body = build_digest(user)
            assert 'unsubscribe' in body.lower()
            assert 'no unsubscribe yet' not in body.lower()
            token = digest_unsubscribe_token(user)
        resp = client.get(f'/digest/unsubscribe?token={token}')
        assert resp.status_code == 302
        user = db.session.get(User, sample_user.id)
        assert user.digest_unsubscribed is True
        assert not any(u.id == sample_user.id for u in digest_recipients())
        # A tampered token is refused.
        assert client.get('/digest/unsubscribe?token=bogus').status_code == 400


# ---------------------------------------------------------------------------
# Phase 0 audit fixes — regression tests (one per MUST item)
# ---------------------------------------------------------------------------

def _make_group(admin, code='fixgroup', referrer_share_pct=80):
    group = Group(name='Fix Group', code=code, admin_id=admin.id,
                  referrer_share_pct=referrer_share_pct)
    db.session.add(group)
    db.session.commit()
    return group


def _mock_transfers(*ids):
    """Patch stripe.Transfer.create to hand out the given transfer
    ids in order."""
    return patch('stripe.Transfer.create', side_effect=[
        SimpleNamespace(id=tid) for tid in ids
    ])


def _mock_transfer_list_empty():
    """Patch stripe.Transfer.list to report no transfers at all —
    the refund guard's 'nothing drew on this charge' answer, for
    tests using the plain _mock_pi mocks (which do not run
    _RealisticStripe). Without it the guard would call the real
    Stripe API."""
    return patch('stripe.Transfer.list',
                 return_value=SimpleNamespace(data=[], has_more=False))


class _RealisticStripe:
    """A Stripe mock that behaves like REAL Stripe for
    PaymentIntents — the mock the Phase 5 tests used did not,
    which is how audit M1 slipped through:

    * A PaymentIntent captures ONCE. A capture (full or partial)
      succeeds the PI and auto-releases the remainder — a second
      capture attempt RAISES (real Stripe: the PI is already
      succeeded). ensure_captured's succeeded-shortcut returns
      success without calling capture, so a code path that
      captures from an already-succeeded PI must be caught by
      asserting on ``capture_calls`` (never 2 for one PI).
    * A transfer cannot exceed the charge's remaining balance:
      captured minus Stripe's fee (2.9% + $0.30 on the captured
      amount) minus prior transfers. The old M1 failure was
      exactly this: step 2's transfer asked 4584c against a
      charge with 241c left.
    * Cancel works only from requires_capture; a succeeded PI
      cannot be cancelled (refund it instead).
    * PaymentIntent.retrieve reports ``amount`` (authorized) and
      ``amount_received`` (captured) like real Stripe — the
      release's crash-healing check compares amount_received to
      the step amount.
    * Transfer.create honors idempotency keys like real Stripe:
      the same key returns the SAME transfer without moving money
      twice — the concurrent-release guard relies on it.
    * Transfer.retrieve returns a recorded transfer (metadata
      included) for the orphan-transfer reconciliation path.
    * Transfer.list returns the recorded transfers, most recent
      first, for the refund guard (charge_transferred_cents) —
      real Stripe has no source_transaction filter on the list,
      so the guard matches client-side. Transfers carry
      ``amount_reversed`` (0 unless a test marks a reversal), so
      the guard can tell a transfer that drew on the charge from
      one whose money came back.
    * PaymentIntent.retrieve reports ``latest_charge`` as the
      charge id behind the PI (``ch_<pi id>``) — real Stripe
      records the CHARGE id as a transfer's source_transaction,
      while this codebase passes the PI id; the guard matches
      both.

    Use as a context manager — it patches
    stripe.PaymentIntent.retrieve/capture/cancel,
    stripe.Transfer.create/retrieve/list and stripe.Refund.create,
    and yields itself so the test can read capture_calls /
    transfers / cancel_calls / refunds afterwards.
    """

    # Class-level sequences: transfer (and refund) ids must be
    # unique across mock instances in one test — the lifecycle
    # test releases step 1 under one instance and step 2 under
    # another, and handle_transfer_event looks payouts up BY
    # transfer id. Two 'tr_real_1's would make the second
    # transfer.paid event re-mark payout 1 and leave payout 2
    # processing forever (deal never completes).
    _transfer_seq = 0
    _refund_seq = 0

    def __init__(self):
        self.pis = {}  # pi_id -> dict(status, authorized, captured)
        self.capture_calls = []  # (pi_id, amount_cents or None)
        self.transfers = []  # dicts: id, amount, source, destination
        self._transfer_keys = {}  # idempotency_key -> transfer dict
        self.cancel_calls = []
        self.refunds = []  # dicts: id, payment_intent, amount
        self._patches = []

    def add_pi(self, pi_id, authorized_cents):
        """Register a manual-capture hold for authorized_cents."""
        self.pis[pi_id] = {
            'status': 'requires_capture',
            'authorized': int(authorized_cents),
            'captured': 0,
            'transferred': 0,
        }

    def set_pi_status(self, pi_id, status, captured_cents=0):
        """Force a PI into a state (expiry / already-captured
        setups): 'canceled', or 'succeeded' with the amount that
        was captured."""
        pi = self.pis.setdefault(pi_id, {
            'status': 'requires_capture', 'authorized': 0,
            'captured': 0, 'transferred': 0})
        pi['status'] = status
        pi['captured'] = int(captured_cents)

    def expire_pi(self, pi_id):
        """The hold died at Stripe (the ~7-day auth window)."""
        self.set_pi_status(pi_id, 'canceled')

    def __enter__(self):
        self._patches = [
            patch('stripe.PaymentIntent.retrieve',
                  side_effect=self.retrieve),
            patch('stripe.PaymentIntent.capture',
                  side_effect=self.capture),
            patch('stripe.PaymentIntent.cancel',
                  side_effect=self.cancel),
            patch('stripe.Transfer.create',
                  side_effect=self.transfer_create),
            patch('stripe.Transfer.retrieve',
                  side_effect=self.transfer_retrieve),
            patch('stripe.Transfer.list',
                  side_effect=self.transfer_list),
            patch('stripe.Refund.create',
                  side_effect=self.refund_create),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()
        self._patches = []
        return False

    # -- PaymentIntent ------------------------------------------------

    def retrieve(self, pi_id):
        pi = self.pis.get(pi_id)
        if pi is None:
            # A PI the test never registered: treat it as a fresh
            # manual-capture hold (the authorized amount is
            # unknown, so the capture amount is what counts).
            pi = self.pis[pi_id] = {
                'status': 'requires_capture', 'authorized': None,
                'captured': 0, 'transferred': 0}
        return SimpleNamespace(
            id=pi_id, status=pi['status'],
            amount=pi['authorized'],
            amount_received=pi['captured'],
            latest_charge=f'ch_{pi_id}')

    def capture(self, pi_id, amount_to_capture=None):
        pi = self.pis.get(pi_id)
        if pi is None or pi['status'] != 'requires_capture':
            raise stripe.error.InvalidRequestError(
                f'PaymentIntent {pi_id} cannot be captured: its '
                f'status is '
                f'{pi["status"] if pi else "unknown"} — a '
                'PaymentIntent captures only once.',
                None)
        amount = (int(amount_to_capture) if amount_to_capture
                  is not None else pi['authorized'])
        if amount is None:
            raise stripe.error.InvalidRequestError(
                f'PaymentIntent {pi_id} has no authorized amount '
                'to capture.',
                None)
        self.capture_calls.append((pi_id, amount))
        pi['captured'] = amount
        pi['status'] = 'succeeded'
        return SimpleNamespace(id=pi_id, status='succeeded')

    def cancel(self, pi_id):
        pi = self.pis.get(pi_id)
        if pi is None or pi['status'] == 'succeeded':
            raise stripe.error.InvalidRequestError(
                f'PaymentIntent {pi_id} cannot be cancelled: it '
                'was already captured.',
                None)
        self.cancel_calls.append(pi_id)
        if pi is not None:
            pi['status'] = 'canceled'
        return SimpleNamespace(id=pi_id, status='canceled')

    # -- Transfers / refunds ------------------------------------------

    def _stripe_fee_cents(self, captured_cents):
        """2.9% + $0.30 on the captured amount, half-up."""
        return int(
            (Decimal(captured_cents) * Decimal('0.029')
             + Decimal('30')).quantize(
                Decimal('1'), rounding=ROUND_HALF_UP))

    def transfer_create(self, amount, currency, destination,
                        source_transaction=None, metadata=None,
                        idempotency_key=None):
        # Real Stripe replays the original transfer for a repeated
        # idempotency key instead of moving the money twice.
        if (idempotency_key is not None
                and idempotency_key in self._transfer_keys):
            prior = self._transfer_keys[idempotency_key]
            return SimpleNamespace(id=prior['id'])
        pi = self.pis.get(source_transaction)
        if pi is None or pi['status'] != 'succeeded':
            raise stripe.error.InvalidRequestError(
                'Transfer source charge is not a captured payment.',
                None)
        remaining = (pi['captured']
                     - self._stripe_fee_cents(pi['captured'])
                     - pi['transferred'])
        if int(amount) > remaining:
            raise stripe.error.InvalidRequestError(
                f'Transfer of {amount} exceeds the charge balance '
                f'({remaining} available).',
                None)
        pi['transferred'] += int(amount)
        _RealisticStripe._transfer_seq += 1
        tr_id = f'tr_real_{_RealisticStripe._transfer_seq}'
        transfer = {
            'id': tr_id, 'amount': int(amount),
            'source': source_transaction,
            'destination': destination,
            'metadata': metadata or {},
            'amount_reversed': 0,
        }
        self.transfers.append(transfer)
        if idempotency_key is not None:
            self._transfer_keys[idempotency_key] = transfer
        return SimpleNamespace(id=tr_id)

    def transfer_retrieve(self, tr_id):
        """Retrieve a recorded transfer (metadata included), as
        the orphan-transfer reconciliation does — an unknown id
        raises like real Stripe."""
        for t in self.transfers:
            if t['id'] == tr_id:
                return SimpleNamespace(
                    id=t['id'], amount=t['amount'],
                    metadata=t['metadata'],
                    destination=t['destination'],
                    source_transaction=t['source'])
        raise stripe.error.InvalidRequestError(
            f'Transfer {tr_id} not found.', None)

    def transfer_list(self, limit=100, starting_after=None, **kwargs):
        """List recorded transfers, most recent first, like real
        Stripe's Transfer.list — no source_transaction filter
        (real Stripe has none), so the caller matches client-side.
        Honors starting_after for the guard's page walk; the
        whole test ledger always fits one page (has_more False)."""
        ordered = list(reversed(self.transfers))
        if starting_after is not None:
            skip = 0
            for i, t in enumerate(ordered):
                if t['id'] == starting_after:
                    skip = i + 1
                    break
            ordered = ordered[skip:]
        page = ordered[:int(limit)]
        return SimpleNamespace(
            object='list', data=[
                SimpleNamespace(
                    id=t['id'], amount=t['amount'],
                    source_transaction=t['source'],
                    amount_reversed=t.get('amount_reversed', 0),
                    metadata=t['metadata'],
                    destination=t['destination'])
                for t in page],
            has_more=len(ordered) > len(page))

    def refund_create(self, payment_intent, amount,
                      idempotency_key=None):
        pi = self.pis.get(payment_intent)
        if pi is None or pi['status'] != 'succeeded':
            raise stripe.error.InvalidRequestError(
                'Only a captured payment can be refunded.',
                None)
        _RealisticStripe._refund_seq += 1
        re_id = f're_real_{_RealisticStripe._refund_seq}'
        self.refunds.append({
            'id': re_id, 'payment_intent': payment_intent,
            'amount': int(amount)})
        return SimpleNamespace(id=re_id)

    # -- assertions ----------------------------------------------------

    def capture_count(self, pi_id):
        """How many times this PI was captured (must be 0 or 1)."""
        return sum(1 for pi, _ in self.capture_calls if pi == pi_id)

    def captured_amount(self, pi_id):
        """The amount captured from this PI, or None."""
        for pi, amount in self.capture_calls:
            if pi == pi_id:
                return amount
        return None


class TestPhase0MustFixes:
    def test_gig_with_reward_accepted_at_form(
            self, app, client, sample_user, login_as):
        """Phase 1 lifts the Phase 0 rejection: a gig may carry a
        referral reward (the referrer-attachment flow pays it)."""
        login_as(client, 'testuser@example.com')
        resp = client.post('/deals/post', data={
            'kind': 'gig', 'category': 'cleaning',
            'title': 'Deep clean my apartment',
            'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
            'price': '80', 'referral_reward': '50', 'currency': 'CAD',
            'attestation': 'y',
        })
        assert resp.status_code == 302
        assert Deal.query.count() == 1
        deal = Deal.query.first()
        assert deal.referral_reward == Decimal('50')

    def test_gig_with_reward_funds_but_sale_with_reward_rejected(
            self, app, sample_user):
        """Phase 1: fund_deal funds a rewarded gig (hold = price +
        reward); a kind with no referrer flow (sale) still raises."""
        _set_stripe_keys()
        deal = _make_deal(sample_user, kind='gig', price=100,
                          referral_reward=50)
        session = SimpleNamespace(url='https://checkout.stripe.test/x')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            url = fund_deal(deal, 'https://paid2match.work/ok',
                            'https://paid2match.work/cancel')
        assert url == 'https://checkout.stripe.test/x'
        line_item = create.call_args.kwargs['line_items'][0]
        assert line_item['price_data']['unit_amount'] == 15000
        sale = _make_deal(sample_user, kind='sale', price=100,
                          referral_reward=50,
                          title='Used bike for sale here')
        with pytest.raises(ValueError):
            fund_deal(sale, 'https://paid2match.work/ok',
                      'https://paid2match.work/cancel')

    def test_referral_deal_still_pays_out(
            self, app, sample_user, second_user):
        """A referral-kind deal (the only kind that carries a reward
        in Phase 0) still pays its referrer out."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, kind='referral', price=100)
        assert take_deal(deal, second_user)[0] is True
        assert deal.referrer_id == second_user.id
        mark_done(deal, second_user)
        confirm_deal(deal, sample_user)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_ref_kind'):
            ok, _msg = confirm_deal(deal, second_user)
        assert ok is True
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='referral').first()
        assert payout is not None
        assert payout.amount == Decimal('91.96')
        assert payout.platform_fee == Decimal('4.84')
        assert payout.status == 'processing'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_ref_kind'))
        db.session.commit()
        assert payout.status == 'completed'
        assert deal.status == 'completed'

    def test_partial_release_strands_nothing(
            self, app, sample_user, second_user, third_user):
        """Group referral deal: the admin has not finished Connect
        onboarding, so their share waits — the deal must NOT
        complete, and onboarding completion + retry must pay the
        admin and complete the deal."""
        _set_stripe_keys()
        _connect_account(second_user)  # the referrer is ready
        # third_user is the group admin — no Connect account yet.
        group = _make_group(third_user, code='strandgroup')
        deal = _make_deal(sample_user, kind='referral', price=100,
                          group_id=group.id)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        confirm_deal(deal, sample_user)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_strand_ref'):
            ok, msg = confirm_deal(deal, second_user)
        assert ok is True
        assert 'waiting on their payout setup' in msg
        # The referrer's transfer is in flight; the admin's share
        # waits; the deal is NOT complete.
        referrer_payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='referral').first()
        admin_payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='group_admin').first()
        assert referrer_payout.status == 'processing'
        assert admin_payout.status == 'pending'
        assert 'payout setup' in (admin_payout.failure_reason or '')
        assert deal.status == 'awaiting_confirmation'
        assert deal.payment_status != 'released'
        # The admin finishes onboarding: the retry pays them.
        _connect_account(third_user, acct='acct_deal_test_admin')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_strand_admin'):
            results = retry_deal_payouts(third_user.id)
        assert len(results) == 1
        assert results[0][0] == deal.id
        assert results[0][1] is True
        assert admin_payout.status == 'processing'
        assert deal.status == 'awaiting_confirmation'
        # Both transfers settle: the deal completes.
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_strand_ref'))
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_strand_admin'))
        db.session.commit()
        assert referrer_payout.status == 'completed'
        assert admin_payout.status == 'completed'
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'

    def test_release_due_deals_command(
            self, app, runner, sample_user, second_user):
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_cli_1'):
            result = runner.invoke(args=['release-due-deals'])
        assert result.exit_code == 0
        assert 'Auto-released 1 deal(s).' in result.output
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout is not None
        assert payout.status == 'processing'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_cli_1'))
        db.session.commit()
        assert deal.status == 'completed'

    def test_refund_fails_closed_when_stripe_unreachable(
            self, app, sample_user):
        _set_stripe_keys()
        deal = _make_deal(sample_user, price=100)
        with patch('stripe.PaymentIntent.retrieve',
                   side_effect=stripe.error.StripeError('boom')):
            ok, msg = refund_deal(deal)
        assert ok is False
        assert deal.status == 'held'
        assert deal.payment_status == 'secured'

    def test_failed_upheld_refund_leaves_dispute_open(
            self, app, sample_user, second_user, sample_admin):
        _set_stripe_keys()
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        dispute, _err = open_dispute(
            deal, sample_user, 'Work was not done properly at all.')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.Refund.create',
                   side_effect=stripe.error.StripeError('declined')), \
             _mock_transfer_list_empty():
            ok, _msg = resolve_dispute(
                dispute, sample_admin, 'upheld', 'Refund the poster.')
        assert ok is False
        assert dispute.status == 'open'
        assert dispute.outcome is None
        assert dispute.resolved_by_id is None
        assert deal.status == 'disputed'
        assert deal.payment_status == 'secured'

    def test_failed_upheld_refund_does_not_commit_via_route(
            self, app, client, sample_user, second_user, sample_admin,
            login_as):
        _set_stripe_keys()
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        dispute, _err = open_dispute(
            deal, sample_user, 'Work was not done properly at all.')
        db.session.commit()
        login_as(client, 'admin@example.com')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.Refund.create',
                   side_effect=stripe.error.StripeError('declined')), \
             _mock_transfer_list_empty():
            resp = client.post(
                f'/deals/disputes/{dispute.id}/resolve',
                data={'outcome': 'upheld', 'resolution': 'Refund.'})
        assert resp.status_code == 302
        assert db.session.get(DealDispute, dispute.id).status == 'open'
        assert db.session.get(Deal, deal.id).status == 'disputed'

    def test_group_admin_who_took_gig_cannot_resolve(
            self, app, sample_user, second_user, third_user, sample_admin):
        group = _make_group(third_user, code='arbgroup')
        deal = _make_deal(sample_user, price=100, group_id=group.id)
        take_deal(deal, third_user)  # the group admin takes the gig
        mark_done(deal, third_user)
        dispute, _err = open_dispute(
            deal, sample_user, 'Work was not done properly at all.')
        assert can_resolve_deal_dispute(deal, third_user) is False
        ok, _msg = resolve_dispute(dispute, third_user, 'dismissed')
        assert ok is False
        assert dispute.status == 'open'
        # A site admin who is not a party can still resolve it.
        ok, _msg = resolve_dispute(dispute, sample_admin, 'dismissed')
        assert ok is True
        assert deal.status == 'awaiting_confirmation'

    def test_dismissed_dispute_resets_clock_and_confirmations(
            self, app, sample_user, second_user, sample_admin):
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        deal.buyer_confirmed = True
        deal.seller_confirmed = True
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        dispute, _err = open_dispute(
            deal, sample_user, 'Work was not done properly at all.')
        ok, _msg = resolve_dispute(
            dispute, sample_admin, 'dismissed', 'No fault found.')
        assert ok is True
        assert deal.status == 'awaiting_confirmation'
        assert deal.buyer_confirmed is False
        assert deal.seller_confirmed is False
        # Fresh window: a gig gets 3 days from dismissal.
        assert deal.auto_release_at > utc_now() + timedelta(days=2)

    def test_founding_referrer_group_referral_split(
            self, app, sample_user, second_user, third_user):
        group = _make_group(third_user, code='foundgroup')
        deal = _make_deal(sample_user, kind='referral', price=100,
                          group_id=group.id, referrer_id=third_user.id)
        # A non-founding referrer: 80 / 15 / 5 of the $96.80 base.
        referrer, admin, platform = compute_deal_referral_split(deal, 100)
        assert referrer == Decimal('77.44')
        assert admin == Decimal('14.52')
        assert platform == Decimal('4.84')
        # A founding referrer inside their window: 85 / 15 / 0.
        # (Re-fetch in this session: the fixture user belongs to the
        # fixture's popped app context, so mutating it directly
        # would not persist.)
        from models.user import User
        founder = db.session.get(User, second_user.id)
        founder.founding_referrer = True
        db.session.commit()
        deal.referrer_id = founder.id
        referrer, admin, platform = compute_deal_referral_split(deal, 100)
        assert referrer == Decimal('82.28')
        assert admin == Decimal('14.52')
        assert platform == Decimal('0.00')

    def test_combined_deal_payouts_plus_fee_match_funded(
            self, app, sample_user, second_user):
        """INVARIANT: recorded payouts + recorded platform fee sum
        EXACTLY to the funded amount minus the TRUE single Stripe
        fee on the funded total — the $0.30 fixed fee is charged
        once, not once per part. (Drives the engine directly: Phase
        0 rejects combined deals at form/fund level.)"""
        deal = _make_deal(sample_user, kind='gig', price=100,
                          referral_reward=50, fulfiller_id=second_user.id,
                          referrer_id=second_user.id)
        seller, referral, admin, created = _find_or_create_deal_payouts(deal)
        assert created is True
        assert seller is not None
        assert referral is not None
        funded = deal_funded_amount(deal)
        assert funded == Decimal('150')
        recorded = sum(
            (Decimal(str(p.amount)) + Decimal(str(p.platform_fee))
             for p in (seller, referral, admin) if p is not None),
            Decimal('0'),
        )
        assert recorded == funded - stripe_fee_for(funded)
        # The duplicate $0.30 sits on the seller's recorded fee.
        assert seller.platform_fee == Decimal('5.14')

    def test_late_checkout_on_cancelled_deal_cancels_hold(
            self, app, sample_user):
        _set_stripe_keys()
        deal = _make_deal(sample_user, price=100, status='cancelled',
                          payment_status='secured')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            ok = mark_deal_secured(deal, 'pi_late_checkout')
        assert ok is False
        assert cancel.called
        assert deal.status == 'cancelled'
        assert deal.payment_status == 'secured'
        assert deal.stripe_payment_intent == 'pi_deal_test'


# ---------------------------------------------------------------------------
# Phase 0 audit fixes — regression tests (SHOULD items)
# ---------------------------------------------------------------------------

class TestPhase0ShouldFixes:
    def test_price_floor_applies_regardless_of_kwarg_order(
            self, app, sample_user):
        # price passed BEFORE kind: the old @validates saw kind None
        # and the $20 floor never ran.
        with pytest.raises(ValueError):
            Deal(price=10, kind='gig', poster_id=sample_user.id,
                 title='Cheap gig here', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='gig', poster_id=sample_user.id, price=-5,
                 title='Negative gig', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='gig', poster_id=sample_user.id, price=100,
                 referral_reward=-1, title='Bad reward gig',
                 description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='group_buy', poster_id=sample_user.id, price=100,
                 goal_amount=-1, title='Bad goal deal',
                 description='y' * 30)

    def test_refund_active_deal(self, app, sample_user, second_user):
        _set_stripe_keys()
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        assert deal.status == 'active'
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel'):
            ok, _msg = refund_deal(deal)
        assert ok is True
        assert deal.status == 'refunded'

    def test_detail_shows_referral_split(
            self, app, client, sample_user, third_user):
        group = _make_group(third_user, code='splitgroup')
        deal = _make_deal(sample_user, kind='referral', price=100,
                          group_id=group.id, title='Referral deal split')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'77.44' in resp.data  # referrer keeps
        assert b'14.52' in resp.data  # group admin keeps
        assert b'4.84' in resp.data  # platform keeps

    def test_detail_404_for_non_participants(
            self, app, client, sample_user, login_as):
        draft = _make_deal(sample_user, status='draft',
                           payment_status='unsecured',
                           title='Draft hidden deal')
        assert client.get(f'/deals/{draft.url_slug}').status_code == 404
        cancelled = _make_deal(sample_user, status='cancelled',
                               payment_status='refunded',
                               title='Cancelled hidden deal')
        assert client.get(
            f'/deals/{cancelled.url_slug}').status_code == 404
        # The poster may still open their own hidden deal.
        login_as(client, 'testuser@example.com')
        assert client.get(f'/deals/{draft.url_slug}').status_code == 200
        assert client.get(
            f'/deals/{cancelled.url_slug}').status_code == 200

    def test_board_category_filter(self, app, client, sample_user):
        _make_deal(sample_user, price=100, title='Plumbing gig deal',
                   category='home_services')
        _make_deal(sample_user, price=0, title='Cleaning gig deal',
                   category='cleaning')
        resp = client.get('/deals/?kind=gig&category=cleaning')
        assert resp.status_code == 200
        assert b'Cleaning gig deal' in resp.data
        assert b'Plumbing gig deal' not in resp.data
        assert b'All categories' in resp.data
        assert b'Home services' in resp.data

    def test_board_paginates_on_query(self, app, client, sample_user):
        for i in range(13):
            _make_deal(sample_user, price=0,
                       title=f'Free gig number {i:02d} here')
        resp = client.get('/deals/')
        assert resp.status_code == 200
        assert resp.data.count(b'Free gig number') == 12
        resp = client.get('/deals/?page=2')
        assert resp.status_code == 200
        assert resp.data.count(b'Free gig number') == 1

    def test_digest_unsubscribe_token_expires(
            self, app, client, sample_user, monkeypatch):
        from models.user import User
        from utils.digest import digest_unsubscribe_token
        with app.test_request_context(base_url='https://paid2match.work'):
            user = db.session.get(User, sample_user.id)
            token = digest_unsubscribe_token(user)
        # Age the token past its 30-day life without waiting: a
        # negative max_age expires anything already issued (the
        # token timestamp has 1-second resolution, so max_age=0
        # would not expire a token minted in the same second).
        monkeypatch.setattr(
            'utils.digest.DIGEST_UNSUBSCRIBE_TOKEN_MAX_AGE', -1)
        resp = client.get(f'/digest/unsubscribe?token={token}')
        assert resp.status_code == 400
        assert b'expired' in resp.data.lower()
        assert db.session.get(User, sample_user.id).digest_unsubscribed is False

    def test_resolve_form_hidden_from_party_admin(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        group = _make_group(third_user, code='gategroup')
        deal = _make_deal(sample_user, price=100, group_id=group.id)
        take_deal(deal, third_user)  # the group admin takes the gig
        mark_done(deal, third_user)
        dispute, _err = open_dispute(
            deal, sample_user, 'Work was not done properly at all.')
        db.session.commit()
        # The group admin is a party here: no resolve form for them.
        login_as(client, 'third@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Choose an outcome' not in resp.data
        # A site admin who is not a party sees the form, with a
        # blank default outcome.
        login_as(client, 'admin@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Choose an outcome' in resp.data

    def test_resolve_blank_outcome_refused(
            self, app, client, sample_user, second_user, sample_admin,
            login_as):
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        dispute, _err = open_dispute(
            deal, sample_user, 'Work was not done properly at all.')
        db.session.commit()
        login_as(client, 'admin@example.com')
        resp = client.post(
            f'/deals/disputes/{dispute.id}/resolve',
            data={'outcome': '', 'resolution': ''})
        assert resp.status_code == 302
        assert db.session.get(DealDispute, dispute.id).status == 'open'

    def test_take_re_reads_locked_row(
            self, app, sample_user, second_user, third_user):
        """The deal was taken in another session after this object
        was loaded: take_deal must re-read the locked row and refuse
        instead of overwriting the take."""
        from sqlalchemy.orm import sessionmaker
        deal = _make_deal(sample_user, price=100)
        # Load the attributes now, so this session's object is stale
        # (not expired) once the other session commits.
        assert deal.fulfiller_id is None
        other_session = sessionmaker(bind=db.engine)()
        other_deal = other_session.get(Deal, deal.id)
        other_deal.fulfiller_id = second_user.id
        other_deal.set_status('active')
        other_session.commit()
        other_session.close()
        assert deal.fulfiller_id is None  # stale in this session
        ok, msg = take_deal(deal, third_user)
        assert ok is False
        assert 'already has someone' in msg
        assert db.session.get(Deal, deal.id).fulfiller_id == second_user.id

    def test_free_deal_release_blocked_by_dispute(
            self, app, sample_user, second_user):
        deal = _make_deal(sample_user, price=0, status='held',
                          payment_status='unsecured')
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        dispute, _err = open_dispute(
            deal, sample_user, 'Work was not done properly at all.')
        ok, msg = release_deal_escrow(deal, require_both=False)
        assert ok is False
        assert 'dispute' in msg.lower()
        assert deal.status == 'disputed'

    def test_confirm_stall_notifies_both_sides(
            self, app, sample_user, second_user):
        _set_stripe_keys()
        # No Connect account for the payee at all.
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        assert confirm_deal(deal, sample_user)[0] is True
        ok, msg = confirm_deal(deal, second_user)
        assert ok is False
        assert 'payout setup' in msg
        # The confirmation IS recorded, and the poster was told the
        # payout is waiting on setup.
        assert deal.buyer_confirmed is True
        assert deal.seller_confirmed is True
        notes = Notification.query.filter_by(
            recipient_id=sample_user.id, type='deal_confirmed').all()
        assert any('waiting on payout setup' in (n.body or '')
                   for n in notes)

    def test_deal_review_rating_range(self, app, sample_user, second_user):
        deal = _make_deal(sample_user, price=100, status='completed')
        with pytest.raises(ValueError):
            DealReview(deal_id=deal.id, reviewer_id=sample_user.id,
                       reviewee_id=second_user.id, reviewee_role='seller',
                       rating_primary=6, rating_secondary=5)
        with pytest.raises(ValueError):
            DealReview(deal_id=deal.id, reviewer_id=sample_user.id,
                       reviewee_id=second_user.id, reviewee_role='seller',
                       rating_primary=5, rating_secondary=0)

    def test_deal_payout_currency_normalized(self, app, sample_user):
        deal = _make_deal(sample_user, price=100)
        payout = DealPayout(
            deal_id=deal.id, recipient_id=sample_user.id, kind='seller',
            gross_amount=100, platform_fee=Decimal('4.84'),
            amount=Decimal('91.96'), currency='cad', status='pending')
        db.session.add(payout)
        db.session.commit()
        assert payout.currency == 'CAD'
        defaulted = DealPayout(
            deal_id=deal.id, recipient_id=sample_user.id,
            kind='group_admin',
            gross_amount=Decimal('14.52'), platform_fee=Decimal('0'),
            amount=Decimal('14.52'), status='pending')
        db.session.add(defaulted)
        db.session.commit()
        assert defaulted.currency == 'CAD'


# ---------------------------------------------------------------------------
# Phase 0 audit fixes round 2 — regression tests
# ---------------------------------------------------------------------------

def _deal_with_failed_admin_payout(sample_user, second_user, third_user):
    """Group referral deal whose referrer was paid but whose admin
    transfer failed — the Fix 1 scenario. Returns
    (deal, referrer_payout, admin_payout)."""
    _set_stripe_keys()
    _connect_account(second_user)  # the referrer is ready
    _connect_account(third_user, acct='acct_deal_test_admin')
    group = _make_group(third_user, code='failgroup')
    deal = _make_deal(sample_user, kind='referral', price=100,
                      group_id=group.id)
    take_deal(deal, second_user)
    mark_done(deal, second_user)
    confirm_deal(deal, sample_user)
    with patch('stripe.PaymentIntent.retrieve',
               return_value=_mock_pi()), \
         patch('stripe.PaymentIntent.capture'), \
         _mock_transfers('tr_fail_ref', 'tr_fail_admin'):
        ok, _msg = confirm_deal(deal, second_user)
    assert ok is True
    referrer_payout = DealPayout.query.filter_by(
        deal_id=deal.id, kind='referral').first()
    admin_payout = DealPayout.query.filter_by(
        deal_id=deal.id, kind='group_admin').first()
    handle_transfer_event(
        'transfer.paid', SimpleNamespace(id='tr_fail_ref'))
    handle_transfer_event(
        'transfer.failed', SimpleNamespace(id='tr_fail_admin'))
    db.session.commit()
    return deal, referrer_payout, admin_payout


class TestPhase0Round2Fixes:
    def test_failed_payout_keeps_deal_open_until_sweep_retries(
            self, app, sample_user, second_user, third_user):
        """Fix 1a: a failed payout is NOT terminal — the deal stays
        in awaiting_confirmation (the old code completed it with
        money still owed) and the hourly sweep retries the failed
        payout until it lands, then the deal completes."""
        deal, referrer_payout, admin_payout = (
            _deal_with_failed_admin_payout(
                sample_user, second_user, third_user))
        assert referrer_payout.status == 'completed'
        assert admin_payout.status == 'failed'
        assert deal.status == 'awaiting_confirmation'
        assert deal.payment_status != 'released'
        # The hourly sweep retries the failed payout...
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_fail_admin_retry'):
            released = auto_release_sweep()
        assert deal.id in released
        assert admin_payout.status == 'processing'
        assert deal.status == 'awaiting_confirmation'
        # ...and once the retry lands, the deal completes.
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_fail_admin_retry'))
        db.session.commit()
        assert admin_payout.status == 'completed'
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'

    def test_dashboard_lists_deal_payouts_and_retry_endpoint_releases(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """Fix 1b: DealPayouts are listed on /payments/payouts
        (clearly labeled) and POST /payments/payouts/<id>/retry
        accepts a DealPayout id — and still 404s on an unknown id."""
        deal, _ref, admin_payout = _deal_with_failed_admin_payout(
            sample_user, second_user, third_user)
        login_as(client, 'third@example.com')
        resp = client.get('/payments/payouts')
        assert resp.status_code == 200
        assert b'Deal payouts' in resp.data
        assert b'14.52' in resp.data  # the admin's share of $100
        assert b'Failed' in resp.data
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_fail_admin_route'):
            resp = client.post(
                f'/payments/payouts/{admin_payout.id}/retry',
                follow_redirects=True)
        assert resp.status_code == 200
        assert db.session.get(
            DealPayout, admin_payout.id).status == 'processing'
        resp = client.post('/payments/payouts/does-not-exist/retry',
                           follow_redirects=False)
        assert resp.status_code == 404

    def test_retry_deal_payouts_covers_auto_release_due(
            self, app, sample_user, second_user):
        """Fix 2: retry_deal_payouts also covers auto-release-due
        deals — the old version required both confirmations, so an
        unconfirmed auto-released deal's payouts were never
        retried when onboarding completed."""
        _set_stripe_keys()
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        # Neither side confirmed; the auto-release deadline is past.
        assert deal.buyer_confirmed is False
        assert deal.seller_confirmed is False
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        # The first release attempt stalls: the seller has no
        # Connect account yet, so the payout waits as pending.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'):
            ok, _msg = release_deal_escrow(deal, require_both=False)
        assert ok is False
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout is not None
        assert payout.status == 'pending'
        # The seller finishes onboarding: the retry must now release.
        _connect_account(second_user)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_auto_retry'):
            results = retry_deal_payouts(second_user.id)
        assert len(results) == 1
        assert results[0][0] == deal.id
        assert results[0][1] is True
        assert payout.status == 'processing'

    def test_late_checkout_on_active_deal_cancels_hold(
            self, app, sample_user, second_user):
        """Fix 3(i): a late/duplicate checkout landing while the
        deal is active (or already secured) has its authorization
        cancelled — the old code returned False without trying."""
        _set_stripe_keys()
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        assert deal.status == 'active'
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            ok = mark_deal_secured(deal, 'pi_late_active')
        assert ok is False
        assert cancel.called
        assert deal.status == 'active'
        assert deal.stripe_payment_intent == 'pi_deal_test'
        # Already-secured held deal, duplicate checkout with a
        # DIFFERENT payment intent: same treatment.
        held = _make_deal(sample_user, price=100)
        assert held.status == 'held'
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            ok = mark_deal_secured(held, 'pi_duplicate')
        assert ok is False
        assert cancel.called
        assert held.stripe_payment_intent == 'pi_deal_test'
        # A redelivery of the SAME checkout that already secured
        # the deal cancels nothing — its PaymentIntent IS the
        # escrow hold.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            ok = mark_deal_secured(held, 'pi_deal_test')
        assert ok is False
        assert not cancel.called
        assert held.status == 'held'

    def test_failed_cancel_records_orphaned_payment_intent(
            self, app, sample_user, second_user):
        """Fix 3(ii): when the cancel itself fails (Stripe down),
        the orphaned PaymentIntent id is recorded on the deal for
        an admin to find — not just logged."""
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        with patch('utils.deals.cancel_authorization',
                   return_value=(False, 'Stripe is not configured.')):
            ok = mark_deal_secured(deal, 'pi_orphan_1')
        assert ok is False
        assert deal.orphaned_payment_intent == 'pi_orphan_1'
        assert deal.status == 'active'
        assert deal.stripe_payment_intent == 'pi_deal_test'
        # The record survives a round trip to the database.
        db.session.commit()
        stored = db.session.get(Deal, deal.id)
        assert stored.orphaned_payment_intent == 'pi_orphan_1'

    def test_webhook_missing_payment_intent_skips_securing(
            self, app, client, sample_user):
        """Fix 3(iii): a checkout.session.completed with no
        payment_intent must NOT store the session id as the
        PaymentIntent — the deal stays draft/unsecured."""
        _set_stripe_keys()
        deal = _make_deal(sample_user, price=100, status='draft',
                          payment_status='unsecured')
        event = {
            'id': 'evt_deal_no_pi',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': 'cs_no_pi_here',
                'metadata': {'deal_id': deal.id},
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            resp = client.post(
                '/bounties/stripe-webhook',
                data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'},
            )
        assert resp.status_code == 200
        db.session.refresh(deal)
        assert deal.status == 'draft'
        assert deal.payment_status == 'unsecured'
        assert deal.stripe_payment_intent is None

    def test_post_free_deal_value_error_redirects(
            self, app, client, sample_user, login_as):
        """Fix 4: the post route catches fund_deal's ValueError
        like the fund route does (flash + redirect) instead of
        500ing — and an unfunded rewarded deal must not persist:
        the failed deal is deleted, so no such row remains."""
        login_as(client, 'testuser@example.com')
        with patch('utils.deals.fund_deal',
                   side_effect=ValueError(
                       'A referral reward cannot be attached to a '
                       'gig deal in Phase 0.')):
            resp = client.post('/deals/post', data={
                'kind': 'gig', 'category': 'cleaning',
                'title': 'Deep clean my apartment',
                'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
                'price': '0', 'currency': 'CAD',
                'attestation': 'y',
            }, follow_redirects=False)
        assert resp.status_code == 302
        assert '/deals/' in resp.headers['Location']
        assert Deal.query.count() == 0


# ---------------------------------------------------------------------------
# Phase 1 — Gigs: referral attachment, partial capture, trades
# category, Deals nav
# ---------------------------------------------------------------------------

class TestPhase1Gigs:
    def _rewarded_gig(self, poster, price=100, reward=50, **kwargs):
        return _make_deal(poster, kind='gig', price=price,
                          referral_reward=reward, **kwargs)

    def test_gig_lifecycle_with_referrer_pays_reward(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """End to end, via the routes, with mocked Stripe: post a
        rewarded gig, take it through the referrer's share link,
        mark done, confirm twice — the FULL funded amount is
        captured and the referrer is paid the reward split."""
        _set_stripe_keys()
        _connect_account(second_user)  # the seller
        _connect_account(third_user, acct='acct_deal_test_ref')
        deal = self._rewarded_gig(sample_user)
        # The seller takes the gig through the referrer's signed
        # share link.
        token = deal_referral_token(deal, third_user.id)
        login_as(client, 'second@example.com')
        resp = client.post(
            f'/deals/{deal.id}/take?ref={token}')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert deal.fulfiller_id == second_user.id
        assert deal.referrer_id == third_user.id
        # Mark done, then confirm from both sides.
        client.post(f'/deals/{deal.id}/mark-done')
        login_as(client, 'testuser@example.com')
        client.post(f'/deals/{deal.id}/confirm')
        login_as(client, 'second@example.com')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture') as capture, \
             _mock_transfers('tr_gig_seller', 'tr_gig_ref'):
            resp = client.post(f'/deals/{deal.id}/confirm')
        assert resp.status_code == 302
        # FULL capture: price + reward.
        assert capture.called
        assert capture.call_args.kwargs['amount_to_capture'] == 15000
        seller = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        referral = DealPayout.query.filter_by(
            deal_id=deal.id, kind='referral').first()
        assert seller is not None
        assert seller.amount == Decimal('91.96')
        # The duplicate $0.30 fixed fee sits on the seller's fee.
        assert seller.platform_fee == Decimal('5.14')
        assert referral is not None
        assert referral.recipient_id == third_user.id
        assert referral.amount == Decimal('45.84')
        assert referral.platform_fee == Decimal('2.41')
        assert referral.status == 'processing'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_gig_seller'))
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_gig_ref'))
        db.session.commit()
        assert seller.status == 'completed'
        assert referral.status == 'completed'
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'

    def test_take_without_referrer_partially_captures_price_only(
            self, app, client, sample_user, second_user, login_as):
        """A rewarded gig taken with NO referrer captures ONLY the
        price — the reward is never captured, never refunded, and
        no referral payout is ever created."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal = self._rewarded_gig(sample_user)
        assert deal_funded_amount(deal) == Decimal('150')
        assert deal_capture_amount(deal) == Decimal('100')
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.referrer_id is None
        client.post(f'/deals/{deal.id}/mark-done')
        login_as(client, 'testuser@example.com')
        client.post(f'/deals/{deal.id}/confirm')
        login_as(client, 'second@example.com')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture') as capture, \
             _mock_transfers('tr_gig_noref'):
            resp = client.post(f'/deals/{deal.id}/confirm')
        assert resp.status_code == 302
        assert capture.called
        assert capture.call_args.kwargs['amount_to_capture'] == 10000
        seller = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert seller is not None
        assert seller.amount == Decimal('91.96')
        assert seller.platform_fee == Decimal('4.84')
        assert DealPayout.query.filter_by(
            deal_id=deal.id, kind='referral').first() is None

    def test_self_referral_rejected(
            self, app, sample_user, second_user):
        """Fail-open: the poster naming themselves referrer is
        treated as ABSENT — the take proceeds with no referrer
        and no reward paid, instead of failing the take."""
        deal = self._rewarded_gig(sample_user)
        ok, msg = take_deal(deal, second_user, referrer_id=sample_user.id)
        assert ok is True
        assert deal.status == 'active'
        assert deal.fulfiller_id == second_user.id
        assert deal.referrer_id is None

    def test_seller_as_referrer_rejected(
            self, app, sample_user, second_user):
        """Fail-open: a taker naming themselves referrer is
        treated as ABSENT — the take proceeds with no referrer."""
        deal = self._rewarded_gig(sample_user)
        ok, msg = take_deal(deal, second_user, referrer_id=second_user.id)
        assert ok is True
        assert deal.status == 'active'
        assert deal.fulfiller_id == second_user.id
        assert deal.referrer_id is None

    def test_unknown_referrer_rejected(
            self, app, sample_user, second_user):
        """Fail-open: an unresolvable referrer (deleted account,
        stale stash) is treated as ABSENT — the take proceeds
        with no referrer and no reward paid."""
        deal = self._rewarded_gig(sample_user)
        ok, msg = take_deal(deal, second_user,
                            referrer_id=str(uuid.uuid4()))
        assert ok is True
        assert deal.status == 'active'
        assert deal.fulfiller_id == second_user.id
        assert deal.referrer_id is None

    def test_referrer_validation_direct(
            self, app, sample_user, second_user, third_user):
        deal = self._rewarded_gig(sample_user)
        referrer, error = validate_deal_referrer(
            deal, third_user.id, second_user.id)
        assert error is None
        assert referrer.id == third_user.id
        # No referrer at all is fine — the gig just pays no reward.
        referrer, error = validate_deal_referrer(deal, None, second_user.id)
        assert referrer is None
        assert error is None
        # Unknown, deactivated, poster and self referrers are all
        # fail-open: (None, None) — never an error.
        referrer, error = validate_deal_referrer(
            deal, str(uuid.uuid4()), second_user.id)
        assert referrer is None
        assert error is None
        referrer, error = validate_deal_referrer(
            deal, sample_user.id, second_user.id)
        assert referrer is None
        assert error is None
        referrer, error = validate_deal_referrer(
            deal, second_user.id, second_user.id)
        assert referrer is None
        assert error is None
        from models.user import User
        deactivated = db.session.get(User, third_user.id)
        deactivated.is_active = False
        db.session.commit()
        referrer, error = validate_deal_referrer(
            deal, third_user.id, second_user.id)
        assert referrer is None
        assert error is None
        # A gig with no reward attaches no referrer at all.
        no_reward = self._rewarded_gig(sample_user, reward=0)
        referrer, error = validate_deal_referrer(
            no_reward, third_user.id, second_user.id)
        assert referrer is None
        assert error is None

    def test_ref_survives_login(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """A logged-out visitor follows the share link, then signs
        in — the ref is still attached at take time (session carry,
        like the ?g= group code)."""
        deal = self._rewarded_gig(sample_user)
        token = deal_referral_token(deal, third_user.id)
        resp = client.get(f'/deals/{deal.url_slug}?ref={token}')
        assert resp.status_code == 200
        with client.session_transaction() as sess:
            stashed = sess.get('deal_ref')
        assert stashed is not None
        assert stashed['deal_id'] == deal.id
        assert stashed['token'] == token
        # The detail page carries the signed token on the take
        # form too — never a raw user id.
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}?ref={token}')
        assert resp.status_code == 200
        assert b'name="ref"' in resp.data
        assert token.encode() in resp.data
        assert third_user.id.encode() not in resp.data
        # Take with NO ref on the request: the session stash
        # supplies it.
        resp = client.post(f'/deals/{deal.id}/take')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.fulfiller_id == second_user.id
        assert deal.referrer_id == third_user.id
        with client.session_transaction() as sess:
            assert sess.get('deal_ref') is None

    def test_trades_category_accepted_for_gigs(
            self, app, client, sample_user, login_as):
        login_as(client, 'testuser@example.com')
        resp = client.post('/deals/post', data={
            'kind': 'gig', 'category': 'trades',
            'title': 'Fix my leaking tap today',
            'description': 'A plumber is needed to fix a leaking tap in Laval.',
            'price': '80', 'currency': 'CAD',
            'attestation': 'y',
        })
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal is not None
        assert deal.category == 'trades'
        assert deal.category_label == 'Trades'
        # 'trades' is a gig category — not a referral one.
        resp = client.post('/deals/post', data={
            'kind': 'referral', 'category': 'trades',
            'title': 'Refer a plumber to me now',
            'description': 'Looking for a plumber referral in Laval, Quebec.',
            'price': '50', 'currency': 'CAD',
            'attestation': 'y',
        })
        assert resp.status_code == 200
        assert Deal.query.count() == 1

    def test_post_kind_gig_preselects(
            self, app, client, sample_user, login_as):
        login_as(client, 'testuser@example.com')
        resp = client.get('/deals/post?kind=gig')
        assert resp.status_code == 200
        assert b'selected value="gig"' in resp.data
        assert b'Service date' in resp.data
        assert b'where the work happens' in resp.data

    def test_gig_detail_shows_date_place_and_reward_terms(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        deal = self._rewarded_gig(
            sample_user, location='Laval, QC',
            event_date=datetime(2026, 12, 20, 10, 0))
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Service date' in resp.data
        assert b'December 20, 2026' in resp.data
        assert b'Place' in resp.data
        assert b'Laval, QC' in resp.data
        assert b'Referral reward' in resp.data
        assert b'paid to whoever refers the seller' in resp.data
        # After a referred take, the page names the referrer.
        take_deal(deal, second_user, referrer_id=third_user.id)
        db.session.commit()
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'Referred by Third User' in resp.data

    def test_share_link_shown_to_non_poster_not_poster(
            self, app, client, sample_user, second_user, login_as):
        deal = self._rewarded_gig(sample_user)
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Share &amp; earn' in resp.data
        # The share link carries a SIGNED token, never the raw id.
        assert b'?ref=' in resp.data
        assert f'ref={second_user.id}'.encode() not in resp.data
        # The poster cannot earn a referral on their own gig.
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'Share &amp; earn' not in resp.data

    def test_nav_and_drawer_link_to_deals(
            self, app, client, sample_user, login_as):
        # Logged in: Deals in the Opportunities dropdown and in
        # the mobile drawer (primary + Opportunities submenu).
        login_as(client, 'testuser@example.com')
        resp = client.get('/')
        assert resp.status_code == 200
        assert resp.data.count(b'href="/deals/"') >= 3
        assert b'>Deals<' in resp.data
        # Anonymous: the board is public, so the dropdown + drawer
        # links show for them too.
        anon = app.test_client()
        resp = anon.get('/')
        assert resp.status_code == 200
        assert b'href="/deals/"' in resp.data

    def test_cancel_clears_referrer(
            self, app, sample_user, second_user, third_user):
        """Cancelling reverses the take: fulfiller and referrer
        are cleared (after the cancel notice goes out)."""
        _set_stripe_keys()
        deal = self._rewarded_gig(sample_user)
        take_deal(deal, second_user, referrer_id=third_user.id)
        assert deal.referrer_id == third_user.id
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel'):
            ok, _msg = cancel_deal(deal, sample_user)
        assert ok is True
        assert deal.status == 'cancelled'
        assert deal.fulfiller_id is None
        assert deal.referrer_id is None

    def test_reward_below_floor_rejected(
            self, app, client, sample_user, login_as):
        """A gig referral reward under $50 is rejected at the form
        (same floor as a referral-kind deal — Stripe's fee would
        eat it)."""
        login_as(client, 'testuser@example.com')
        resp = client.post('/deals/post', data={
            'kind': 'gig', 'category': 'cleaning',
            'title': 'Deep clean my apartment',
            'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
            'price': '80', 'referral_reward': '10', 'currency': 'CAD',
            'attestation': 'y',
        })
        assert resp.status_code == 200
        assert Deal.query.count() == 0

    def test_ensure_captured_partial_amount(
            self, app):
        """ensure_captured passes amount_to_capture through to
        Stripe; the default (None) still captures in full."""
        _set_stripe_keys()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture') as capture:
            ok, error = ensure_captured('pi_partial', 10000)
        assert ok is True
        assert error is None
        assert capture.call_args.args[0] == 'pi_partial'
        assert capture.call_args.kwargs['amount_to_capture'] == 10000
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture') as capture:
            ok, error = ensure_captured('pi_full')
        assert ok is True
        assert capture.call_args.kwargs == {}

    def _gig_ready(self, app, sample_user, second_user, price=50,
                   pi='pi_deal_test'):
        """A gig taken + marked done + confirmed once by the
        poster — awaiting_confirmation, no payout rows yet (the
        release has not run). Returns the deal."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, kind='gig', price=price)
        deal.stripe_payment_intent = pi
        db.session.commit()
        assert take_deal(deal, second_user)[0] is True
        assert mark_done(deal, second_user)[0] is True
        assert confirm_deal(deal, sample_user)[0] is True
        return deal

    def test_refund_refused_when_transfer_drew_on_gig_hold(
            self, app, sample_user, second_user):
        """MUST (fix round 2, deal-level): the release crashes
        AFTER the seller Transfer.create but BEFORE the commit,
        and an upheld dispute (refund_deal) arrives BEFORE
        transfer.paid. It must be REFUSED: the $50 capture
        already paid the seller $45.84 at Stripe. The deal stays
        awaiting_confirmation, no refund is issued, the dispute
        stays open, and the late webhook then reconciles the
        orphan: the seller payout completes, the deal completes,
        exactly one transfer."""
        deal = self._gig_ready(app, sample_user, second_user)
        rs = _RealisticStripe()
        rs.add_pi('pi_deal_test', 5000)
        with rs:
            # THE CRASH, replayed exactly: capture + transfer land
            # at Stripe, the DB commit never happens — no payout
            # row exists for the gig.
            stripe.PaymentIntent.capture(
                'pi_deal_test', amount_to_capture=5000)
            tr = stripe.Transfer.create(
                amount=4584, currency='CAD',
                destination='acct_deal_test',
                source_transaction='pi_deal_test',
                metadata={'deal_id': deal.id,
                          'payout_id': 'rolled-back-row-id'},
                idempotency_key='deal-payout-rolled-back-row-id')
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 0
        # An upheld dispute's refund arrives BEFORE the webhook.
        # (A poster cancel cannot be the actor here: a gig in
        # awaiting_confirmation is not cancellable at all — the
        # status check refuses it before any money moves. The
        # cancel path is pinned by the test below, on an active
        # gig with a succeeded PI.)
        with rs:
            ok, msg = refund_deal(deal)
        db.session.commit()
        assert ok is False, msg
        assert 'already in progress' in msg
        assert rs.refunds == []
        assert db.session.get(Deal, deal.id).status == \
            'awaiting_confirmation'
        # The late webhook arrives and reconciles the orphan.
        with rs:
            reconciled = handle_transfer_event(
                'transfer.paid',
                SimpleNamespace(
                    id=tr.id, amount=4584,
                    metadata={'deal_id': deal.id,
                              'payout_id': 'rolled-back-row-id'}))
        db.session.commit()
        assert reconciled is not None
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout is not None
        assert payout.status == 'completed'
        assert payout.stripe_transfer_id == tr.id
        assert payout.amount == Decimal('45.84')
        assert db.session.get(Deal, deal.id).status == 'completed'
        assert len(rs.transfers) == 1
        assert rs.refunds == []

    def test_cancel_refused_when_transfer_drew_on_gig_hold(
            self, app, sample_user, second_user):
        """The cancel_deal generic path carries the same guard:
        an ACTIVE gig whose PI was captured (e.g. a legacy
        immediate-capture payment, or a manual capture) with a
        transfer already drawn on it cannot be cancelled into a
        refund — the cancel is refused, nothing is refunded, and
        the late webhook still reconciles the seller payout."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, kind='gig', price=50)
        assert take_deal(deal, second_user)[0] is True
        assert deal.status == 'active'
        rs = _RealisticStripe()
        rs.add_pi('pi_deal_test', 5000)
        with rs:
            stripe.PaymentIntent.capture(
                'pi_deal_test', amount_to_capture=5000)
            tr = stripe.Transfer.create(
                amount=4584, currency='CAD',
                destination='acct_deal_test',
                source_transaction='pi_deal_test',
                metadata={'deal_id': deal.id,
                          'payout_id': 'rolled-back-row-id'},
                idempotency_key='deal-payout-rolled-back-row-id')
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 0
        with rs:
            ok, msg = cancel_deal(deal, sample_user)
        db.session.commit()
        assert ok is False, msg
        assert 'already in progress' in msg
        assert rs.refunds == []
        assert db.session.get(Deal, deal.id).status == 'active'
        assert db.session.get(Deal, deal.id).fulfiller_id == \
            second_user.id
        # The late webhook reconciles the orphan (the payout
        # completes; the deal stays active — it never entered
        # awaiting_confirmation, so there is nothing to complete).
        with rs:
            reconciled = handle_transfer_event(
                'transfer.paid',
                SimpleNamespace(
                    id=tr.id, amount=4584,
                    metadata={'deal_id': deal.id,
                              'payout_id': 'rolled-back-row-id'}))
        db.session.commit()
        assert reconciled is not None
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout.status == 'completed'
        assert payout.stripe_transfer_id == tr.id
        assert len(rs.transfers) == 1
        assert rs.refunds == []

    def test_gig_refund_proceeds_when_no_transfer_drew(
            self, app, sample_user, second_user):
        """Negative (deal-level): a succeeded gig PI with NO
        transfer drawn on it still refunds in full — the guard
        must not block legitimate refunds. (The capture landed,
        the transfer never did.)"""
        deal = self._gig_ready(app, sample_user, second_user)
        rs = _RealisticStripe()
        rs.add_pi('pi_deal_test', 5000)
        rs.set_pi_status('pi_deal_test', 'succeeded', captured_cents=5000)
        with rs:
            ok, msg = refund_deal(deal)
        db.session.commit()
        assert ok is True, msg
        assert len(rs.refunds) == 1
        assert rs.refunds[0]['payment_intent'] == 'pi_deal_test'
        assert rs.refunds[0]['amount'] == 5000
        assert db.session.get(Deal, deal.id).status == 'refunded'

    def test_refund_refused_when_transfer_drew_via_charge_id(
            self, app, sample_user, second_user):
        """The guard matches the PI's CHARGE id too, not just the
        PI id: real Stripe records the charge id as a transfer's
        source_transaction (this codebase passes the PI id), so a
        transfer drawn on ch_<pi> must block the refund exactly
        like one drawn on the PI itself."""
        deal = self._gig_ready(app, sample_user, second_user)
        rs = _RealisticStripe()
        rs.add_pi('pi_deal_test', 5000)
        rs.set_pi_status('pi_deal_test', 'succeeded', captured_cents=5000)
        # A transfer recorded against the CHARGE id, as real
        # Stripe stores it (the mock's retrieve reports
        # latest_charge ch_pi_deal_test for this PI).
        rs.transfers.append({
            'id': 'tr_charge_linked', 'amount': 4584,
            'source': 'ch_pi_deal_test',
            'destination': 'acct_deal_test',
            'metadata': {'deal_id': deal.id},
            'amount_reversed': 0,
        })
        with rs:
            ok, msg = refund_deal(deal)
        db.session.commit()
        assert ok is False, msg
        assert 'already in progress' in msg
        assert rs.refunds == []

    def test_refund_proceeds_when_transfer_fully_reversed(
            self, app, sample_user, second_user):
        """A transfer whose money came back (fully reversed)
        does not block the refund: net, nothing drew on the
        charge, so refunding the capture is safe again."""
        deal = self._gig_ready(app, sample_user, second_user)
        rs = _RealisticStripe()
        rs.add_pi('pi_deal_test', 5000)
        rs.set_pi_status('pi_deal_test', 'succeeded', captured_cents=5000)
        rs.transfers.append({
            'id': 'tr_reversed', 'amount': 4584,
            'source': 'pi_deal_test',
            'destination': 'acct_deal_test',
            'metadata': {'deal_id': deal.id},
            'amount_reversed': 4584,
        })
        with rs:
            ok, msg = refund_deal(deal)
        db.session.commit()
        assert ok is True, msg
        assert len(rs.refunds) == 1
        assert rs.refunds[0]['amount'] == 5000

    def test_deal_level_orphan_without_amount_not_matched(
            self, app, sample_user, second_user):
        """LOW (deal-level): an orphan transfer naming the deal
        but carrying NO amount must not match on metadata alone
        — it is left alone, the seller payout stays pending, and
        the deal does not complete."""
        deal = self._gig_ready(app, sample_user, second_user)
        _find_or_create_deal_payouts(deal)
        db.session.commit()
        seller = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert seller is not None
        assert seller.status == 'pending'
        rs = _RealisticStripe()
        rs.add_pi('pi_deal_test', 5000)
        with rs:
            result = handle_transfer_event(
                'transfer.paid',
                SimpleNamespace(
                    id='tr_no_amount_gig', amount=None,
                    metadata={'deal_id': deal.id,
                              'payout_id': 'rolled-back-row-id'}))
        db.session.commit()
        assert result is None
        assert db.session.get(
            DealPayout, seller.id).status == 'pending'
        assert db.session.get(
            DealPayout, seller.id).stripe_transfer_id is None
        assert db.session.get(
            Deal, deal.id).status == 'awaiting_confirmation'

    def test_deal_level_orphan_does_not_overwrite_processing_payout(
            self, app, sample_user, second_user):
        """LOW (deal-level): the seller payout is already
        'processing' under transfer A — a spurious second
        transfer for the same $45.84 must not re-match it (the
        candidate set excludes payouts that already carry a
        transfer id). The payout keeps transfer A, and the
        spurious event is left alone."""
        deal = self._gig_ready(app, sample_user, second_user)
        seller, _referral, _admin, _created = (
            _find_or_create_deal_payouts(deal))
        seller.stripe_transfer_id = 'tr_gig_first'
        seller.set_status('processing')
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_deal_test', 5000)
        with rs:
            result = handle_transfer_event(
                'transfer.paid',
                SimpleNamespace(
                    id='tr_gig_second', amount=4584,
                    metadata={'deal_id': deal.id,
                              'payout_id': 'copied-row-id'}))
        db.session.commit()
        assert result is None
        assert db.session.get(
            DealPayout, seller.id).status == 'processing'
        assert db.session.get(
            DealPayout, seller.id).stripe_transfer_id == 'tr_gig_first'
        assert db.session.get(
            Deal, deal.id).status == 'awaiting_confirmation'


# ---------------------------------------------------------------------------
# Phase 1 fixes round — regression tests (MUST + SHOULD items)
# ---------------------------------------------------------------------------

class TestPhase1Fixes:
    def _make_group(self, admin, code='fixgroup'):
        group = Group(name='Fix Group', code=code, admin_id=admin.id)
        db.session.add(group)
        db.session.commit()
        return group

    def _group_gig(self, poster, admin, price=100, reward=50,
                   code='fixgroup'):
        group = self._make_group(admin, code=code)
        return _make_deal(poster, kind='gig', price=price,
                          referral_reward=reward, group_id=group.id)

    def test_group_gig_no_referrer_pays_no_admin(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """MUST-FIX 1: a group gig taken with NO referrer captures
        ONLY the price — no referral/admin rows are created (the
        reward was never captured), the seller's platform fee stays
        $4.84, and total transfers never exceed the capture."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal = self._group_gig(sample_user, third_user)
        assert deal_funded_amount(deal) == Decimal('150')
        assert deal_capture_amount(deal) == Decimal('100')
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.referrer_id is None
        client.post(f'/deals/{deal.id}/mark-done')
        login_as(client, 'testuser@example.com')
        client.post(f'/deals/{deal.id}/confirm')
        login_as(client, 'second@example.com')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture') as capture, \
             _mock_transfers('tr_gig_group_noref'):
            resp = client.post(f'/deals/{deal.id}/confirm')
        assert resp.status_code == 302
        assert capture.called
        assert capture.call_args.kwargs['amount_to_capture'] == 10000
        seller = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert seller is not None
        assert seller.amount == Decimal('91.96')
        assert seller.platform_fee == Decimal('4.84')
        assert DealPayout.query.filter_by(
            deal_id=deal.id, kind='referral').first() is None
        assert DealPayout.query.filter_by(
            deal_id=deal.id, kind='group_admin').first() is None

    def test_group_gig_with_referrer_still_pays_admin(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """MUST-FIX 1 (with-referrer control): a group gig taken
        through a referrer's signed link still pays the full
        capture — seller + referrer + group admin — and the
        reconcile keeps the books exact."""
        _set_stripe_keys()
        _connect_account(second_user)
        _connect_account(sample_admin, acct='acct_deal_test_ref2')
        _connect_account(third_user, acct='acct_deal_test_admin')
        deal = self._group_gig(sample_user, third_user)
        token = deal_referral_token(deal, sample_admin.id)
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take?ref={token}')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.referrer_id == sample_admin.id
        client.post(f'/deals/{deal.id}/mark-done')
        login_as(client, 'testuser@example.com')
        client.post(f'/deals/{deal.id}/confirm')
        login_as(client, 'second@example.com')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture') as capture, \
             _mock_transfers('tr_gig_grp_seller', 'tr_gig_grp_ref',
                             'tr_gig_grp_admin'):
            resp = client.post(f'/deals/{deal.id}/confirm')
        assert resp.status_code == 302
        assert capture.call_args.kwargs['amount_to_capture'] == 15000
        seller = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        referral = DealPayout.query.filter_by(
            deal_id=deal.id, kind='referral').first()
        admin = DealPayout.query.filter_by(
            deal_id=deal.id, kind='group_admin').first()
        assert seller.amount == Decimal('91.96')
        assert seller.platform_fee == Decimal('5.14')
        assert referral is not None
        assert referral.amount == Decimal('38.60')
        assert referral.platform_fee == Decimal('2.41')
        assert admin is not None
        assert admin.recipient_id == third_user.id
        assert admin.amount == Decimal('7.24')
        # Payouts + fees == captured minus the single Stripe fee.
        recorded = sum(
            (Decimal(str(p.amount)) + Decimal(str(p.platform_fee))
             for p in (seller, referral, admin)),
            Decimal('0'),
        )
        assert recorded == Decimal('150') - stripe_fee_for(Decimal('150'))

    def test_free_gig_with_reward_rejected_at_form(
            self, app, client, sample_user, login_as):
        """MUST-FIX 2: a free gig ($0) carrying a $50 referral
        reward is rejected at the form — and no deal row persists
        after the post attempt."""
        login_as(client, 'testuser@example.com')
        resp = client.post('/deals/post', data={
            'kind': 'gig', 'category': 'cleaning',
            'title': 'Deep clean my apartment free',
            'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
            'price': '0', 'referral_reward': '50', 'currency': 'CAD',
            'attestation': 'y',
        })
        assert resp.status_code == 200
        assert b'needs a paid deal' in resp.data
        assert Deal.query.count() == 0

    def test_fund_deal_free_with_reward_raises(
            self, app, sample_user):
        """MUST-FIX 2 backstop: fund_deal raises on a free deal
        carrying a referral reward, even if the form check is
        bypassed."""
        deal = _make_deal(sample_user, kind='gig', price=0,
                          referral_reward=50, status='draft',
                          payment_status='unsecured')
        with pytest.raises(ValueError):
            fund_deal(deal, None, None)
        assert deal.status == 'draft'

    def test_signed_token_verify(
            self, app, sample_user, second_user, third_user):
        """SHOULD-FIX 3 (engine level): a valid signed token
        verifies to its referrer; a raw user id, a tampered token,
        and a token issued for another deal all read as None."""
        deal = _make_deal(sample_user, kind='gig', price=100,
                          referral_reward=50)
        token = deal_referral_token(deal, third_user.id)
        assert verify_deal_referral_token(token, deal) == third_user.id
        assert verify_deal_referral_token(third_user.id, deal) is None
        # Tamper a character in the MIDDLE of the token (the
        # payload), not the tail: the last base64 chars of the
        # signature can be padding bits, so replacing them
        # sometimes decodes to the same bytes and still verifies
        # (flaky — failed 1 in 3 full runs). A middle flip always
        # breaks the signature.
        mid = len(token) // 2
        tampered = (
            token[:mid]
            + ('A' if token[mid] != 'A' else 'B')
            + token[mid + 1:]
        )
        assert verify_deal_referral_token(tampered, deal) is None
        other = _make_deal(sample_user, kind='gig', price=100,
                           referral_reward=50,
                           title='Another gig deal here')
        assert verify_deal_referral_token(token, other) is None

    def test_raw_and_tampered_ref_ignored_at_take(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """SHOULD-FIX 3 (route level): a raw user id or a tampered
        token in ?ref= is ignored — the take proceeds with no
        referrer — while a valid signed token attaches the
        referrer."""
        login_as(client, 'second@example.com')
        raw = _make_deal(sample_user, kind='gig', price=100,
                         referral_reward=50,
                         title='Raw ref gig deal here')
        resp = client.post(f'/deals/{raw.id}/take?ref={third_user.id}')
        assert resp.status_code == 302
        assert db.session.get(Deal, raw.id).referrer_id is None
        tampered_deal = _make_deal(
            sample_user, kind='gig', price=100, referral_reward=50,
            title='Tampered ref gig here')
        token = deal_referral_token(tampered_deal, third_user.id)
        resp = client.post(
            f'/deals/{tampered_deal.id}/take?ref={token[:-2]}xx')
        assert resp.status_code == 302
        assert db.session.get(Deal, tampered_deal.id).referrer_id is None
        good = _make_deal(sample_user, kind='gig', price=100,
                          referral_reward=50,
                          title='Good ref gig deal here')
        token = deal_referral_token(good, third_user.id)
        resp = client.post(f'/deals/{good.id}/take?ref={token}')
        assert resp.status_code == 302
        assert db.session.get(Deal, good.id).referrer_id == third_user.id

    def test_stale_stash_dropped(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """SHOULD-FIX 4: a stale/poisoned session stash (garbage
        token, or a pre-signing {'referrer_id': ...} entry) is
        dropped on the detail page and never blocks a take."""
        deal = _make_deal(sample_user, kind='gig', price=100,
                          referral_reward=50)
        with client.session_transaction() as sess:
            sess['deal_ref'] = {'deal_id': deal.id, 'token': 'garbage'}
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        with client.session_transaction() as sess:
            assert sess.get('deal_ref') is None
        with client.session_transaction() as sess:
            sess['deal_ref'] = {'deal_id': deal.id,
                                'referrer_id': third_user.id}
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        with client.session_transaction() as sess:
            assert sess.get('deal_ref') is None
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert deal.referrer_id is None

    def test_deactivated_referrer_ignored(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """SHOULD-FIX 5: a deactivated user named by a signed
        token is treated as absent — the take proceeds with no
        referrer."""
        from models.user import User
        deal = _make_deal(sample_user, kind='gig', price=100,
                          referral_reward=50)
        token = deal_referral_token(deal, third_user.id)
        deactivated = db.session.get(User, third_user.id)
        deactivated.is_active = False
        db.session.commit()
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take?ref={token}')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert deal.referrer_id is None

    def test_refund_clears_fulfiller_and_referrer(
            self, app, sample_user, second_user, third_user):
        """SHOULD-FIX 6: refund_deal clears fulfiller and referrer
        (after the refund notice), mirroring cancel_deal."""
        _set_stripe_keys()
        deal = _make_deal(sample_user, kind='gig', price=100,
                          referral_reward=50)
        take_deal(deal, second_user, referrer_id=third_user.id)
        assert deal.status == 'active'
        assert deal.referrer_id == third_user.id
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel'):
            ok, _msg = refund_deal(deal)
        assert ok is True
        assert deal.status == 'refunded'
        assert deal.fulfiller_id is None
        assert deal.referrer_id is None

    def test_release_refused_on_terminal_deal(
            self, app, sample_user, second_user):
        """SHOULD-FIX 7: release_deal_escrow refuses a refunded,
        cancelled or completed deal, and retry_deal_payouts skips
        terminal deals entirely."""
        _set_stripe_keys()
        for status in ('refunded', 'cancelled', 'completed'):
            deal = _make_deal(sample_user, price=100, status=status,
                              payment_status='released',
                              title=f'Terminal {status} deal')
            ok, msg = release_deal_escrow(deal, require_both=False)
            assert ok is False
            assert 'no longer be paid out' in msg
        # A pending payout on a refunded deal is never retried.
        _connect_account(second_user)
        refunded = _make_deal(sample_user, price=100, status='refunded',
                              payment_status='refunded',
                              title='Refunded retry deal')
        payout = DealPayout(
            deal_id=refunded.id, recipient_id=second_user.id,
            kind='seller', gross_amount=100, platform_fee=Decimal('4.84'),
            amount=Decimal('91.96'), currency='CAD', method='stripe',
            status='pending',
        )
        db.session.add(payout)
        db.session.commit()
        assert retry_deal_payouts(second_user.id) == []

    def test_event_date_past_rejected_and_localized(
            self, app, client, sample_user, login_as):
        """SHOULD-FIX 8: a past service date is rejected at the
        form; a future date renders through Babel, so the French
        page shows the French month."""
        login_as(client, 'testuser@example.com')
        resp = client.post('/deals/post', data={
            'kind': 'gig', 'category': 'cleaning',
            'title': 'Deep clean my apartment',
            'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
            'price': '80', 'currency': 'CAD',
            'event_date': '2020-01-01',
            'attestation': 'y',
        })
        assert resp.status_code == 200
        assert b'cannot be in the past' in resp.data
        assert Deal.query.count() == 0
        resp = client.post('/deals/post', data={
            'kind': 'gig', 'category': 'cleaning',
            'title': 'Deep clean my apartment',
            'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
            'price': '80', 'currency': 'CAD',
            'event_date': '2027-06-15',
            'attestation': 'y',
        }, follow_redirects=False)
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal is not None
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'June 15, 2027' in resp.data
        with client.session_transaction() as sess:
            sess['language'] = 'fr'
        # The test shares one app context with the requests, so
        # the locale cached from the English request above must
        # be cleared for the French one to take effect — both the
        # app's own cache (g._p2m_locale) and flask-babel's
        # (g._flask_babel.babel_locale).
        from flask import g
        g.pop('_p2m_locale', None)
        if hasattr(g, '_flask_babel'):
            g._flask_babel.babel_locale = None
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert '15 juin 2027'.encode() in resp.data

    def test_zero_reward_gig_takes_no_referrer(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """SHOULD-FIX 9: a gig with no referral reward taken via a
        signed ref link stores no referrer_id — there is no reward
        to earn."""
        deal = _make_deal(sample_user, kind='gig', price=100,
                          referral_reward=None)
        token = deal_referral_token(deal, third_user.id)
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take?ref={token}')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert deal.fulfiller_id == second_user.id
        assert deal.referrer_id is None


# ---------------------------------------------------------------------------
# Phase 2: Goods, pickup only (buyer funds, photos, handoff, 48h)
# ---------------------------------------------------------------------------

class TestPhase2Sale:
    def _post_sale(self, client, price='50', photo=True, **overrides):
        """Post a sale listing via the route. Photos ride as a
        multipart upload (the post form is multipart)."""
        data = {
            'kind': 'sale', 'category': 'electronics',
            'title': 'Used road bike for sale',
            'description': 'A well-kept road bike, 54cm frame, new tires fitted.',
            'price': price, 'currency': 'CAD',
            'pickup_location': 'Laval, QC',
            'attestation': 'y',
        }
        data.update(overrides)
        if photo:
            data['photos'] = [(io.BytesIO(b'fake-jpeg-bytes'), 'bike.jpg')]
        return client.post('/deals/post', data=data,
                           content_type='multipart/form-data')

    def _deal_webhook(self, client, deal_id, pi='pi_sale_test',
                      buyer_id=None):
        """Deliver a checkout.session.completed event for a deal
        Checkout session, with an optional buyer_id in metadata
        (sale checkouts carry one)."""
        metadata = {'deal_id': deal_id}
        if buyer_id:
            metadata['buyer_id'] = buyer_id
        event = {
            'id': f'evt_{uuid.uuid4().hex[:8]}',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': f'cs_{uuid.uuid4().hex[:8]}',
                'payment_intent': pi,
                'metadata': metadata,
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            return client.post(
                '/bounties/stripe-webhook', data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'})

    def _sale_held(self, app, client, sample_user, login_as, price='50'):
        """A posted sale listing: held, unsecured, one photo."""
        app.config['POST_UPLOAD_FOLDER'] = '/tmp/test_deal_photos'
        login_as(client, 'testuser@example.com')
        resp = self._post_sale(client, price=price)
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal is not None
        assert deal.kind == 'sale'
        assert deal.status == 'held'
        assert deal.payment_status == 'unsecured'
        assert deal.payer_is_poster is False
        return deal

    def test_sale_floor_model(self, app, sample_user):
        """$5 is the sale floor — $4 raises, $5 passes, and the
        kwarg-order bypass is closed (price before kind)."""
        from models.deal import MIN_SALE_PRICE_CAD
        assert MIN_SALE_PRICE_CAD == 5
        with pytest.raises(ValueError):
            Deal(kind='sale', poster_id=sample_user.id, price=4,
                 title='Cheap item here', description='y' * 30)
        ok = Deal(kind='sale', poster_id=sample_user.id, price=5,
                  title='Five dollar item', description='y' * 30)
        db.session.add(ok)
        db.session.commit()
        with pytest.raises(ValueError):
            Deal(price=4, kind='sale', poster_id=sample_user.id,
                 title='Cheap item here', description='y' * 30)

    def test_sale_post_requires_photo_and_price(
            self, app, client, sample_user, login_as):
        """A sale listing needs a price of at least $5 AND at
        least one photo; a good post lists at once (held) with
        the photo saved and the pickup place stored."""
        app.config['POST_UPLOAD_FOLDER'] = '/tmp/test_deal_photos'
        login_as(client, 'testuser@example.com')
        # No photo.
        resp = self._post_sale(client, photo=False)
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'at least one photo' in resp.data
        # $4 is under the floor.
        resp = self._post_sale(client, price='4')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'at least $5' in resp.data
        # Free sale: no price to hold, so no Buy flow.
        resp = self._post_sale(client, price='0')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        # Bad extension.
        resp = client.post('/deals/post', data={
            'kind': 'sale', 'category': 'electronics',
            'title': 'Used road bike for sale',
            'description': 'A well-kept road bike, 54cm frame, new tires fitted.',
            'price': '50', 'currency': 'CAD',
            'pickup_location': 'Laval, QC',
            'attestation': 'y',
            'photos': [(io.BytesIO(b'not-an-image'), 'bike.exe')],
        }, content_type='multipart/form-data')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        # Good post: listed at once, photo saved.
        resp = self._post_sale(client)
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal.status == 'held'
        assert deal.payment_status == 'unsecured'
        assert deal.pickup_location == 'Laval, QC'
        assert len(deal.photos) == 1
        assert deal.photos[0].photo_url.startswith('/uploads/posts/')
        assert deal.photos[0].photo_url.endswith('bike.jpg')
        # Visible on the board BEFORE any payment, with photo and
        # pickup place; the detail shows the pickup instructions.
        resp = client.get('/deals/')
        assert b'Used road bike for sale' in resp.data
        assert deal.photos[0].photo_url.encode() in resp.data
        assert b'Pickup' in resp.data and b'Laval, QC' in resp.data
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Meet in person, inspect the item' in resp.data
        # (The Buy button itself is a buyer-only control — covered
        # by test_sale_board_filter_and_detail_buttons.)

    def test_sale_with_reward_rejected_at_form(
            self, app, client, sample_user, login_as):
        """Phase 2 keeps the referral reward rejected for sales:
        a sale has no take step, so there is no referrer flow to
        attach a reward to (follow-up, not half-built)."""
        login_as(client, 'testuser@example.com')
        resp = self._post_sale(client, referral_reward='50')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'referral or gig deal' in resp.data

    def test_sale_lifecycle_end_to_end(
            self, app, client, sample_user, second_user, login_as):
        """Post with photo -> buyer Buys/funds -> webhook secures
        + sets fulfiller -> seller marks handed over -> buyer
        confirms -> release to seller, exact cents. $50 sale:
        Stripe $1.75, base $48.25, platform $2.41, seller $45.84."""
        _set_stripe_keys()
        _connect_account(sample_user)  # the seller is the payee
        deal = self._sale_held(app, client, sample_user, login_as)
        # Take without paying must NOT lock the listing.
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'held'
        assert deal.fulfiller_id is None
        ok, _msg = take_deal(deal, second_user)
        assert ok is False
        # Buy: the fund route creates a manual-capture Checkout
        # session whose metadata carries the buyer.
        session = SimpleNamespace(url='https://checkout.stripe.test/buy')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = client.get(f'/deals/{deal.id}/fund')
        assert resp.status_code == 302
        assert resp.location == 'https://checkout.stripe.test/buy'
        kwargs = create.call_args.kwargs
        assert kwargs['payment_intent_data'] == {'capture_method': 'manual'}
        assert kwargs['metadata'] == {
            'deal_id': deal.id, 'buyer_id': second_user.id}
        assert second_user.id in kwargs['idempotency_key']
        assert kwargs['line_items'][0]['price_data']['unit_amount'] == 5000
        # Abandoning checkout stores nothing: the webhook never
        # lands, so the listing stays open with no fulfiller.
        deal = db.session.get(Deal, deal.id)
        assert deal.fulfiller_id is None
        assert deal.status == 'held'
        # The webhook lands: secured AND fulfiller set, active.
        resp = self._deal_webhook(client, deal.id, buyer_id=second_user.id)
        assert resp.status_code == 200
        deal = db.session.get(Deal, deal.id)
        assert deal.payment_status == 'secured'
        assert deal.stripe_payment_intent == 'pi_sale_test'
        assert deal.fulfiller_id == second_user.id
        assert deal.status == 'active'
        # The buyer cannot mark it handed over — only the seller.
        login_as(client, 'second@example.com')
        ok, _msg = mark_done(deal, second_user)
        assert ok is False
        assert deal.status == 'active'
        # The seller marks handed over: awaiting_confirmation,
        # 48h clock, and the seller's confirmation is set by the
        # handoff itself.
        login_as(client, 'testuser@example.com')
        resp = client.post(f'/deals/{deal.id}/mark-done')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'awaiting_confirmation'
        assert deal.seller_confirmed is True
        assert deal.buyer_confirmed is False
        assert deal.auto_release_delay() == timedelta(hours=48)
        # SQLite stores naive datetimes; utc_now() is aware —
        # normalize before comparing (same pattern as utils/deals).
        from datetime import timezone
        due_at = deal.auto_release_at
        if due_at.tzinfo is None:
            due_at = due_at.replace(tzinfo=timezone.utc)
        delay = due_at - utc_now()
        assert timedelta(hours=47, minutes=59) < delay < timedelta(hours=48, minutes=1)
        # The buyer confirms receipt: full capture + seller paid.
        login_as(client, 'second@example.com')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture') as capture, \
             _mock_transfers('tr_sale_seller'):
            resp = client.post(f'/deals/{deal.id}/confirm')
        assert resp.status_code == 302
        assert capture.called
        assert capture.call_args.kwargs['amount_to_capture'] == 5000
        seller = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert seller is not None
        assert seller.recipient_id == sample_user.id
        assert seller.amount == Decimal('45.84')
        assert seller.platform_fee == Decimal('2.41')
        assert seller.status == 'processing'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_sale_seller'))
        db.session.commit()
        assert seller.status == 'completed'
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'

    def test_poster_cannot_fund_own_sale_and_buyer_cannot_fund_gig(
            self, app, client, sample_user, second_user, login_as):
        """The fund route refuses the poster buying their own sale
        and refuses a buyer funding someone else's gig (the gig
        fund path is poster-only, byte-identical: metadata stays
        exactly {'deal_id': ...})."""
        _set_stripe_keys()
        sale = self._sale_held(app, client, sample_user, login_as)
        login_as(client, 'testuser@example.com')
        with patch('stripe.checkout.Session.create') as create:
            resp = client.get(f'/deals/{sale.id}/fund')
        assert resp.status_code == 302
        assert create.called is False
        assert db.session.get(Deal, sale.id).payment_status == 'unsecured'
        # A gig: the buyer cannot fund it, the poster can — with
        # the exact old metadata and idempotency key shape.
        gig = _make_deal(sample_user, status='draft',
                         payment_status='unsecured', price=100)
        login_as(client, 'second@example.com')
        with patch('stripe.checkout.Session.create') as create:
            resp = client.get(f'/deals/{gig.id}/fund')
        assert resp.status_code == 302
        assert create.called is False
        login_as(client, 'testuser@example.com')
        session = SimpleNamespace(url='https://checkout.stripe.test/gig')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = client.get(f'/deals/{gig.id}/fund')
        assert resp.status_code == 302
        kwargs = create.call_args.kwargs
        assert kwargs['metadata'] == {'deal_id': gig.id}
        assert kwargs['idempotency_key'] == f'deal-{gig.id}-10000'
        assert kwargs['payment_intent_data'] == {'capture_method': 'manual'}

    def test_second_buyer_checkout_cancels_hold(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """Two buyers fund while the listing is open; the first
        webhook wins and the second checkout's authorization is
        cancelled at once — the second buyer is never charged and
        the fulfiller stays the first buyer."""
        _set_stripe_keys()
        deal = self._sale_held(app, client, sample_user, login_as)
        session = SimpleNamespace(url='https://checkout.stripe.test/buy')
        login_as(client, 'second@example.com')
        with patch('stripe.checkout.Session.create',
                   return_value=session):
            assert client.get(f'/deals/{deal.id}/fund').status_code == 302
        login_as(client, 'third@example.com')
        with patch('stripe.checkout.Session.create',
                   return_value=session):
            assert client.get(f'/deals/{deal.id}/fund').status_code == 302
        resp = self._deal_webhook(client, deal.id, pi='pi_sale_first',
                                  buyer_id=second_user.id)
        assert resp.status_code == 200
        deal = db.session.get(Deal, deal.id)
        assert deal.fulfiller_id == second_user.id
        assert deal.status == 'active'
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            resp = self._deal_webhook(client, deal.id, pi='pi_sale_second',
                                      buyer_id=third_user.id)
        assert resp.status_code == 200
        assert cancel.called
        deal = db.session.get(Deal, deal.id)
        assert deal.fulfiller_id == second_user.id
        assert deal.stripe_payment_intent == 'pi_sale_first'

    def test_webhook_missing_payment_intent_skips_sale_securing(
            self, app, client, sample_user, second_user, login_as):
        """The missing-PI skip still holds for sales: no PI on the
        session means nothing is secured and no fulfiller is set."""
        _set_stripe_keys()
        deal = self._sale_held(app, client, sample_user, login_as)
        event = {
            'id': 'evt_sale_no_pi',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': 'cs_sale_no_pi',
                'payment_intent': None,
                'metadata': {'deal_id': deal.id,
                             'buyer_id': second_user.id},
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            resp = client.post(
                '/bounties/stripe-webhook', data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'})
        assert resp.status_code == 200
        deal = db.session.get(Deal, deal.id)
        assert deal.payment_status == 'unsecured'
        assert deal.fulfiller_id is None
        assert deal.status == 'held'

    def test_pickup_auto_release_48h(
            self, app, sample_user, second_user):
        """A quiet buyer: the hourly sweep releases the money to
        the seller 48h after handoff, with no confirmation from
        either side."""
        _set_stripe_keys()
        _connect_account(sample_user)  # the seller is the payee
        deal = _make_deal(sample_user, kind='sale', price=50,
                          category='electronics', status='draft',
                          payment_status='unsecured',
                          title='Used road bike for sale',
                          pickup_location='Laval, QC')
        assert deal.auto_release_delay() == timedelta(hours=48)
        assert mark_deal_secured(
            deal, 'pi_sale_test', fulfiller_id=second_user.id) is True
        assert deal.status == 'active'
        ok, _msg = mark_done(deal, sample_user)
        assert ok is True
        assert deal.status == 'awaiting_confirmation'
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_sale_auto')):
            released = auto_release_sweep()
        assert deal.id in released
        seller = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert seller is not None
        assert seller.amount == Decimal('45.84')
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_sale_auto'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    def test_dispute_not_as_described_freezes_money(
            self, app, sample_user, second_user, sample_admin):
        """The buyer inspects at pickup, finds it is not as
        described, and disputes: the money freezes, the release is
        refused, and an upheld dispute refunds the buyer."""
        _set_stripe_keys()
        deal = _make_deal(sample_user, kind='sale', price=50,
                          category='electronics', status='draft',
                          payment_status='unsecured',
                          title='Used road bike for sale',
                          pickup_location='Laval, QC')
        assert mark_deal_secured(
            deal, 'pi_sale_test', fulfiller_id=second_user.id) is True
        ok, _msg = mark_done(deal, sample_user)
        assert ok is True
        dispute, error = open_dispute(
            deal, second_user, 'The bike has a cracked frame, not as described at all.')
        assert error is None
        assert deal.status == 'disputed'
        ok, msg = release_deal_escrow(deal, require_both=False)
        assert ok is False
        assert 'dispute' in msg.lower()
        assert auto_release_sweep() == []
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.Refund.create',
                   return_value=SimpleNamespace(id='re_sale')) as refund, \
             _mock_transfer_list_empty():
            ok, _msg = resolve_dispute(dispute, sample_admin, 'upheld',
                                       'Refund the buyer.')
        assert ok is True
        assert refund.called
        assert refund.call_args.kwargs['amount'] == 5000
        assert refund.call_args.kwargs['payment_intent'] == 'pi_sale_test'
        assert deal.status == 'refunded'
        assert deal.payment_status == 'refunded'

    def test_event_date_montreal_today(
            self, app, client, sample_user, login_as):
        """The service-date past-check uses the Montreal date, not
        the server-local (UTC) date: at 02:00 UTC on Dec 9 — 21:00
        EST on Dec 8 — Dec 8 is still today in Montreal and must
        be accepted, while Dec 7 is past."""
        from datetime import datetime as _dt

        class _FixedDatetime:
            @staticmethod
            def now(tz=None):
                # 21:00 EST Dec 8 == 02:00 UTC Dec 9. The stub
                # returns Toronto wall time, like
                # datetime.now(ZoneInfo('America/Toronto')) does.
                return _dt(2026, 12, 8, 21, 0, tzinfo=tz)

        login_as(client, 'testuser@example.com')
        with patch('blueprints.deals.forms.datetime', _FixedDatetime):
            resp = client.post('/deals/post', data={
                'kind': 'gig', 'category': 'cleaning',
                'title': 'Deep clean my apartment',
                'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
                'price': '80', 'currency': 'CAD',
                'event_date': '2026-12-08',
                'attestation': 'y',
            })
        assert resp.status_code == 302
        assert Deal.query.count() == 1
        with patch('blueprints.deals.forms.datetime', _FixedDatetime):
            resp = client.post('/deals/post', data={
                'kind': 'gig', 'category': 'cleaning',
                'title': 'Deep clean my apartment',
                'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
                'price': '80', 'currency': 'CAD',
                'event_date': '2026-12-07',
                'attestation': 'y',
            })
        assert resp.status_code == 200
        assert b'cannot be in the past' in resp.data
        assert Deal.query.count() == 1

    def test_sale_board_filter_and_detail_buttons(
            self, app, client, sample_user, second_user, login_as):
        """Sale kind filters on the board; the detail shows Buy to
        a buyer and no Buy (and no Take) to the seller."""
        deal = self._sale_held(app, client, sample_user, login_as)
        resp = client.get('/deals/?kind=sale')
        assert b'Used road bike for sale' in resp.data
        resp = client.get('/deals/?kind=gig')
        assert b'Used road bike for sale' not in resp.data
        # The seller sees no Buy button on their own listing.
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'>Buy<' not in resp.data
        assert b'Take this deal' not in resp.data
        # The buyer sees Buy, not Take.
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'>Buy<' in resp.data
        assert b'Take this deal' not in resp.data


# ---------------------------------------------------------------------------
# Phase 2 fix round — regression tests (MUST + SHOULD items)
# ---------------------------------------------------------------------------

class TestPhase2Fixes:
    def _post_deal(self, client, kind='sale', price='50', photos=(),
                   **overrides):
        """Post a deal via the route with the given photo uploads
        (a list of (BytesIO, filename) tuples)."""
        if kind == 'sale':
            data = {
                'kind': 'sale', 'category': 'electronics',
                'title': 'Used road bike for sale',
                'description': 'A well-kept road bike, 54cm frame, new tires fitted.',
                'price': price, 'currency': 'CAD',
                'pickup_location': 'Laval, QC', 'attestation': 'y',
            }
        else:
            data = {
                'kind': kind, 'category': 'cleaning',
                'title': 'Deep clean my apartment',
                'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
                'price': price, 'currency': 'CAD',
                'attestation': 'y',
            }
        data.update(overrides)
        if photos:
            data['photos'] = list(photos)
        return client.post('/deals/post', data=data,
                           content_type='multipart/form-data')

    def _deal_webhook(self, client, deal_id, pi='pi_sale_test',
                      buyer_id=None):
        metadata = {'deal_id': deal_id}
        if buyer_id:
            metadata['buyer_id'] = buyer_id
        event = {
            'id': f'evt_{uuid.uuid4().hex[:8]}',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': f'cs_{uuid.uuid4().hex[:8]}',
                'payment_intent': pi,
                'metadata': metadata,
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            return client.post(
                '/bounties/stripe-webhook', data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'})

    def _sale_held(self, app, client, sample_user, login_as, tmp_path=None):
        """A posted sale listing: held, unsecured, one photo."""
        if tmp_path is not None:
            app.config['POST_UPLOAD_FOLDER'] = str(tmp_path / 'photos')
        else:
            app.config['POST_UPLOAD_FOLDER'] = '/tmp/test_deal_photos'
        login_as(client, 'testuser@example.com')
        resp = self._post_deal(
            client, photos=[(io.BytesIO(b'fake-jpeg-bytes'), 'bike.jpg')])
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal is not None
        assert deal.kind == 'sale'
        assert deal.status == 'held'
        return deal

    def test_two_buyer_webhooks_race_threaded(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """MUST-FIX 1: two checkout.session.completed events for
        two different buyers, delivered concurrently on two
        sessions — only the first wins; the loser's authorization
        is cancelled and the fulfiller stays the first buyer."""
        _set_stripe_keys()
        deal = self._sale_held(app, client, sample_user, login_as)
        deal_id = deal.id
        loaded = threading.Barrier(2)
        first_committed = threading.Event()
        results = {}

        def secure(buyer_id, pi, first):
            with app.app_context():
                d = db.session.get(Deal, deal_id)
                assert d.fulfiller_id is None  # stale, pre-race load
                # Detach the stale object and drop this thread's
                # session (releasing its SQLite read lock) so the
                # other thread's commit is never blocked behind it;
                # the object is re-attached below, still stale.
                db.session.expunge(d)
                db.session.remove()
                loaded.wait(timeout=10)
                if not first:
                    assert first_committed.wait(timeout=10)
                db.session.add(d)
                with patch('stripe.PaymentIntent.retrieve',
                           return_value=_mock_pi('requires_capture')), \
                     patch('stripe.PaymentIntent.cancel') as cancel:
                    ok = mark_deal_secured(d, pi, fulfiller_id=buyer_id)
                    results[pi] = (ok, cancel.called)
                db.session.commit()
                if first:
                    first_committed.set()

        t1 = threading.Thread(
            target=secure, args=(second_user.id, 'pi_race_first', True))
        t2 = threading.Thread(
            target=secure, args=(third_user.id, 'pi_race_second', False))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        assert not t1.is_alive() and not t2.is_alive()
        assert results['pi_race_first'] == (True, False)
        assert results['pi_race_second'] == (False, True)
        db.session.expire_all()
        stored = db.session.get(Deal, deal_id)
        assert stored.fulfiller_id == second_user.id
        assert stored.stripe_payment_intent == 'pi_race_first'
        assert stored.status == 'active'

    def test_long_filename_photo_posts(
            self, app, client, sample_user, login_as, tmp_path):
        """MUST-FIX 2(i): a 240-char original filename used to build
        a 290-char stored name and 500 the post (Errno 36) — the
        stored name is truncated now, the photo saves, the listing
        goes live."""
        app.config['POST_UPLOAD_FOLDER'] = str(tmp_path / 'photos')
        login_as(client, 'testuser@example.com')
        long_name = 'a' * 240 + '.jpg'
        resp = self._post_deal(
            client, photos=[(io.BytesIO(b'fake-jpeg-bytes'), long_name)])
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal is not None
        assert len(deal.photos) == 1
        stored = deal.photos[0].photo_url.rsplit('/', 1)[-1]
        assert len(stored.encode('utf-8')) <= 200
        assert stored.endswith('.jpg')
        assert (tmp_path / 'photos' / stored).exists()

    def test_photo_save_failure_leaves_no_deal_no_orphan(
            self, app, client, sample_user, login_as, tmp_path):
        """MUST-FIX 2(ii): a photo-save failure returns the form
        (no 500) and leaves NO live deal row and NO orphaned file
        on disk — including a partial failure where photo 1 saved
        and photo 2 raised."""
        from werkzeug.datastructures import FileStorage
        folder = tmp_path / 'photos'
        app.config['POST_UPLOAD_FOLDER'] = str(folder)
        login_as(client, 'testuser@example.com')
        # Total failure: every save raises.
        with patch.object(FileStorage, 'save',
                          side_effect=OSError('disk full')):
            resp = self._post_deal(
                client,
                photos=[(io.BytesIO(b'fake-jpeg-bytes'), 'bike.jpg')])
        assert resp.status_code == 200
        assert b'could not be saved' in resp.data
        assert Deal.query.count() == 0
        assert not folder.exists() or list(folder.iterdir()) == []
        # Partial failure: photo 1 really writes, photo 2 raises.
        orig_save = FileStorage.save
        calls = {'n': 0}

        def flaky_save(self, dst, *args, **kwargs):
            calls['n'] += 1
            if calls['n'] >= 2:
                raise OSError('disk full')
            return orig_save(self, dst, *args, **kwargs)

        with patch.object(FileStorage, 'save', flaky_save):
            resp = self._post_deal(client, photos=[
                (io.BytesIO(b'fake-jpeg-bytes'), 'one.jpg'),
                (io.BytesIO(b'fake-jpeg-bytes'), 'two.jpg'),
            ])
        assert resp.status_code == 200
        assert b'could not be saved' in resp.data
        assert Deal.query.count() == 0
        assert list(folder.iterdir()) == []

    def test_gig_and_referral_photos_saved_and_cap_enforced(
            self, app, client, sample_user, login_as, tmp_path):
        """SHOULD-FIX 3: photos are saved for every kind, not just
        sales — and the 5-photo cap is enforced inside
        _save_deal_photos, not only in the form."""
        from blueprints.deals.routes import _save_deal_photos
        app.config['POST_UPLOAD_FOLDER'] = str(tmp_path / 'photos')
        login_as(client, 'testuser@example.com')
        resp = self._post_deal(
            client, kind='gig', price='80',
            photos=[(io.BytesIO(b'fake-jpeg-bytes'), 'clean.jpg')])
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal.kind == 'gig'
        assert len(deal.photos) == 1
        assert deal.photos[0].photo_url.endswith('clean.jpg')
        # Cap: 7 files in, 5 photos saved, 5 files on disk.
        deal2 = _make_deal(sample_user, price=100)
        files = [
            SimpleNamespace(
                filename=f'p{i}.jpg',
                save=lambda path: open(path, 'wb').write(b'x'))
            for i in range(7)
        ]
        saved, _paths = _save_deal_photos(deal2, files)
        assert saved == 5
        assert len(list((tmp_path / 'photos').iterdir())) == 6  # 1 + 5

    def test_dismissed_dispute_from_active_returns_to_active(
            self, app, sample_user, second_user, sample_admin):
        """SHOULD-FIX 4: a dispute opened pre-handoff (status
        'active') returns the deal to 'active' on dismissal — no
        fresh 48h clock, no confirmation reset. A dispute opened
        from awaiting_confirmation still returns there with the
        fresh clock and reset confirmations."""
        _set_stripe_keys()
        deal = _make_deal(sample_user, kind='sale', price=50,
                          category='electronics', status='draft',
                          payment_status='unsecured',
                          title='Used road bike for sale',
                          pickup_location='Laval, QC')
        assert mark_deal_secured(
            deal, 'pi_sale_test', fulfiller_id=second_user.id) is True
        assert deal.status == 'active'
        dispute, _err = open_dispute(
            deal, second_user, 'The bike is not as described at all.')
        assert dispute is not None
        assert dispute.pre_dispute_status == 'active'
        db.session.commit()
        stored = db.session.get(DealDispute, dispute.id)
        assert stored.pre_dispute_status == 'active'
        ok, _msg = resolve_dispute(
            dispute, sample_admin, 'dismissed', 'No fault found.')
        assert ok is True
        assert deal.status == 'active'
        assert deal.buyer_confirmed is False
        assert deal.seller_confirmed is False
        assert deal.auto_release_at is None
        # Awaiting-confirmation origin: the old behaviour holds.
        gig = _make_deal(sample_user, price=100)
        take_deal(gig, second_user)
        mark_done(gig, second_user)
        gig.buyer_confirmed = True
        gig.seller_confirmed = True
        db.session.commit()
        dispute2, _err = open_dispute(
            gig, sample_user, 'Work was not done properly at all.')
        assert dispute2.pre_dispute_status == 'awaiting_confirmation'
        ok, _msg = resolve_dispute(
            dispute2, sample_admin, 'dismissed', 'No fault found.')
        assert ok is True
        assert gig.status == 'awaiting_confirmation'
        assert gig.buyer_confirmed is False
        assert gig.seller_confirmed is False
        assert gig.auto_release_at > utc_now() + timedelta(days=2)

    def test_uncapturable_capture_cancels_deal_transient_retries(
            self, app, sample_user, second_user):
        """SHOULD-FIX 5: a capture that fails because the
        PaymentIntent is expired/canceled cancels the deal instead
        of being retried forever by the hourly sweep; a transient
        Stripe error leaves the deal awaiting_confirmation."""
        _set_stripe_keys()
        _connect_account(sample_user)  # the seller is the payee
        deal = _make_deal(sample_user, kind='sale', price=50,
                          category='electronics', status='draft',
                          payment_status='unsecured',
                          title='Used road bike for sale',
                          pickup_location='Laval, QC')
        assert mark_deal_secured(
            deal, 'pi_sale_test', fulfiller_id=second_user.id) is True
        assert mark_done(deal, sample_user)[0] is True
        assert deal.status == 'awaiting_confirmation'
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('canceled')):
            ok, msg = release_deal_escrow(deal, require_both=False)
        assert ok is False
        assert 'cancelled' in msg.lower()
        assert db.session.get(Deal, deal.id).status == 'cancelled'
        # Transient failure: the deal stays open for the retry.
        deal2 = _make_deal(sample_user, kind='sale', price=50,
                           category='electronics', status='draft',
                           payment_status='unsecured',
                           title='Second road bike for sale',
                           pickup_location='Laval, QC')
        assert mark_deal_secured(
            deal2, 'pi_sale_test2', fulfiller_id=second_user.id) is True
        assert mark_done(deal2, sample_user)[0] is True
        with patch('utils.deals.ensure_captured',
                   return_value=(False, 'Connection timed out')):
            ok, _msg = release_deal_escrow(deal2, require_both=False)
        assert ok is False
        assert db.session.get(Deal, deal2.id).status == \
            'awaiting_confirmation'

    def test_webhook_rejects_unknown_and_deactivated_buyer(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """SHOULD-FIX 6: the webhook never secures a deal for a
        buyer who does not exist or is deactivated — the
        authorization is cancelled and the listing stays open."""
        _set_stripe_keys()
        deal = self._sale_held(app, client, sample_user, login_as)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            resp = self._deal_webhook(
                client, deal.id, pi='pi_ghost_buyer',
                buyer_id=str(uuid.uuid4()))
        assert resp.status_code == 200
        assert cancel.called
        deal = db.session.get(Deal, deal.id)
        assert deal.fulfiller_id is None
        assert deal.status == 'held'
        # Deactivated buyer: same treatment.
        from models.user import User
        deactivated = db.session.get(User, second_user.id)
        deactivated.is_active = False
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            resp = self._deal_webhook(
                client, deal.id, pi='pi_dead_buyer',
                buyer_id=second_user.id)
        assert resp.status_code == 200
        assert cancel.called
        deal = db.session.get(Deal, deal.id)
        assert deal.fulfiller_id is None
        assert deal.status == 'held'

    def test_fund_deal_validates_funder(
            self, app, sample_user, second_user):
        """SHOULD-FIX 6 (fund side): fund_deal only accepts a
        funder_id on a sale, and never the poster."""
        _set_stripe_keys()
        gig = _make_deal(sample_user, kind='gig', price=100,
                         status='draft', payment_status='unsecured')
        with pytest.raises(ValueError):
            fund_deal(gig, 'https://paid2match.work/ok',
                      'https://paid2match.work/cancel',
                      funder_id=second_user.id)
        sale = _make_deal(sample_user, kind='sale', price=50,
                          category='electronics', status='held',
                          payment_status='unsecured',
                          title='Used bike for sale here')
        with pytest.raises(ValueError):
            fund_deal(sale, 'https://paid2match.work/ok',
                      'https://paid2match.work/cancel',
                      funder_id=sample_user.id)
        session = SimpleNamespace(url='https://checkout.stripe.test/buy')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            url = fund_deal(sale, 'https://paid2match.work/ok',
                            'https://paid2match.work/cancel',
                            funder_id=second_user.id)
        assert url == 'https://checkout.stripe.test/buy'
        assert create.call_args.kwargs['metadata'] == {
            'deal_id': sale.id, 'buyer_id': second_user.id}

    def test_zero_price_sale_rejected_at_model(self, app, sample_user):
        """SHOULD-FIX 7: a $0 sale row is a bricked listing — the
        model forbids None/0 sale prices (a priced sale and a free
        gig still pass)."""
        with pytest.raises(ValueError):
            Deal(kind='sale', poster_id=sample_user.id, price=0,
                 title='Free item here', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='sale', poster_id=sample_user.id,
                 title='Free item here', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(price=0, kind='sale', poster_id=sample_user.id,
                 title='Free item here', description='y' * 30)
        free_gig = Deal(kind='gig', poster_id=sample_user.id, price=0,
                        title='Free gig here', description='y' * 30)
        db.session.add(free_gig)
        db.session.commit()

    def test_montreal_today_logs_warning_on_fallback(self):
        """SHOULD-FIX 8: when the Montreal timezone is unavailable
        the fallback to the server-local date is logged, not
        silent. Asserted on the logger mock directly (not caplog):
        pytest's global log capture proved order-sensitive in the
        full suite, while the warning call itself is what matters."""
        from datetime import date as _date
        from unittest.mock import patch as _patch

        class _RaisingDatetime:
            @staticmethod
            def now(tz=None):
                raise Exception('tzdata missing')

        from blueprints.deals.forms import montreal_today
        with _patch('blueprints.deals.forms.logger') as mock_logger:
            with patch('blueprints.deals.forms.datetime',
                       _RaisingDatetime):
                assert montreal_today() == _date.today()
        assert mock_logger.warning.called
        assert 'tzdata' in str(mock_logger.warning.call_args)

    def test_photo_positions_follow_upload_order(
            self, app, client, sample_user, login_as, tmp_path):
        """SHOULD-FIX 9: photos carry their upload-order position
        and the board card (photos[0]) is the first upload, not
        whichever row shares a created_at timestamp."""
        app.config['POST_UPLOAD_FOLDER'] = str(tmp_path / 'photos')
        login_as(client, 'testuser@example.com')
        resp = self._post_deal(client, photos=[
            (io.BytesIO(b'fake-jpeg-bytes'), 'first.jpg'),
            (io.BytesIO(b'fake-jpeg-bytes'), 'second.jpg'),
            (io.BytesIO(b'fake-jpeg-bytes'), 'third.jpg'),
        ])
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert [p.position for p in deal.photos] == [0, 1, 2]
        assert deal.photos[0].photo_url.endswith('first.jpg')
        assert deal.photos[1].photo_url.endswith('second.jpg')
        assert deal.photos[2].photo_url.endswith('third.jpg')


# ---------------------------------------------------------------------------
# Phase 3 — Deposits & bookings (no-show rules, buyer-no-show release)
# ---------------------------------------------------------------------------

class TestPhase3Deposit:
    def _post_deposit(self, client, price='50', **overrides):
        """Post a booking deposit via the route: service, booking
        date + time, place, deposit amount."""
        data = {
            'kind': 'deposit', 'category': 'cleaning',
            'title': 'Deep clean before moving out',
            'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
            'price': price, 'currency': 'CAD',
            'location': 'Laval, QC',
            'event_date': '2027-01-15',
            'event_time': '14:30',
            'attestation': 'y',
        }
        data.update(overrides)
        return client.post('/deals/post', data=data)

    def _deal_webhook(self, client, deal_id, pi='pi_deposit_test'):
        """Deliver a checkout.session.completed event for a
        poster-funded deal Checkout session (no buyer_id — the
        poster funded, like a gig)."""
        event = {
            'id': f'evt_{uuid.uuid4().hex[:8]}',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': f'cs_{uuid.uuid4().hex[:8]}',
                'payment_intent': pi,
                'metadata': {'deal_id': deal_id},
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            return client.post(
                '/bounties/stripe-webhook', data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'})

    def _deposit_active(self, app, sample_user, second_user, price=50):
        """A funded deposit, taken by the provider (second_user):
        held/secured -> active. The booking is in the PAST
        (yesterday 14:30): the mark-done booking gate only lets
        the provider mark a deposit done after the booking
        happened — a future booking is covered by the
        refused-before-booking tests below."""
        deal = _make_deal(
            sample_user, kind='deposit', price=price,
            category='cleaning', title='Deep clean before moving out',
            location='Laval, QC',
            event_date=_past_booking_datetime(),
            event_time=time(14, 30))
        assert take_deal(deal, second_user)[0] is True
        assert deal.status == 'active'
        return deal

    def test_deposit_floor_model(self, app, sample_user):
        """$20 is the deposit floor — $19 raises, $20 passes, the
        kwarg-order bypass is closed (price before kind), and a $0
        deposit (a booking with no money held) passes like a free
        gig."""
        from models.deal import MIN_DEPOSIT_PRICE_CAD
        assert MIN_DEPOSIT_PRICE_CAD == 20
        with pytest.raises(ValueError):
            Deal(kind='deposit', poster_id=sample_user.id, price=19,
                 title='Cheap deposit here', description='y' * 30)
        ok = Deal(kind='deposit', poster_id=sample_user.id, price=20,
                  title='Twenty dollar deposit', description='y' * 30)
        db.session.add(ok)
        db.session.commit()
        with pytest.raises(ValueError):
            Deal(price=19, kind='deposit', poster_id=sample_user.id,
                 title='Cheap deposit here', description='y' * 30)
        free = Deal(kind='deposit', poster_id=sample_user.id, price=0,
                    title='Free booking here', description='y' * 30)
        db.session.add(free)
        db.session.commit()

    def test_deposit_floor_at_form(self, app, client, sample_user,
                                   login_as):
        """The post form rejects a $19 deposit and accepts $20."""
        login_as(client, 'testuser@example.com')
        resp = self._post_deposit(client, price='19')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'at least $20' in resp.data
        resp = self._post_deposit(client, price='20')
        assert resp.status_code == 302
        assert Deal.query.count() == 1

    def test_deposit_post_stores_booking_fields(
            self, app, client, sample_user, login_as):
        """Posting a deposit stores the booking date, time, place
        and deposit amount; the post page shows the no-show rules
        only once the deposit kind is selected (GET ?kind=deposit),
        never on a plain GET; and the deposit is a draft waiting
        for the buyer to fund it (poster funds, like a gig)."""
        login_as(client, 'testuser@example.com')
        resp = client.get('/deals/post')
        assert resp.status_code == 200
        assert b'no-show rules' not in resp.data
        resp = client.get('/deals/post?kind=deposit')
        assert resp.status_code == 200
        assert b'no-show rules' in resp.data
        assert b'provider keeps the deposit' in resp.data
        resp = client.get('/deals/post?kind=gig')
        assert resp.status_code == 200
        assert b'no-show rules' not in resp.data
        resp = self._post_deposit(client)
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal is not None
        assert deal.kind == 'deposit'
        assert deal.status == 'draft'
        assert deal.payer_is_poster is True
        assert deal.price == Decimal('50')
        assert deal.location == 'Laval, QC'
        assert '2027-01-15' in str(deal.event_date)
        assert deal.event_time_display == '14:30'
        assert deal.buyer_no_show is False
        # The kind selector offers deposit now.
        resp = client.get('/deals/post?kind=deposit')
        assert resp.status_code == 200
        assert b'selected value="deposit"' in resp.data

    def test_deposit_with_reward_rejected_at_form(
            self, app, client, sample_user, login_as):
        """Phase 3 keeps the referral reward rejected for deposits,
        like sales: there is no referrer flow for this kind yet, so
        the money would be funded with nobody able to earn it
        (follow-up, not half-built)."""
        login_as(client, 'testuser@example.com')
        resp = self._post_deposit(client, referral_reward='50')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'referral or gig deal' in resp.data

    def test_deposit_lifecycle_end_to_end(
            self, app, client, sample_user, second_user, login_as):
        """Post -> buyer funds (manual-capture hold) -> webhook
        secures -> provider takes -> provider marks service done
        -> buyer confirms -> provider confirms -> release to the
        provider, exact cents. $50 deposit: Stripe $1.75, base
        $48.25, platform $2.41, provider $45.84."""
        _set_stripe_keys()
        _connect_account(second_user)  # the provider is the payee
        login_as(client, 'testuser@example.com')
        resp = self._post_deposit(client)
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal.kind == 'deposit'
        assert deal.status == 'draft'
        # Fund: the poster funds, metadata stays exactly
        # {'deal_id': ...} — no buyer_id, like a gig.
        session = SimpleNamespace(url='https://checkout.stripe.test/dep')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = client.get(f'/deals/{deal.id}/fund')
        assert resp.status_code == 302
        assert resp.location == 'https://checkout.stripe.test/dep'
        kwargs = create.call_args.kwargs
        assert kwargs['payment_intent_data'] == {'capture_method': 'manual'}
        assert kwargs['metadata'] == {'deal_id': deal.id}
        assert kwargs['idempotency_key'] == f'deal-{deal.id}-5000'
        assert kwargs['line_items'][0]['price_data']['unit_amount'] == 5000
        # The webhook lands: secured, held, still untaken.
        resp = self._deal_webhook(client, deal.id)
        assert resp.status_code == 200
        deal = db.session.get(Deal, deal.id)
        assert deal.payment_status == 'secured'
        assert deal.stripe_payment_intent == 'pi_deposit_test'
        assert deal.status == 'held'
        assert deal.fulfiller_id is None
        # The provider takes it, the service happens.
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert deal.fulfiller_id == second_user.id
        # Time passes: the booking (posted for 2027-01-15) has now
        # happened, so the provider may mark it done — the booking
        # gate refuses a mark before the booking datetime.
        deal.event_date = _past_booking_datetime()
        db.session.commit()
        # The provider marks the service done (48h clock).
        resp = client.post(f'/deals/{deal.id}/mark-done')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'awaiting_confirmation'
        assert deal.buyer_no_show is False
        assert deal.auto_release_delay() == timedelta(hours=48)
        # The buyer confirms, then the provider confirms: release.
        login_as(client, 'testuser@example.com')
        resp = client.post(f'/deals/{deal.id}/confirm')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'awaiting_confirmation'
        login_as(client, 'second@example.com')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture') as capture, \
             _mock_transfers('tr_dep_provider'):
            resp = client.post(f'/deals/{deal.id}/confirm')
        assert resp.status_code == 302
        assert capture.called
        assert capture.call_args.kwargs['amount_to_capture'] == 5000
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout is not None
        assert payout.recipient_id == second_user.id
        assert payout.amount == Decimal('45.84')
        assert payout.platform_fee == Decimal('2.41')
        assert payout.status == 'processing'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_dep_provider'))
        db.session.commit()
        assert payout.status == 'completed'
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'

    def test_provider_no_show_dispute_upheld_refunds(
            self, app, sample_user, second_user, sample_admin):
        """The provider never shows up: the buyer disputes from
        'active', the money freezes (release refused, sweep
        skips it), and an upheld dispute refunds the exact
        deposit — $50 back to the buyer."""
        _set_stripe_keys()
        deal = self._deposit_active(app, sample_user, second_user)
        dispute, error = open_dispute(
            deal, sample_user,
            'The provider never showed up for the booking at all.')
        assert error is None
        assert deal.status == 'disputed'
        ok, msg = release_deal_escrow(deal, require_both=False)
        assert ok is False
        assert 'dispute' in msg.lower()
        assert auto_release_sweep() == []
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.Refund.create',
                   return_value=SimpleNamespace(id='re_dep')) as refund, \
             _mock_transfer_list_empty():
            ok, _msg = resolve_dispute(dispute, sample_admin, 'upheld',
                                       'Provider no-show — refund the buyer.')
        assert ok is True
        assert refund.called
        assert refund.call_args.kwargs['amount'] == 5000
        assert refund.call_args.kwargs['payment_intent'] == 'pi_deal_test'
        assert deal.status == 'refunded'
        assert deal.payment_status == 'refunded'

    def test_buyer_no_show_auto_release_pays_provider(
            self, app, sample_user, second_user):
        """The buyer doesn't show: the provider marks buyer
        no-show, the 48h clock runs, and the quiet sweep releases
        the deposit to the provider — $45.84 on a $50 deposit.
        A buyer no-show by the buyer themselves, or on a gig, is
        refused."""
        _set_stripe_keys()
        _connect_account(second_user)  # the provider is the payee
        deal = self._deposit_active(app, sample_user, second_user)
        # Only the provider can mark it, and only on a deposit.
        ok, _msg = mark_done(deal, sample_user, buyer_no_show=True)
        assert ok is False
        assert deal.status == 'active'
        gig = _make_deal(sample_user, price=100)
        take_deal(gig, second_user)
        ok, _msg = mark_done(gig, second_user, buyer_no_show=True)
        assert ok is False
        assert gig.status == 'active'
        assert gig.buyer_no_show is False
        # The provider marks the buyer a no-show.
        ok, msg = mark_done(deal, second_user, buyer_no_show=True)
        assert ok is True
        assert 'no-show' in msg
        assert deal.buyer_no_show is True
        assert deal.status == 'awaiting_confirmation'
        assert deal.auto_release_delay() == timedelta(hours=48)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_dep_noshow')):
            released = auto_release_sweep()
        assert deal.id in released
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout is not None
        assert payout.recipient_id == second_user.id
        assert payout.amount == Decimal('45.84')
        assert payout.platform_fee == Decimal('2.41')
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_dep_noshow'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    def test_buyer_no_show_dispute_freezes_then_dismissal_releases(
            self, app, sample_user, second_user, sample_admin):
        """The buyer disputes inside the window after a
        buyer-no-show mark: the money freezes until the arbiter
        decides. Dismissed, the deal returns to
        awaiting_confirmation with the no-show flag still recorded,
        and the sweep then releases the deposit to the provider."""
        _set_stripe_keys()
        _connect_account(second_user)  # the provider is the payee
        deal = self._deposit_active(app, sample_user, second_user)
        ok, _msg = mark_done(deal, second_user, buyer_no_show=True)
        assert ok is True
        assert deal.buyer_no_show is True
        dispute, error = open_dispute(
            deal, sample_user,
            'I did show up — the provider is wrong about this.')
        assert error is None
        assert deal.status == 'disputed'
        ok, msg = release_deal_escrow(deal, require_both=False)
        assert ok is False
        assert 'dispute' in msg.lower()
        assert auto_release_sweep() == []
        ok, _msg = resolve_dispute(
            dispute, sample_admin, 'dismissed',
            'The thread shows the provider waited at the door.')
        assert ok is True
        assert deal.status == 'awaiting_confirmation'
        assert deal.buyer_no_show is True
        assert deal.auto_release_at > utc_now() + timedelta(hours=47)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_dep_dismiss')):
            released = auto_release_sweep()
        assert deal.id in released
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout is not None
        assert payout.amount == Decimal('45.84')
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_dep_dismiss'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    def test_deposit_board_filter_and_detail_buttons(
            self, app, client, sample_user, second_user, login_as):
        """Deposit kind filters on the board; the board card and
        the detail show the booking date, time and place plus the
        no-show rules; the provider sees 'Mark service done' and
        'Buyer didn't show', the buyer sees neither mark-done
        button."""
        deal = _make_deal(
            sample_user, kind='deposit', price=50,
            category='cleaning', title='Deep clean before moving out',
            location='Laval, QC',
            event_date=datetime(2027, 1, 15, 14, 30),
            event_time=time(14, 30))
        resp = client.get('/deals/?kind=deposit')
        assert b'Deep clean before moving out' in resp.data
        assert b'Booking date' in resp.data
        assert b'14:30' in resp.data
        assert b'Laval, QC' in resp.data
        resp = client.get('/deals/?kind=gig')
        assert b'Deep clean before moving out' not in resp.data
        # Detail: booking info + no-show rules, public.
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Booking date' in resp.data
        assert b'January 15, 2027' in resp.data
        assert b'Booking time' in resp.data
        assert b'14:30' in resp.data
        assert b'no-show rules' in resp.data
        assert b'provider keeps the deposit' in resp.data
        # The buyer (poster) sees no mark-done button.
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'Mark service done' not in resp.data
        assert b'Buyer didn' not in resp.data
        # The provider takes it, then sees both mark-done buttons.
        take_deal(deal, second_user)
        db.session.commit()
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Mark service done' in resp.data
        assert b'Buyer didn' in resp.data
        # The booking (2027-01-15) has not happened yet in real
        # time, so the provider cannot mark it done until it has:
        # move the booking to the past first (time passing).
        deal.event_date = _past_booking_datetime()
        db.session.commit()
        # The provider marks buyer no-show via the route: the flag
        # shows on the detail page.
        resp = client.post(
            f'/deals/{deal.id}/mark-done',
            data={'buyer_no_show': '1'})
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.buyer_no_show is True
        assert deal.status == 'awaiting_confirmation'
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'provider says the buyer didn' in resp.data

    # -- Phase 3 fix round (audit 2026-12-08) --------------------

    def test_mark_done_refused_before_booking_allowed_after(
            self, app, sample_user, second_user):
        """M1: the provider cannot mark a deposit done — normal or
        no-show — before the booking datetime. The 48h clock would
        otherwise pay them before the event happens. After the
        booking datetime, both marks are allowed. With no time
        set, the booking runs to the end of the event_date."""
        for no_show in (True, False):
            deal = _make_deal(
                sample_user, kind='deposit', price=50,
                category='cleaning',
                title='Deep clean before moving out',
                event_date=_future_booking_datetime(),
                event_time=time(14, 30))
            assert take_deal(deal, second_user)[0] is True
            ok, msg = mark_done(deal, second_user, buyer_no_show=no_show)
            assert ok is False
            assert 'hasn' in msg and 'happened yet' in msg
            assert deal.status == 'active'
            assert deal.auto_release_at is None
            assert deal.buyer_no_show is False
        for no_show in (True, False):
            deal = _make_deal(
                sample_user, kind='deposit', price=50,
                category='cleaning',
                title='Deep clean before moving out',
                event_date=_past_booking_datetime(),
                event_time=time(14, 30))
            assert take_deal(deal, second_user)[0] is True
            ok, _msg = mark_done(deal, second_user, buyer_no_show=no_show)
            assert ok is True
            assert deal.status == 'awaiting_confirmation'
            assert deal.buyer_no_show is no_show
        # No time set: two days out is still the future (refused),
        # two days ago is over (allowed) — the booking runs to the
        # end of the event_date.
        deal = _make_deal(
            sample_user, kind='deposit', price=50, category='cleaning',
            title='Deep clean before moving out',
            event_date=datetime.now() + timedelta(days=2),
            event_time=None)
        assert take_deal(deal, second_user)[0] is True
        ok, _msg = mark_done(deal, second_user)
        assert ok is False
        assert deal.status == 'active'
        deal = _make_deal(
            sample_user, kind='deposit', price=50, category='cleaning',
            title='Deep clean before moving out',
            event_date=datetime.now() - timedelta(days=2),
            event_time=None)
        assert take_deal(deal, second_user)[0] is True
        ok, _msg = mark_done(deal, second_user)
        assert ok is True
        assert deal.status == 'awaiting_confirmation'

    def test_mark_done_dateless_deposit_no_show_refused_normal_allowed(
            self, app, sample_user, second_user):
        """M1: a deposit with no event_date has no booking to wait
        for — the provider may mark it done normally, but cannot
        mark a buyer no-show: there is no booking the buyer could
        have missed."""
        deal = _make_deal(
            sample_user, kind='deposit', price=50, category='cleaning',
            title='Deep clean before moving out')
        assert take_deal(deal, second_user)[0] is True
        ok, _msg = mark_done(deal, second_user, buyer_no_show=True)
        assert ok is False
        assert deal.status == 'active'
        assert deal.buyer_no_show is False
        ok, _msg = mark_done(deal, second_user)
        assert ok is True
        assert deal.status == 'awaiting_confirmation'

    def test_buyer_cannot_mark_deposit_done_route(
            self, app, client, sample_user, second_user, login_as):
        """M2: the buyer cannot mark a deposit done — engine or
        route. The 'provider only' rule used to live only in the
        detail template, so a direct POST slipped through and the
        sweep could then pay a provider who never showed."""
        deal = self._deposit_active(app, sample_user, second_user)
        ok, _msg = mark_done(deal, sample_user)
        assert ok is False
        assert deal.status == 'active'
        ok, _msg = mark_done(deal, sample_user, buyer_no_show=True)
        assert ok is False
        assert deal.status == 'active'
        login_as(client, 'testuser@example.com')
        resp = client.post(f'/deals/{deal.id}/mark-done', data={})
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        resp = client.post(f'/deals/{deal.id}/mark-done',
                           data={'buyer_no_show': '1'})
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert deal.buyer_no_show is False

    def test_dismissed_dispute_restores_original_deadline(
            self, app, sample_user, second_user, sample_admin):
        """S1: dismissing a dispute on a buyer-no-show deal
        restores the deadline that was running when the dispute
        was opened — not a fresh 48h. A second dispute +
        dismissal keeps the same original deadline: repeat
        disputes cannot stall the payout forever."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal = self._deposit_active(app, sample_user, second_user)
        ok, _msg = mark_done(deal, second_user, buyer_no_show=True)
        assert ok is True
        # 47 hours in: the buyer disputes with 1 hour left.
        deal.auto_release_at = utc_now() + timedelta(hours=1)
        db.session.commit()
        dispute, error = open_dispute(
            deal, sample_user,
            'I did show up — the provider is wrong about this.')
        assert error is None
        assert deal.status == 'disputed'
        ok, _msg = resolve_dispute(
            dispute, sample_admin, 'dismissed',
            'The thread shows the provider waited at the door.')
        assert ok is True
        assert deal.status == 'awaiting_confirmation'
        assert deal.buyer_no_show is True
        # Restored, not refreshed: about 1 hour left, not 48.
        assert deal.auto_release_at <= utc_now() + timedelta(hours=2)
        assert deal.auto_release_at >= utc_now()
        # A second dispute + dismissal keeps the same deadline.
        dispute2, error2 = open_dispute(
            deal, sample_user,
            'Second dispute, same claim, still disputing it.')
        assert error2 is None
        ok, _msg = resolve_dispute(
            dispute2, sample_admin, 'dismissed', 'Still dismissed.')
        assert ok is True
        assert deal.status == 'awaiting_confirmation'
        assert deal.auto_release_at <= utc_now() + timedelta(hours=2)
        assert deal.auto_release_at >= utc_now()

    def test_dismissed_dispute_restores_expired_deadline_to_now(
            self, app, sample_user, second_user, sample_admin):
        """S1 (clamp): when the original deadline already passed
        while the dispute was open, dismissal restores it clamped
        to now — the sweep fires on its next run instead of
        waiting another 48h."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal = self._deposit_active(app, sample_user, second_user)
        ok, _msg = mark_done(deal, second_user, buyer_no_show=True)
        assert ok is True
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        dispute, error = open_dispute(
            deal, sample_user,
            'I did show up — the provider is wrong about this.')
        assert error is None
        ok, _msg = resolve_dispute(
            dispute, sample_admin, 'dismissed',
            'The thread shows the provider waited at the door.')
        assert ok is True
        assert deal.status == 'awaiting_confirmation'
        assert deal.auto_release_at <= utc_now() + timedelta(minutes=5)
        assert deal.auto_release_at >= utc_now() - timedelta(minutes=5)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_dep_clamp')):
            released = auto_release_sweep()
        assert deal.id in released

    def test_upheld_refund_clears_no_show_flag_and_banner(
            self, app, client, sample_user, second_user, sample_admin,
            login_as):
        """S2: an upheld refund clears the buyer-no-show flag, and
        the detail page no longer shows the no-show banner on the
        refunded deal."""
        _set_stripe_keys()
        deal = self._deposit_active(app, sample_user, second_user)
        ok, _msg = mark_done(deal, second_user, buyer_no_show=True)
        assert ok is True
        dispute, error = open_dispute(
            deal, sample_user,
            'I did show up — the provider is wrong about this.')
        assert error is None
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.Refund.create',
                   return_value=SimpleNamespace(id='re_x')), \
             _mock_transfer_list_empty():
            ok, _msg = resolve_dispute(
                dispute, sample_admin, 'upheld', 'Buyer was right.')
        assert ok is True
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'refunded'
        assert deal.buyer_no_show is False
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'provider says the buyer didn' not in resp.data

    def test_post_page_no_show_rules_only_for_deposit(
            self, app, client, sample_user, login_as):
        """S3: the no-show rules alert renders on the post page
        only when the deposit kind is selected — not on a plain
        GET, and not for gig/sale/referral. A deposit POST-back
        with a validation error keeps the rules visible; a gig
        POST-back does not show them."""
        login_as(client, 'testuser@example.com')
        resp = client.get('/deals/post')
        assert resp.status_code == 200
        assert b'no-show rules' not in resp.data
        for kind in ('gig', 'sale', 'referral'):
            resp = client.get(f'/deals/post?kind={kind}')
            assert resp.status_code == 200
            assert b'no-show rules' not in resp.data
        resp = client.get('/deals/post?kind=deposit')
        assert resp.status_code == 200
        assert b'no-show rules' in resp.data
        resp = self._post_deposit(client, price='19')
        assert resp.status_code == 200
        assert b'no-show rules' in resp.data
        resp = client.post('/deals/post', data={
            'kind': 'gig', 'category': 'cleaning',
            'title': 'Short',
            'description': 'A thorough deep clean of a two-bedroom apartment in Laval.',
            'price': '50', 'currency': 'CAD', 'location': 'Laval, QC',
            'attestation': 'y'})
        assert resp.status_code == 200
        assert b'no-show rules' not in resp.data

    def test_deposit_category_trades_posts(
            self, app, client, sample_user, login_as):
        """L1: 'trades' is a launch category for deposits — a
        deposit posted with category=trades goes through."""
        login_as(client, 'testuser@example.com')
        resp = self._post_deposit(client, category='trades')
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal is not None
        assert deal.kind == 'deposit'
        assert deal.category == 'trades'
        assert deal.category_label == 'Trades'


# ---------------------------------------------------------------------------
# Phase 3 re-audit follow-ups (pre-work for Phase 4)
# ---------------------------------------------------------------------------

class TestPhase3FollowUps:
    def test_montreal_tz_fallback_is_fixed_utc_minus_5(self, app):
        """SHOULD-1: with tzdata missing, MONTREAL_TZ falls back to
        a fixed UTC-5 offset — never to UTC, which would let the
        deposit booking gate pass ~4.5h early. Proved by forcing
        ZoneInfo to raise and reloading the module, then checking
        the gate itself: a booking yesterday passes, a booking in
        30 days does not, and the fallback offset is exactly -5h."""
        import importlib
        import sys
        import zoneinfo
        from datetime import timezone as _tz
        import utils.deals as deals_mod
        from utils.deals import _booking_datetime_passed

        def _raising(name):
            raise zoneinfo.ZoneInfoNotFoundError(
                f'No time zone found with key {name}')

        with patch.object(zoneinfo, 'ZoneInfo', _raising):
            reloaded = importlib.reload(deals_mod)
        try:
            assert reloaded.MONTREAL_TZ == _tz(timedelta(hours=-5))
            assert reloaded.MONTREAL_TZ.utcoffset(None) == timedelta(hours=-5)
            past = SimpleNamespace(
                event_date=datetime.now() - timedelta(days=1),
                event_time=time(14, 30))
            future = SimpleNamespace(
                event_date=datetime.now() + timedelta(days=30),
                event_time=time(14, 30))
            assert reloaded._booking_datetime_passed(past) is True
            assert reloaded._booking_datetime_passed(future) is False
        finally:
            importlib.reload(sys.modules['utils.deals'])

    def test_forms_montreal_tz_fallback_is_fixed_utc_minus_5(self, app):
        """SHOULD-1 (forms side): blueprints/deals/forms.py used to
        crash on import when tzdata was missing (a bare ZoneInfo
        call at module level). It now falls back to the same fixed
        UTC-5 offset, and montreal_today() returns the UTC-5 date."""
        import importlib
        import sys
        import zoneinfo
        from datetime import timezone as _tz
        import blueprints.deals.forms as forms_mod

        def _raising(name):
            raise zoneinfo.ZoneInfoNotFoundError(
                f'No time zone found with key {name}')

        with patch.object(zoneinfo, 'ZoneInfo', _raising):
            reloaded = importlib.reload(forms_mod)
        try:
            assert reloaded.MONTREAL_TZ == _tz(timedelta(hours=-5))
            from datetime import datetime as _dt
            assert reloaded.montreal_today() == _dt.now(
                _tz(timedelta(hours=-5))).date()
        finally:
            importlib.reload(sys.modules['blueprints.deals.forms'])

    def test_post_page_deposit_rules_js_toggle(
            self, app, client, sample_user, login_as):
        """SHOULD-2: the post page carries a JS toggle for the
        no-show rules alert (kind select drives it live, no
        round-trip) while the no-JS server render stays the
        fallback: a plain GET has no rules heading in its HTML and
        the alert is hidden by inline style; ?kind=deposit renders
        the rules visibly."""
        login_as(client, 'testuser@example.com')
        resp = client.get('/deals/post')
        assert resp.status_code == 200
        assert b'no-show rules' not in resp.data
        # The toggle script + the alert element are present.
        assert b'id="deal-kind"' in resp.data
        assert b'id="deposit-rules-alert"' in resp.data
        assert b"addEventListener('change', toggle)" in resp.data
        # Hidden by default (inline style beats the d-flex class).
        assert (b'id="deposit-rules-alert" class="alert alert-brand '
                b'd-flex gap-2 align-items-start mb-4" '
                b'style="display:none"') in resp.data
        # The translated rules text rides in data attributes so
        # the script can build the alert when the server did not.
        assert b'data-rules-body=' in resp.data
        resp = client.get('/deals/post?kind=deposit')
        assert resp.status_code == 200
        assert b'no-show rules' in resp.data
        assert (b'id="deposit-rules-alert" class="alert alert-info '
                b'd-flex gap-2 align-items-start mb-4" '
                b'style="display:none"') not in resp.data


# ---------------------------------------------------------------------------
# Phase 4 — Group buys
# ---------------------------------------------------------------------------

class TestPhase4GroupBuy:
    def _make_user(self, email, full_name):
        """A plain user (no profile needed to join a group buy)."""
        from werkzeug.security import generate_password_hash
        from models.user import User
        user = User(
            email=email, full_name=full_name,
            password_hash=generate_password_hash('Pass123!'),
            role='user', is_active=True, email_verified=True)
        db.session.add(user)
        db.session.commit()
        db.session.refresh(user)
        return user

    def _post_group_buy(self, client, price='50', max_participants='',
                        category='electronics', pickup='Laval, QC',
                        reward=''):
        data = {
            'kind': 'group_buy', 'category': category,
            'title': 'Bulk olive oil buy, 12 bottles',
            'description': 'Ordering 12 bottles of olive oil in bulk from the supplier.',
            'price': price, 'currency': 'CAD',
            'pickup_location': pickup, 'attestation': 'y',
        }
        if max_participants != '':
            data['max_participants'] = max_participants
        if reward:
            data['referral_reward'] = reward
        return client.post('/deals/post', data=data)

    def _group_buy_held(self, app, client, sample_user, login_as,
                        price='50', max_participants=''):
        """A posted group buy: held, unsecured, listed at once."""
        before = {d.id for d in Deal.query.all()}
        login_as(client, 'testuser@example.com')
        resp = self._post_group_buy(
            client, price=price, max_participants=max_participants)
        assert resp.status_code == 302, resp.data
        deal = next(
            d for d in Deal.query.all() if d.id not in before)
        assert deal.kind == 'group_buy'
        assert deal.status == 'held'
        assert deal.payment_status == 'unsecured'
        assert deal.payer_is_poster is False
        return deal

    def _deal_webhook(self, client, deal_id, pi='pi_gb_test',
                      contribution_id=None, buyer_id=None):
        """Deliver a checkout.session.completed event for a deal
        Checkout session, optionally for one group-buy share."""
        metadata = {'deal_id': deal_id}
        if contribution_id:
            metadata['contribution_id'] = contribution_id
        if buyer_id:
            metadata['buyer_id'] = buyer_id
        event = {
            'id': f'evt_{uuid.uuid4().hex[:8]}',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': f'cs_{uuid.uuid4().hex[:8]}',
                'payment_intent': pi,
                'metadata': metadata,
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            return client.post(
                '/bounties/stripe-webhook', data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'})

    def _join_and_fund(self, client, deal, email, login_as, pi):
        """One participant joins and funds their share through the
        routes with a mocked Checkout + webhook. Returns the held
        DealContribution. Asserts the Checkout total is share + 3%
        ($50 -> $51.50) and the metadata names the contribution."""
        login_as(client, email)
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302, resp.data
        assert '/contributions/' in resp.location
        contribution_id = resp.location.rsplit(
            '/contributions/', 1)[1].rsplit('/fund', 1)[0]
        contribution = db.session.get(
            DealContribution, contribution_id)
        assert contribution is not None
        assert contribution.status == 'pending'
        assert contribution.amount == Decimal('50')
        session = SimpleNamespace(url='https://checkout.stripe.test/gb')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = client.get(
                f'/deals/contributions/{contribution.id}/fund')
        assert resp.status_code == 302
        assert resp.location == 'https://checkout.stripe.test/gb'
        kwargs = create.call_args.kwargs
        assert kwargs['payment_intent_data'] == {'capture_method': 'manual'}
        # $50 share + 3% fee = $51.50 charged at Checkout.
        assert kwargs['line_items'][0]['price_data']['unit_amount'] == 5150
        assert kwargs['metadata']['deal_id'] == deal.id
        assert kwargs['metadata']['contribution_id'] == contribution.id
        assert contribution.id in kwargs['idempotency_key']
        assert contribution.transaction_fee == Decimal('1.50')
        # The webhook lands: the share is held.
        resp = self._deal_webhook(
            client, deal.id, pi=pi, contribution_id=contribution.id,
            buyer_id=contribution.contributor_id)
        assert resp.status_code == 200
        contribution = db.session.get(DealContribution, contribution.id)
        assert contribution.status == 'held'
        assert contribution.stripe_payment_intent == pi
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert deal.payment_status == 'secured'
        return contribution

    def _three_paid(self, app, client, sample_user, second_user,
                    third_user, login_as):
        """A group buy with three paid-in participants. Returns
        (deal, [contribution x3])."""
        _set_stripe_keys()
        _connect_account(sample_user)  # the organizer is the payee
        deal = self._group_buy_held(app, client, sample_user, login_as)
        fourth = self._make_user('fourth@example.com', 'Fourth User')
        contributions = [
            self._join_and_fund(
                client, deal, 'second@example.com', login_as, 'pi_gb_1'),
            self._join_and_fund(
                client, deal, 'third@example.com', login_as, 'pi_gb_2'),
            self._join_and_fund(
                client, deal, 'fourth@example.com', login_as, 'pi_gb_3'),
        ]
        return deal, contributions

    def _deliver(self, client, deal):
        """The organizer marks the buy delivered via the route."""
        resp = client.post(f'/deals/{deal.id}/mark-delivered')
        assert resp.status_code == 302, resp.data
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'awaiting_confirmation'
        assert deal.auto_release_at is not None
        return deal

    def _sweep_release(self, transfer_ids):
        """Run the auto-release sweep with the deadline already
        past, capturing the mocked transfers in order."""
        deal = None
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers(*transfer_ids):
            released = auto_release_sweep()
        return released

    # -- floor + posting ------------------------------------------------

    def test_group_buy_floor_model(self, app, sample_user):
        """$5 is the group-buy floor — $4.99/$4 raise, $5 passes,
        $0 and None raise (a $0 share is meaningless), and the
        kwarg-order bypass is closed (price before kind)."""
        from models.deal import MIN_GROUP_BUY_PRICE_CAD
        assert MIN_GROUP_BUY_PRICE_CAD == 5
        with pytest.raises(ValueError):
            Deal(kind='group_buy', poster_id=sample_user.id, price=4,
                 title='Cheap group buy', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='group_buy', poster_id=sample_user.id,
                 price=Decimal('4.99'),
                 title='Cheap group buy', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='group_buy', poster_id=sample_user.id, price=0,
                 title='Free group buy here', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='group_buy', poster_id=sample_user.id, price=None,
                 title='Priceless group buy', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(price=4, kind='group_buy', poster_id=sample_user.id,
                 title='Cheap group buy', description='y' * 30)
        ok = Deal(kind='group_buy', poster_id=sample_user.id, price=5,
                  title='Five dollar buy', description='y' * 30)
        db.session.add(ok)
        db.session.commit()

    def test_group_buy_floor_at_form(
            self, app, client, sample_user, login_as):
        """The form rejects a $4 share, a $0 share and a missing
        price; $5 posts."""
        login_as(client, 'testuser@example.com')
        for price in ('4', '0', ''):
            resp = self._post_group_buy(client, price=price)
            assert resp.status_code == 200
            assert Deal.query.count() == 0
            assert b'at least $5' in resp.data
        resp = self._post_group_buy(client, price='5')
        assert resp.status_code == 302
        assert Deal.query.count() == 1

    def test_group_buy_post_stores_fields_board_and_detail(
            self, app, client, sample_user, second_user, login_as):
        """Posting stores the per-person price, the cap and the
        pickup place; the buy lists at once on the board (kind
        filter finds it) and the detail shows the participants
        block, the per-person price, the pickup place and a Join
        button for a non-organizer — but no Mark delivered button
        with nobody paid in yet."""
        deal = self._group_buy_held(
            app, client, sample_user, login_as, max_participants='3')
        assert deal.price == Decimal('50')
        assert deal.max_participants == 3
        assert deal.pickup_location == 'Laval, QC'
        assert deal.category == 'electronics'
        resp = client.get('/deals/?kind=group_buy')
        assert resp.status_code == 200
        assert b'Bulk olive oil buy' in resp.data
        assert b'Participants' in resp.data
        resp = client.get('/deals/?kind=sale')
        assert b'Bulk olive oil buy' not in resp.data
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'per person' in resp.data
        assert b'Laval, QC' in resp.data
        assert b'Participants' in resp.data
        assert b'No participants yet' in resp.data
        assert b'Join this group buy' in resp.data
        assert b'Mark delivered' not in resp.data
        assert b'Total collected' in resp.data
        assert b'Each participant authorizes their share' in resp.data

    def test_group_buy_with_reward_rejected(
            self, app, client, sample_user, login_as):
        """No referral reward on group buys — the form rejects it,
        and the fund backstop refuses a group buy outright (the
        organizer never funds it)."""
        login_as(client, 'testuser@example.com')
        resp = self._post_group_buy(client, reward='50')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'referral or gig deal' in resp.data
        deal = self._group_buy_held(app, client, sample_user, login_as)
        with pytest.raises(ValueError):
            fund_deal(deal, 'https://example.test/success',
                      'https://example.test/cancel')
        # The fund route refuses a group buy too (organizer funds
        # nothing — participants fund their shares).
        resp = client.get(f'/deals/{deal.id}/fund')
        assert resp.status_code == 302
        assert resp.location.endswith(f'/deals/{deal.url_slug}')

    def test_group_buy_checkout_total_math(self, app):
        """$50 share -> $51.50 Checkout total, $1.50 fee."""
        total, fee = contribution_checkout_total(50)
        assert total == Decimal('51.50')
        assert fee == Decimal('1.50')
        total, fee = contribution_checkout_total(5)
        assert total == Decimal('5.15')
        assert fee == Decimal('0.15')

    # -- join rules ------------------------------------------------------

    def test_join_rules(self, app, client, sample_user, second_user,
                        third_user, login_as):
        """The organizer cannot join; the same user cannot join
        twice; joining at the cap is refused; a deactivated user
        is refused; take/mark-done/confirm refuse group buys."""
        _set_stripe_keys()
        deal = self._group_buy_held(
            app, client, sample_user, login_as, max_participants='2')
        # The organizer cannot join their own buy.
        login_as(client, 'testuser@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.count() == 0
        # First participant joins (pending, unfunded).
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.count() == 1
        # The same user cannot join twice.
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.count() == 1
        # Second participant fills the cap of 2.
        login_as(client, 'third@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.count() == 2
        # A third user is refused at the cap.
        fourth = self._make_user('fourth@example.com', 'Fourth User')
        login_as(client, 'fourth@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.count() == 2
        # A deactivated user is refused (on an uncapped buy).
        deal2 = self._group_buy_held(
            app, client, sample_user, login_as)
        fifth = self._make_user('fifth@example.com', 'Fifth User')
        fifth.is_active = False
        db.session.commit()
        login_as(client, 'fifth@example.com')
        resp = client.post(f'/deals/{deal2.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal2.id).count() == 0
        # take / mark-done / confirm refuse group buys outright.
        ok, _msg = take_deal(deal, second_user)
        assert ok is False
        ok, _msg = mark_done(deal, sample_user)
        assert ok is False
        ok, _msg = confirm_deal(deal, second_user)
        assert ok is False

    def test_unlimited_when_blank(self, app, client, sample_user,
                                  second_user, third_user, login_as):
        """Blank max_participants means unlimited: four people can
        join the same buy."""
        _set_stripe_keys()
        deal = self._group_buy_held(app, client, sample_user, login_as)
        assert deal.max_participants is None
        fourth = self._make_user('fourth@example.com', 'Fourth User')
        fifth = self._make_user('fifth@example.com', 'Fifth User')
        for email in ('second@example.com', 'third@example.com',
                      'fourth@example.com', 'fifth@example.com'):
            login_as(client, email)
            resp = client.post(f'/deals/{deal.id}/join')
            assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 4

    # -- full lifecycle ---------------------------------------------------

    def test_group_buy_lifecycle_end_to_end(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """Organizer posts -> 3 participants join + fund (each
        share its own hold, $51.50 Checkout) -> organizer marks
        delivered -> 48h sweep releases all three -> organizer
        gets 3 x $45.84, platform 3 x $2.41, deal completed. The
        per-contribution numbers are exact to the cent: $50 share,
        Stripe fee $1.75 on the $50 base, base $48.25."""
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        assert deal.status == 'active'
        assert len(contributions) == 3
        assert all(c.status == 'held' for c in contributions)
        assert all(c.stripe_payment_intent is not None
                   for c in contributions)
        assert len({c.stripe_payment_intent
                    for c in contributions}) == 3
        # The organizer cannot mark delivered before anyone pays
        # — covered by the held check — and a participant cannot.
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/mark-delivered')
        assert resp.status_code == 302
        assert db.session.get(Deal, deal.id).status == 'active'
        # The detail shows the participants (first names only) and
        # the Mark delivered button for the organizer.
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'Mark delivered' in resp.data
        assert b'Second' in resp.data
        assert b'Third' in resp.data
        assert b'Fourth' in resp.data
        assert b'second@example.com' not in resp.data
        deal = self._deliver(client, deal)
        assert deal.seller_confirmed is True
        # The sweep does nothing before the deadline.
        assert auto_release_sweep() == []
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_gb_1', 'tr_gb_2', 'tr_gb_3'])
        assert deal.id in released
        payouts = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').order_by(
            DealPayout.created_at).all()
        assert len(payouts) == 3
        assert sum(p.amount for p in payouts) == Decimal('137.52')
        assert sum(p.platform_fee for p in payouts) == Decimal('7.23')
        for payout, contribution in zip(payouts, contributions):
            assert payout.recipient_id == sample_user.id
            assert payout.amount == Decimal('45.84')
            assert payout.platform_fee == Decimal('2.41')
            assert payout.gross_amount == Decimal('50')
            assert payout.contribution_id == contribution.id
            assert payout.status == 'processing'
        # Each transfer landing completes its payout; the deal
        # completes only once the last one lands.
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_gb_1'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_gb_2'))
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_gb_3'))
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'
        assert all(c.status == 'released' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())

    def test_pending_join_cancelled_on_delivery_and_late_checkout_bounced(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """A participant who joined but never paid has their share
        cancelled when the organizer marks delivered — and a late
        checkout for that share has its authorization cancelled
        instead of securing anything."""
        _set_stripe_keys()
        _connect_account(sample_user)
        deal = self._group_buy_held(app, client, sample_user, login_as)
        self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_gb_1')
        # Third joins but never funds.
        login_as(client, 'third@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        pending = DealContribution.query.filter_by(
            deal_id=deal.id, contributor_id=third_user.id).first()
        assert pending.status == 'pending'
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        assert db.session.get(
            DealContribution, pending.id).status == 'cancelled'
        # The late checkout for the cancelled share is bounced.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            resp = self._deal_webhook(
                client, deal.id, pi='pi_gb_late',
                contribution_id=pending.id,
                buyer_id=third_user.id)
        assert resp.status_code == 200
        assert cancel.called
        assert db.session.get(
            DealContribution, pending.id).status == 'cancelled'

    # -- disputes ----------------------------------------------------------

    def test_dispute_upheld_refunds_only_raiser(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """One participant disputes in the window: their share is
        frozen while the others still release after 48h. Upheld
        refunds exactly their share + fee ($51.50) and nobody
        else's."""
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        # Second disputes their own share.
        dispute, error = open_dispute(
            deal, second_user,
            'My bottles never arrived, the box was empty when I opened it.')
        assert error is None
        assert dispute is not None
        assert dispute.contribution_id == contributions[0].id
        # The deal itself does NOT go disputed — the others keep
        # their clock.
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        # A second dispute on the same share is refused; another
        # participant can still dispute their own share.
        dispute2, error2 = open_dispute(
            deal, second_user, 'Still nothing arrived here either.')
        assert dispute2 is None
        assert error2 is not None
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_gb_2', 'tr_gb_3'])
        assert deal.id in released
        payouts = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').all()
        assert len(payouts) == 2
        assert {p.contribution_id for p in payouts} == {
            contributions[1].id, contributions[2].id}
        assert db.session.get(
            DealContribution, contributions[0].id).status == 'held'
        # Upheld: the raiser gets exactly $51.50 back.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.Refund.create',
                   return_value=SimpleNamespace(id='re_gb_1')) as refund, \
             _mock_transfer_list_empty():
            ok, _msg = resolve_dispute(
                dispute, sample_admin, 'upheld', 'No delivery proof.')
        assert ok is True
        assert refund.called
        assert refund.call_args.kwargs['amount'] == 5150
        assert db.session.get(
            DealContribution, contributions[0].id).status == 'refunded'
        # The other two still complete once their transfers land.
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_gb_2'))
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_gb_3'))
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'

    def test_dispute_dismissed_releases_with_rest(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """A dismissed dispute restores the share to the release
        path: it releases with the rest at the deadline."""
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        dispute, error = open_dispute(
            deal, second_user,
            'My bottles never arrived, the box was empty when I opened it.')
        assert error is None
        ok, _msg = resolve_dispute(dispute, sample_admin, 'dismissed')
        assert ok is True
        assert db.session.get(
            DealContribution, contributions[0].id).status == 'held'
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_gb_1', 'tr_gb_2', 'tr_gb_3'])
        assert deal.id in released
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 3
        for tid in ('tr_gb_1', 'tr_gb_2', 'tr_gb_3'):
            handle_transfer_event(
                'transfer.paid', SimpleNamespace(id=tid))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    def test_dispute_from_active_then_dismissed(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """A participant whose money is held can dispute from
        'active', before delivery: the deal stays active, the
        share stays frozen through delivery, and a dismissal puts
        it back on the release path."""
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        assert deal.status == 'active'
        dispute, error = open_dispute(
            deal, second_user,
            'The organizer stopped answering my messages entirely.')
        assert error is None
        assert db.session.get(Deal, deal.id).status == 'active'
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        # The sweep releases the other two; the disputed share
        # stays held.
        released = self._sweep_release(['tr_gb_2', 'tr_gb_3'])
        assert deal.id in released
        assert db.session.get(
            DealContribution, contributions[0].id).status == 'held'
        ok, _msg = resolve_dispute(dispute, sample_admin, 'dismissed')
        assert ok is True
        released = self._sweep_release(['tr_gb_1'])
        assert deal.id in released
        for tid in ('tr_gb_1', 'tr_gb_2', 'tr_gb_3'):
            handle_transfer_event(
                'transfer.paid', SimpleNamespace(id=tid))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    def test_all_dispute_upheld_refunds_all(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """The organizer never delivers and EVERY participant
        disputes: all upheld, every share refunded, the deal ends
        refunded."""
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        from models.user import User
        fourth = User.query.filter_by(email='fourth@example.com').first()
        users = (second_user, third_user, fourth)
        disputes = []
        for user, contribution in zip(users, contributions):
            dispute, error = open_dispute(
                deal, user,
                'The organizer never delivered anything at all here.')
            assert error is None, error
            disputes.append(dispute)
        assert db.session.get(Deal, deal.id).status == 'active'
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel'):
            for dispute in disputes:
                ok, _msg = resolve_dispute(
                    dispute, sample_admin, 'upheld')
                assert ok is True
        assert all(c.status == 'refunded' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'refunded'
        assert deal.payment_status == 'refunded'

    def test_participant_cannot_resolve_and_organizer_cannot_resolve(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """No party arbitrates their own buy: a fellow participant
        and the organizer are both refused; a platform admin can
        resolve."""
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        dispute, error = open_dispute(
            deal, second_user,
            'My bottles never arrived, the box was empty when I opened it.')
        assert error is None
        assert can_resolve_deal_dispute(deal, third_user) is False
        assert can_resolve_deal_dispute(deal, sample_user) is False
        assert can_resolve_deal_dispute(deal, sample_admin) is True
        ok, _msg = resolve_dispute(dispute, third_user, 'dismissed')
        assert ok is False
        ok, _msg = resolve_dispute(dispute, sample_user, 'dismissed')
        assert ok is False

    # -- cancel + capture failure ------------------------------------------

    def test_organizer_cancel_refunds_all(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """Organizer cancels with 2 held shares: both refunded in
        full, everyone notified, deal cancelled."""
        _set_stripe_keys()
        _connect_account(sample_user)
        deal = self._group_buy_held(app, client, sample_user, login_as)
        c1 = self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_gb_1')
        c2 = self._join_and_fund(
            client, deal, 'third@example.com', login_as, 'pi_gb_2')
        login_as(client, 'testuser@example.com')
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel'):
            resp = client.post(f'/deals/{deal.id}/cancel')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'cancelled'
        assert db.session.get(
            DealContribution, c1.id).status == 'refunded'
        assert db.session.get(
            DealContribution, c2.id).status == 'refunded'
        # Both participants were notified about the cancellation.
        for user in (second_user, third_user):
            assert Notification.query.filter_by(
                recipient_id=user.id, type='deal_cancelled').count() >= 1

    def test_capture_failure_on_one_share(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """One share's capture fails during release: that share
        stays held with a failed, retryable payout, the other two
        release, and the deal does NOT complete until the retry
        succeeds."""
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        # Capture fails for the second share only.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture', side_effect=[
                 None,
                 stripe.error.StripeError('card declined'),
                 None,
             ]), \
             _mock_transfers('tr_gb_1', 'tr_gb_3'):
            released = auto_release_sweep()
        assert deal.id in released
        payouts = {p.contribution_id: p for p in
                   DealPayout.query.filter_by(deal_id=deal.id).all()}
        assert len(payouts) == 3
        assert payouts[contributions[0].id].status == 'processing'
        assert payouts[contributions[2].id].status == 'processing'
        failed = payouts[contributions[1].id]
        assert failed.status == 'failed'
        assert 'capture failed' in (failed.failure_reason or '').lower()
        assert db.session.get(
            DealContribution, contributions[1].id).status == 'held'
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        # The two good transfers land — the deal still does not
        # complete with one share unpaid.
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_gb_1'))
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_gb_3'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        # Retry (the payouts-page path): the failed share releases.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_gb_2'):
            ok, _msg = release_deal_escrow(deal, require_both=False)
        assert ok is True
        assert db.session.get(
            DealContribution, contributions[1].id).status == 'released'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_gb_2'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    def test_failed_transfer_returns_share_to_held(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """A transfer Stripe later reports failed returns its share
        to held, so the retry path can pay it out again."""
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_gb_1', 'tr_gb_2', 'tr_gb_3'])
        assert deal.id in released
        handle_transfer_event(
            'transfer.failed', SimpleNamespace(id='tr_gb_2'))
        db.session.commit()
        payout = DealPayout.query.filter_by(
            deal_id=deal.id,
            contribution_id=contributions[1].id).first()
        assert payout.status == 'failed'
        assert db.session.get(
            DealContribution, contributions[1].id).status == 'held'
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'

    def test_release_refused_before_delivery(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """A manual release on an active buy (before the organizer
        marks delivered) is refused — shares release only after
        delivery, via the sweep."""
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        assert deal.status == 'active'
        ok, msg = release_deal_escrow(deal, require_both=False)
        assert ok is False
        assert 'delivered' in msg.lower()
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 0
        assert all(c.status == 'held' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())

    def test_secure_backfills_transaction_fee(
            self, app, sample_user, second_user):
        """If the webhook lands before the fund commit persisted
        the 3% fee, securing derives it from the share — the
        refund math still returns exactly share + fee."""
        _set_stripe_keys()
        deal = _make_deal(
            sample_user, kind='group_buy', price=50, status='held',
            payment_status='unsecured', category='electronics',
            title='Bulk olive oil buy, 12 bottles',
            pickup_location='Laval, QC')
        contribution = DealContribution(
            deal_id=deal.id, contributor_id=second_user.id,
            amount=Decimal('50'), status='pending')
        db.session.add(contribution)
        db.session.commit()
        assert contribution.transaction_fee is None
        assert mark_contribution_secured(
            deal, contribution, 'pi_gb_fee') is True
        assert contribution.transaction_fee == Decimal('1.50')
        assert contribution.status == 'held'

    # -- Phase 4 fix round (M1-M4, S1-S7, L1) ----------------------

    def test_join_cap_race_threaded(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """MUST-FIX M1: two concurrent joins at max_participants=1
        — only one wins; the other is refused 'full', even though
        both read the count before either commits."""
        _set_stripe_keys()
        deal = self._group_buy_held(
            app, client, sample_user, login_as, max_participants='1')
        deal_id = deal.id
        loaded = threading.Barrier(2)
        results = {}

        def racer(user_id, key):
            from models.user import User
            with app.app_context():
                user = db.session.get(User, user_id)
                d = db.session.get(Deal, deal_id)
                # Detach the stale object and drop this thread's
                # session (releasing its SQLite read lock) so the
                # other thread's commit is never blocked behind it;
                # the object is re-attached below, still stale.
                db.session.expunge(d)
                db.session.remove()
                loaded.wait(timeout=10)
                db.session.add(d)
                contrib, err = join_group_buy(d, user)
                if contrib is not None:
                    db.session.commit()
                    results[key] = ('joined', contrib.id)
                else:
                    db.session.rollback()
                    results[key] = ('refused', err)

        t1 = threading.Thread(
            target=racer, args=(second_user.id, 'A'))
        t2 = threading.Thread(
            target=racer, args=(third_user.id, 'B'))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        assert not t1.is_alive() and not t2.is_alive()
        assert sorted(v[0] for v in results.values()) == [
            'joined', 'refused']
        assert 'full' in next(
            v[1] for v in results.values() if v[0] == 'refused').lower()
        db.session.expire_all()
        assert DealContribution.query.filter_by(
            deal_id=deal_id).count() == 1

    def test_uncapturable_capture_completes_deal(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """MUST-FIX M2: 2 shares, share 2's hold is canceled before
        release — the dead share drops out (its payout row goes
        with it), share 1 releases, and once its transfer lands
        the deal COMPLETES instead of sitting in
        awaiting_confirmation forever with the sweep re-listing it
        hourly. retry_deal_payouts reports nothing left to do."""
        _set_stripe_keys()
        _connect_account(sample_user)
        deal = self._group_buy_held(app, client, sample_user, login_as)
        c1 = self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_b_1')
        c2 = self._join_and_fund(
            client, deal, 'third@example.com', login_as, 'pi_b_2')
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()

        def retrieve_side_effect(pi_id, **kw):
            if pi_id == 'pi_b_2':
                return SimpleNamespace(id=pi_id, status='canceled')
            return SimpleNamespace(id=pi_id, status='requires_capture')

        with patch('stripe.PaymentIntent.retrieve',
                   side_effect=retrieve_side_effect), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_b_1'):
            released = auto_release_sweep()
        assert deal.id in released
        assert db.session.get(
            DealContribution, c1.id).status == 'released'
        assert db.session.get(
            DealContribution, c2.id).status == 'cancelled'
        # The dead share's payout row is gone — nothing failed is
        # left behind to block completion.
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 1
        assert DealPayout.query.filter_by(
            deal_id=deal.id).first().status == 'processing'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_b_1'))
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'
        assert retry_deal_payouts(sample_user.id) == []
        assert auto_release_sweep() == []

    def test_orphan_transfer_reconciles_group_buy_share(
            self, app, client, sample_user, second_user, login_as):
        """S2 (pooled): the release crashes AFTER Transfer.create
        but BEFORE the commit — the organizer's transfer exists at
        Stripe, the payout row rolled back. The transfer.paid
        webhook reconciles the orphan from the transfer's
        metadata (deal_id + contribution_id): the payout is
        recreated and marked paid, the share releases, the deal
        completes — with exactly one transfer, never two."""
        _set_stripe_keys()
        _connect_account(sample_user)  # the organizer is the payee
        deal = self._group_buy_held(app, client, sample_user, login_as)
        contribution = self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_po_1')
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        rs = _RealisticStripe()
        rs.add_pi('pi_po_1', 5150)
        with rs:
            # THE CRASH, replayed exactly: capture + transfer land
            # at Stripe, the DB commit never happens — no payout
            # row exists for the share.
            stripe.PaymentIntent.capture(
                'pi_po_1', amount_to_capture=5000)
            tr = stripe.Transfer.create(
                amount=4584, currency='CAD',
                destination='acct_deal_test',
                source_transaction='pi_po_1',
                metadata={'deal_id': deal.id,
                          'payout_id': 'rolled-back-row-id',
                          'contribution_id': contribution.id},
                idempotency_key='deal-payout-rolled-back-row-id')
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 0
        with rs:
            reconciled = handle_transfer_event(
                'transfer.paid',
                SimpleNamespace(
                    id=tr.id, amount=4584,
                    metadata={'deal_id': deal.id,
                              'payout_id': 'rolled-back-row-id',
                              'contribution_id': contribution.id}))
        db.session.commit()
        assert reconciled is not None
        payout = DealPayout.query.filter_by(deal_id=deal.id).first()
        assert payout is not None
        assert payout.status == 'completed'
        assert payout.stripe_transfer_id == tr.id
        assert payout.captured_at is not None
        assert payout.amount == Decimal('45.84')
        assert db.session.get(
            DealContribution, contribution.id).status == 'released'
        assert db.session.get(Deal, deal.id).status == 'completed'
        assert len(rs.transfers) == 1

    def test_cancel_refused_when_transfer_drew_on_share_hold(
            self, app, client, sample_user, second_user, login_as):
        """MUST (fix round 2, pooled): the release crashes AFTER
        Transfer.create but BEFORE the commit, and the organizer
        cancels BEFORE transfer.paid arrives. The cancel must be
        REFUSED — the $50 share capture already paid the
        organizer $45.84 at Stripe, so refunding the share would
        double-pay. The share stays held, no refund is issued,
        and the late webhook then reconciles it: the share
        releases, the deal completes, exactly one transfer."""
        _set_stripe_keys()
        _connect_account(sample_user)  # the organizer is the payee
        deal = self._group_buy_held(app, client, sample_user, login_as)
        contribution = self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_pc_1')
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        rs = _RealisticStripe()
        rs.add_pi('pi_pc_1', 5150)
        with rs:
            # THE CRASH, replayed exactly: capture + transfer land
            # at Stripe, the DB commit never happens — no payout
            # row exists for the share.
            stripe.PaymentIntent.capture(
                'pi_pc_1', amount_to_capture=5000)
            tr = stripe.Transfer.create(
                amount=4584, currency='CAD',
                destination='acct_deal_test',
                source_transaction='pi_pc_1',
                metadata={'deal_id': deal.id,
                          'payout_id': 'rolled-back-row-id',
                          'contribution_id': contribution.id},
                idempotency_key='deal-payout-rolled-back-row-id')
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 0
        # The organizer cancels BEFORE the webhook arrives.
        with rs:
            ok, msg = cancel_deal(deal, sample_user)
        db.session.commit()
        assert ok is False, msg
        assert 'already in progress' in msg
        assert rs.refunds == []
        assert db.session.get(
            Deal, deal.id).status == 'awaiting_confirmation'
        assert db.session.get(
            DealContribution, contribution.id).status == 'held'
        # The late webhook arrives and reconciles the orphan.
        with rs:
            reconciled = handle_transfer_event(
                'transfer.paid',
                SimpleNamespace(
                    id=tr.id, amount=4584,
                    metadata={'deal_id': deal.id,
                              'payout_id': 'rolled-back-row-id',
                              'contribution_id': contribution.id}))
        db.session.commit()
        assert reconciled is not None
        payout = DealPayout.query.filter_by(deal_id=deal.id).first()
        assert payout.status == 'completed'
        assert payout.stripe_transfer_id == tr.id
        assert payout.amount == Decimal('45.84')
        assert db.session.get(
            DealContribution, contribution.id).status == 'released'
        assert db.session.get(Deal, deal.id).status == 'completed'
        assert len(rs.transfers) == 1
        assert rs.refunds == []

    def test_share_refund_proceeds_when_no_transfer_drew(
            self, app, client, sample_user, second_user, login_as):
        """Negative (pooled): a succeeded share PI with NO
        transfer drawn on it still refunds in full — the guard
        must not block legitimate share refunds. (The capture
        landed, the transfer never did.)"""
        _set_stripe_keys()
        _connect_account(sample_user)
        deal = self._group_buy_held(app, client, sample_user, login_as)
        contribution = self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_pn_1')
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        rs = _RealisticStripe()
        rs.add_pi('pi_pn_1', 5150)
        # The capture landed at Stripe; no transfer was ever
        # created for this charge.
        rs.set_pi_status('pi_pn_1', 'succeeded', captured_cents=5000)
        with rs:
            ok, msg = cancel_deal(deal, sample_user)
        db.session.commit()
        assert ok is True, msg
        assert len(rs.refunds) == 1
        assert rs.refunds[0]['payment_intent'] == 'pi_pn_1'
        assert rs.refunds[0]['amount'] == 5150
        assert db.session.get(Deal, deal.id).status == 'cancelled'
        assert db.session.get(
            DealContribution, contribution.id).status == 'refunded'

    def test_all_shares_uncapturable_ends_refunded_not_paid_out(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """SHOULD-1 (Phase 4 re-audit): 2 shares, BOTH holds die
        before release — the buy ends REFUNDED, not "paid out"
        for $0: no 'Group buy paid out' notification, no
        auto-released notification, and the sweep never lists it
        again (a second sweep returns [])."""
        _set_stripe_keys()
        _connect_account(sample_user)
        deal = self._group_buy_held(app, client, sample_user, login_as)
        c1 = self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_all_1')
        c2 = self._join_and_fund(
            client, deal, 'third@example.com', login_as, 'pi_all_2')
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()

        # Both holds are dead (expired / canceled) when the sweep
        # runs: each share drops out, no payout row survives.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=SimpleNamespace(
                       id='pi_dead', status='canceled')), \
             patch('stripe.PaymentIntent.capture'):
            first = auto_release_sweep()
        assert db.session.get(
            DealContribution, c1.id).status == 'cancelled'
        assert db.session.get(
            DealContribution, c2.id).status == 'cancelled'
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 0
        # The next sweep settles the buy as refunded — not
        # completed, and with no paid-out notice.
        second = auto_release_sweep()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'refunded'
        assert deal.payment_status == 'refunded'
        assert Notification.query.filter_by(
            type='deal_paid').count() == 0
        assert Notification.query.filter_by(
            type='deal_auto_released').count() == 0
        # And it is never listed again.
        assert auto_release_sweep() == []

    def test_transfer_failed_after_paid_reopens_group_buy(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """MUST-FIX M3 (group buy): transfer.failed AFTER
        transfer.paid — the webhook 200s (no ValueError from the
        completed -> failed transition), the payout goes failed,
        the share returns to held, the deal REOPENS to
        awaiting_confirmation, and the retry re-releases it to
        completed."""
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_c1', 'tr_c2', 'tr_c3'])
        assert deal.id in released
        for tid in ('tr_c1', 'tr_c2', 'tr_c3'):
            handle_transfer_event(
                'transfer.paid', SimpleNamespace(id=tid))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'
        # The reversal: must not raise (the old code 500d here).
        handle_transfer_event(
            'transfer.failed', SimpleNamespace(id='tr_c2'))
        db.session.commit()
        payout = DealPayout.query.filter_by(
            deal_id=deal.id,
            contribution_id=contributions[1].id).first()
        assert payout.status == 'failed'
        assert db.session.get(
            DealContribution, contributions[1].id).status == 'held'
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'awaiting_confirmation'
        assert deal.payment_status == 'secured'
        # The retry path can actually re-release the share now.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_c2_retry'):
            ok, _msg = release_deal_escrow(deal, require_both=False)
        assert ok is True
        assert db.session.get(
            DealContribution, contributions[1].id).status == 'released'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_c2_retry'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    def test_transfer_failed_after_paid_reopens_gig(
            self, app, sample_user, second_user):
        """MUST-FIX M3 (gig — the shared code path): a reversed
        transfer on a completed gig reopens the deal and the payout
        is retryable to completed, not stranded."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal = _make_deal(sample_user, price=100)
        take_deal(deal, second_user)
        mark_done(deal, second_user)
        confirm_deal(deal, sample_user)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_deal_1')):
            ok, _msg = confirm_deal(deal, second_user)
        assert ok is True
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_deal_1'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'
        handle_transfer_event(
            'transfer.failed', SimpleNamespace(id='tr_deal_1'))
        db.session.commit()
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first()
        assert payout.status == 'failed'
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'awaiting_confirmation'
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             patch('stripe.Transfer.create',
                   return_value=SimpleNamespace(id='tr_deal_2')):
            ok, _msg = release_deal_escrow(deal, require_both=False)
        assert ok is True
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_deal_2'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'
        assert DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').first().status == 'completed'

    def test_cancel_refused_after_partial_release(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """MUST-FIX M4: the organizer cannot cancel after one share
        already released and paid — the cancel is refused, the deal
        stays awaiting_confirmation, and the released share and its
        completed payout are untouched."""
        _set_stripe_keys()
        _connect_account(sample_user)
        deal = self._group_buy_held(app, client, sample_user, login_as)
        c1 = self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_f_1')
        c2 = self._join_and_fund(
            client, deal, 'third@example.com', login_as, 'pi_f_2')
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture', side_effect=[
                 None,
                 stripe.error.StripeError('card declined'),
             ]), \
             _mock_transfers('tr_f_1'):
            released = auto_release_sweep()
        assert deal.id in released
        assert db.session.get(
            DealContribution, c1.id).status == 'released'
        assert db.session.get(
            DealContribution, c2.id).status == 'held'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_f_1'))
        db.session.commit()
        ok, msg = cancel_deal(db.session.get(Deal, deal.id), sample_user)
        assert ok is False
        assert 'paid out' in msg
        assert db.session.get(Deal, deal.id).status == \
            'awaiting_confirmation'
        assert db.session.get(
            DealContribution, c1.id).status == 'released'
        assert DealPayout.query.filter_by(
            deal_id=deal.id,
            contribution_id=c1.id).first().status == 'completed'
        # The route refuses it too.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.cancel'):
            resp = client.post(f'/deals/{deal.id}/cancel')
        assert resp.status_code == 302
        assert db.session.get(Deal, deal.id).status == \
            'awaiting_confirmation'

    def test_pending_joiner_can_leave_and_slot_frees(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """SHOULD-FIX S1 + LOW L1: a pending (unpaid) joiner leaves
        through the route — the slot frees and another user can
        join. A non-joiner cannot leave someone else's join, and a
        paid (held) share cannot be left. The detail headline
        counts paid-in participants only; pending joins show
        separately."""
        _set_stripe_keys()
        deal = self._group_buy_held(
            app, client, sample_user, login_as, max_participants='1')
        # Second joins (pending, unfunded) and fills the cap.
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        pending = DealContribution.query.filter_by(
            deal_id=deal.id, contributor_id=second_user.id).first()
        assert pending.status == 'pending'
        # L1: the detail headline is held-only (0 paid in) with
        # the pending join shown separately; same on the board.
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'Participants (0' in resp.data
        assert 'Joined — payment pending'.encode() in resp.data
        assert b'Leave this group buy' in resp.data
        resp = client.get('/deals/?kind=group_buy')
        assert b'Participants: 0' in resp.data
        # Third is refused at the cap while the pending join sits.
        login_as(client, 'third@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 1
        # Second leaves: the slot frees, third can join.
        login_as(client, 'second@example.com')
        resp = client.post(
            f'/deals/contributions/{pending.id}/leave')
        assert resp.status_code == 302
        assert db.session.get(
            DealContribution, pending.id).status == 'cancelled'
        login_as(client, 'third@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        third_pending = DealContribution.query.filter_by(
            deal_id=deal.id, contributor_id=third_user.id).first()
        assert third_pending is not None
        assert third_pending.status == 'pending'
        # A non-joiner cannot leave someone else's join.
        login_as(client, 'second@example.com')
        ok, msg = leave_group_buy(
            db.session.get(Deal, deal.id), third_pending, second_user)
        assert ok is False
        assert 'your own' in msg
        assert db.session.get(
            DealContribution, third_pending.id).status == 'pending'
        # A paid (held) share cannot be left — fund it first.
        login_as(client, 'third@example.com')
        session = SimpleNamespace(url='https://checkout.stripe.test/gb')
        with patch('stripe.checkout.Session.create',
                   return_value=session):
            resp = client.get(
                f'/deals/contributions/{third_pending.id}/fund')
        assert resp.status_code == 302
        resp = self._deal_webhook(
            client, deal.id, pi='pi_leave_1',
            contribution_id=third_pending.id,
            buyer_id=third_user.id)
        assert resp.status_code == 200
        assert db.session.get(
            DealContribution, third_pending.id).status == 'held'
        ok, msg = leave_group_buy(
            db.session.get(Deal, deal.id),
            db.session.get(DealContribution, third_pending.id),
            third_user)
        assert ok is False
        assert 'dispute' in msg.lower()
        assert db.session.get(
            DealContribution, third_pending.id).status == 'held'

    def test_cancel_closes_open_dispute(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """SHOULD-FIX S2: a dispute open when the organizer cancels
        is closed as upheld (the share was refunded, so the raiser
        was made whole) — resolving it afterwards no longer fails
        with 'This share is not held.'"""
        _set_stripe_keys()
        _connect_account(sample_user)
        deal = self._group_buy_held(app, client, sample_user, login_as)
        c1 = self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_g_1')
        dispute, error = open_dispute(
            deal, second_user, 'My bottles never arrived at all here.')
        assert error is None
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel'):
            ok, _msg = cancel_deal(
                db.session.get(Deal, deal.id), sample_user)
        assert ok is True
        assert db.session.get(Deal, deal.id).status == 'cancelled'
        assert db.session.get(
            DealContribution, c1.id).status == 'refunded'
        dispute = db.session.get(DealDispute, dispute.id)
        assert dispute.status == 'resolved'
        assert dispute.outcome == 'upheld'
        ok, msg = resolve_dispute(dispute, sample_admin, 'upheld')
        assert ok is False
        assert 'already resolved' in msg

    def test_partial_release_notifies_released_participant(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """SHOULD-FIX S3: on a partial release (one share frozen by
        a dispute) the participants whose shares just released get
        a notification — the frozen participant hears nothing."""
        from models.user import User
        deal, contributions = self._three_paid(
            app, client, sample_user, second_user, third_user, login_as)
        fourth = User.query.filter_by(
            email='fourth@example.com').first()
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        dispute, error = open_dispute(
            deal, second_user,
            'My bottles never arrived, the box was empty when I opened it.')
        assert error is None
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_gb_2', 'tr_gb_3'])
        assert deal.id in released
        assert db.session.get(
            DealContribution, contributions[0].id).status == 'held'
        assert db.session.get(
            DealContribution, contributions[1].id).status == 'released'
        assert db.session.get(
            DealContribution, contributions[2].id).status == 'released'
        assert db.session.get(Deal, deal.id).status == \
            'awaiting_confirmation'
        assert Notification.query.filter_by(
            recipient_id=third_user.id, type='deal_paid').count() >= 1
        assert Notification.query.filter_by(
            recipient_id=fourth.id, type='deal_paid').count() >= 1
        assert Notification.query.filter_by(
            recipient_id=second_user.id, type='deal_paid').count() == 0

    def test_retry_group_buy_before_deadline_on_connect_ready(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """SHOULD-FIX S4: an organizer who finishes Connect setup
        BEFORE the 48h deadline gets their group-buy payout retried
        at once — awaiting_confirmation group buys are retryable in
        retry_deal_payouts even though they never dual-confirm."""
        _set_stripe_keys()
        deal = self._group_buy_held(app, client, sample_user, login_as)
        c1 = self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_s4_1')
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        # The deadline is still 48h out (SQLite stores it naive).
        assert deal.auto_release_at > utc_now().replace(tzinfo=None)
        # No Connect account yet: the release waits on onboarding.
        ok, msg = release_deal_escrow(deal, require_both=False)
        assert ok is False
        assert 'payout setup' in msg.lower()
        payout = DealPayout.query.filter_by(
            deal_id=deal.id,
            contribution_id=c1.id).first()
        assert payout is not None
        assert payout.status == 'pending'
        # Still nothing to retry while the account is not ready.
        assert retry_deal_payouts(sample_user.id) == []
        # The organizer finishes Connect setup: the retry fires
        # now, before the deadline.
        _connect_account(sample_user)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_s4_1'):
            results = retry_deal_payouts(sample_user.id)
        assert len(results) == 1
        assert results[0][1] is True
        assert db.session.get(
            DealContribution, c1.id).status == 'released'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_s4_1'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    def test_webhook_unknown_contribution_cancels_pi_and_records_orphan(
            self, app, client, sample_user, second_user, login_as):
        """SHOULD-FIX S5: a checkout webhook naming an unknown
        contribution returns 200, attempts to cancel the
        authorization, and records the orphan on the deal when the
        cancel fails — the hold never orphans silently until Stripe
        expiry."""
        _set_stripe_keys()
        deal = self._group_buy_held(app, client, sample_user, login_as)
        unknown_id = str(uuid.uuid4())
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel',
                   side_effect=stripe.error.StripeError('boom')) as cancel:
            resp = self._deal_webhook(
                client, deal.id, pi='pi_orphan_test',
                contribution_id=unknown_id,
                buyer_id=second_user.id)
        assert resp.status_code == 200
        assert cancel.called
        assert db.session.get(
            Deal, deal.id).orphaned_payment_intent == 'pi_orphan_test'
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 0

    def test_find_or_create_group_buy_payout_idempotent(
            self, app, sample_user, second_user):
        """SHOULD-FIX S6: creating the same group-buy payout twice
        never 500s on the widened unique constraint — the second
        call returns the existing row, and only one row exists.
        Two concurrent creates race the same way: one wins, the
        other catches the IntegrityError and re-fetches."""
        _set_stripe_keys()
        deal = _make_deal(
            sample_user, kind='group_buy', price=50, status='held',
            payment_status='unsecured', category='electronics',
            title='Bulk olive oil buy, 12 bottles',
            pickup_location='Laval, QC')
        contribution = DealContribution(
            deal_id=deal.id, contributor_id=second_user.id,
            amount=Decimal('50'), status='held')
        db.session.add(contribution)
        db.session.commit()
        p1 = _find_or_create_group_buy_payout(deal, contribution)
        assert p1 is not None
        p2 = _find_or_create_group_buy_payout(deal, contribution)
        assert p2.id == p1.id
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 1
        # Concurrent creates on two sessions: exactly one row.
        db.session.delete(p1)
        db.session.commit()
        deal_id = deal.id
        contribution_id = contribution.id
        loaded = threading.Barrier(2)
        results = {}

        def racer(key):
            with app.app_context():
                d = db.session.get(Deal, deal_id)
                c = db.session.get(DealContribution, contribution_id)
                db.session.expunge(d)
                db.session.expunge(c)
                db.session.remove()
                loaded.wait(timeout=10)
                d = db.session.get(Deal, deal_id)
                c = db.session.get(DealContribution, contribution_id)
                payout = _find_or_create_group_buy_payout(d, c)
                db.session.commit()
                results[key] = payout.id

        t1 = threading.Thread(target=racer, args=('A',))
        t2 = threading.Thread(target=racer, args=('B',))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        assert not t1.is_alive() and not t2.is_alive()
        assert results['A'] == results['B']
        db.session.expire_all()
        assert DealPayout.query.filter_by(deal_id=deal_id).count() == 1

    def test_cancelled_contributor_cannot_resolve(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """SHOULD-FIX S7: a contributor whose join was cancelled at
        delivery cannot arbitrate — even when they are a site admin
        who could otherwise resolve disputes on the deal."""
        second_user.role = 'admin'
        db.session.commit()
        _set_stripe_keys()
        _connect_account(sample_user)
        deal = self._group_buy_held(app, client, sample_user, login_as)
        # Second (an admin) joins but never pays.
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        self._join_and_fund(
            client, deal, 'third@example.com', login_as, 'pi_s7_1')
        # Delivery cancels the unpaid join.
        login_as(client, 'testuser@example.com')
        deal = self._deliver(client, deal)
        cancelled = DealContribution.query.filter_by(
            deal_id=deal.id, contributor_id=second_user.id).first()
        assert cancelled.status == 'cancelled'
        assert can_resolve_deal_dispute(
            db.session.get(Deal, deal.id), second_user) is False
        # A never-joined admin still can.
        assert can_resolve_deal_dispute(
            db.session.get(Deal, deal.id), sample_admin) is True


# ---------------------------------------------------------------------------
# Phase 5 — Milestone jobs
# ---------------------------------------------------------------------------

class TestPhase5Milestone:
    @pytest.fixture(autouse=True)
    def _enable_milestone_posting(self, monkeypatch):
        """Milestone posting defaults ON since the one-hold-per-step
        redesign passed audit + re-audit — the flag is set here
        explicitly so these tests keep passing even if the default
        is ever flipped off again (kill-switch)."""
        import utils.deals as deal_engine
        monkeypatch.setattr(
            deal_engine, 'MILESTONE_POSTING_ENABLED', True)

    def _steps_data(self, steps=(('Design the kitchen', '50'),
                                  ('Build the cabinets', '50'))):
        """Milestone form fields for the given (title, amount) rows."""
        data = {}
        for i, (title, amount) in enumerate(steps, start=1):
            data[f'milestone_title_{i}'] = title
            data[f'milestone_amount_{i}'] = amount
        return data

    def _post_milestone(self, client, price='100',
                        steps=(('Design the kitchen', '50'),
                               ('Build the cabinets', '50')),
                        **overrides):
        data = {
            'kind': 'milestone', 'category': 'home_services',
            'title': 'Renovate my kitchen cabinets',
            'description': 'Design and build new kitchen cabinets in Laval, two steps.',
            'price': price, 'currency': 'CAD',
            'location': 'Laval, QC', 'attestation': 'y',
        }
        data.update(self._steps_data(steps))
        data.update(overrides)
        return client.post('/deals/post', data=data)

    def _deal_webhook(self, client, deal_id, pi='pi_ms_test',
                      milestone_id=None):
        """Deliver a checkout.session.completed event for a
        poster-funded deal Checkout session (no buyer_id — the
        poster funded, like a gig) — or, with milestone_id, for
        ONE step's hold (the redesign's per-step Checkout)."""
        metadata = {'deal_id': deal_id}
        if milestone_id is not None:
            metadata['milestone_id'] = milestone_id
        event = {
            'id': f'evt_{uuid.uuid4().hex[:8]}',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': f'cs_{uuid.uuid4().hex[:8]}',
                'payment_intent': pi,
                'metadata': metadata,
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            return client.post(
                '/bounties/stripe-webhook', data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'})

    def _milestone_posted(self, app, client, sample_user, login_as,
                          price='100',
                          steps=(('Design the kitchen', '50'),
                                 ('Build the cabinets', '50'))):
        """A posted milestone job: held on the board at once, NO
        money held yet, NO deal-level Checkout at posting (one
        hold per step — the redesign). The steps are stored
        pending; step 1 becomes current only when the provider
        takes the job."""
        _set_stripe_keys()
        login_as(client, 'testuser@example.com')
        session = SimpleNamespace(url='https://checkout.stripe.test/ms')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = self._post_milestone(
                client, price=price, steps=steps)
        assert resp.status_code == 302, resp.data
        # No Checkout session is created at posting — a milestone
        # job holds no money until its first step is funded.
        assert create.called is False
        deal = Deal.query.first()
        assert deal is not None
        assert deal.kind == 'milestone'
        assert deal.status == 'held'
        assert deal.payment_status == 'unsecured'
        assert deal.stripe_payment_intent is None
        assert DealMilestone.query.filter_by(
            deal_id=deal.id).count() == len(steps)
        return deal

    def _fund_step(self, app, deal, milestone, pi='pi_ms_step'):
        """Fund ONE step's hold (engine level): the poster pays
        the step amount + 3% (a $50 step holds $51.50), the
        webhook secures the step, and the step becomes pending
        (workable) with its own PaymentIntent. Returns the
        PaymentIntent id."""
        _set_stripe_keys()
        total, fee = contribution_checkout_total(milestone.amount)
        session = SimpleNamespace(
            url='https://checkout.stripe.test/ms-step')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            url = fund_milestone_step(
                deal, milestone,
                'https://example.test/success',
                'https://example.test/cancel')
        assert url == 'https://checkout.stripe.test/ms-step'
        kwargs = create.call_args.kwargs
        assert kwargs['payment_intent_data'] == {'capture_method': 'manual'}
        assert kwargs['metadata'] == {
            'deal_id': deal.id, 'milestone_id': milestone.id}
        assert kwargs['idempotency_key'] == (
            f'deal-{deal.id}-milestone-{milestone.id}-'
            f'{to_cents(total)}')
        assert kwargs['line_items'][0]['price_data']['unit_amount'] == (
            to_cents(total))
        assert mark_milestone_secured(deal, milestone, pi) is True
        db.session.commit()
        milestone = db.session.get(DealMilestone, milestone.id)
        assert milestone.status == 'pending'
        assert milestone.payment_intent_id == pi
        return pi

    def _milestone_active(self, app, sample_user, second_user,
                          price=100,
                          steps=(('Design the kitchen', 50),
                                 ('Build the cabinets', 50))):
        """Engine-level: a milestone job taken by the provider.
        Step 1 is current in 'awaiting_funding' (the poster
        still has to fund it — no money held yet); later steps
        stay pending. Returns (deal, [milestones in order])."""
        deal = _make_deal(
            sample_user, kind='milestone', price=price,
            payment_status='unsecured',
            category='home_services',
            title='Renovate my kitchen cabinets')
        milestones = []
        for order, (title, amount) in enumerate(steps):
            milestone = DealMilestone(
                deal_id=deal.id, title=title, amount=amount,
                sort_order=order)
            db.session.add(milestone)
            milestones.append(milestone)
        db.session.commit()
        assert take_deal(deal, second_user)[0] is True
        assert deal.status == 'active'
        assert deal.fulfiller_id == second_user.id
        assert db.session.get(
            DealMilestone, milestones[0].id).status == 'awaiting_funding'
        assert all(
            db.session.get(DealMilestone, m.id).status == 'pending'
            for m in milestones[1:])
        return deal, milestones

    def _pay_step_1(self, app, sample_user, second_user):
        """An active milestone job with step 1 released via the
        poster's confirmation (realistic Stripe mock): the $50
        step's own $51.50 hold is captured for exactly $50 —
        provider $45.84 / platform $2.41. Returns (deal, [m1, m2],
        transfer_id, realistic_mock) — the mock is returned so
        the caller can assert per-PI capture counts."""
        _set_stripe_keys()
        if ConnectAccount.query.filter_by(
                user_id=second_user.id).first() is None:
            _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_ms_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        rs = _RealisticStripe()
        rs.add_pi('pi_ms_1', 5150)
        with rs:
            ok, _msg = confirm_milestone(deal, m1, sample_user)
        assert ok is True
        db.session.commit()
        assert db.session.get(DealMilestone, m1.id).status == 'released'
        assert db.session.get(Deal, deal.id).status == 'active'
        assert db.session.get(
            DealMilestone, m2.id).status == 'awaiting_funding'
        assert db.session.get(
            DealMilestone, m2.id).payment_intent_id is None
        assert rs.capture_count('pi_ms_1') == 1
        assert rs.captured_amount('pi_ms_1') == 5000
        assert len(rs.transfers) == 1
        return deal, milestones, rs.transfers[0]['id'], rs

    # -- Phase 5 audit follow-ups (pre-work) ------------------------

    def test_dismissed_dispute_restores_step_clock(
            self, app, sample_user, second_user, sample_admin):
        """P-A: a step marked done, dispute opened, clock expires
        during the dispute — dismissal mints a FRESH 3-day step
        clock instead of leaving the step's auto_release_at in
        the past (the next sweep would have released it at once)."""
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_pa_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        dispute, error = open_dispute(
            deal, sample_user,
            'The first step does not look finished to me, please check.')
        assert dispute is not None, error
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'disputed'
        # The 3-day clock expires while the dispute is open.
        m1 = db.session.get(DealMilestone, m1.id)
        m1.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        ok, _msg = resolve_dispute(dispute, sample_admin, 'dismissed')
        assert ok is True
        db.session.commit()
        m1 = db.session.get(DealMilestone, m1.id)
        assert m1.status == 'awaiting_confirmation'
        assert m1.auto_release_at is not None
        assert _as_aware_utc(m1.auto_release_at) > utc_now()
        assert _as_aware_utc(m1.auto_release_at) > (
            utc_now() + timedelta(days=2))
        assert _as_aware_utc(m1.auto_release_at) <= (
            utc_now() + timedelta(days=3, minutes=5))
        assert db.session.get(Deal, deal.id).status == 'active'
        # And the sweep does NOT release it now.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_pa_1'):
            released = auto_release_sweep()
        assert deal.id not in released
        assert db.session.get(
            DealMilestone, m1.id).status == 'awaiting_confirmation'

    def test_dismissed_dispute_mints_fresh_step_clock_always(
            self, app, sample_user, second_user, sample_admin):
        """S1: a step marked done, dispute opened + dismissed with
        most of the 3-day clock still left — dismissal mints a
        FRESH 3-day step clock (gig parity), not the leftover
        minutes: a dispute must never shrink the poster's window
        to confirm or dispute again, however long the dispute
        took. The dispute is LONG on purpose: the clock is moved
        to ~1 day left at dismissal, so the old code (which kept
        the leftover) FAILS this test while the fresh-clock code
        passes — an instantaneous dispute cannot discriminate,
        since its leftover reads ~3d either way. The sweep does
        NOT release the step afterwards."""
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_s1_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        dispute, error = open_dispute(
            deal, sample_user,
            'The first step does not look finished to me, please check.')
        assert dispute is not None, error
        db.session.commit()
        # Simulate a LONG dispute: 2 days pass while it is open,
        # so only ~1 day of the original clock is left at
        # dismissal.
        m1 = db.session.get(DealMilestone, m1.id)
        m1.auto_release_at = utc_now() + timedelta(days=1)
        db.session.commit()
        leftover_at_dismissal = timedelta(days=1)
        ok, _msg = resolve_dispute(dispute, sample_admin, 'dismissed')
        assert ok is True
        db.session.commit()
        m1 = db.session.get(DealMilestone, m1.id)
        assert m1.status == 'awaiting_confirmation'
        fresh = _as_aware_utc(m1.auto_release_at) - utc_now()
        # Fresh clock: ~3 days, NOT the ~1 day leftover.
        assert fresh > timedelta(days=2), fresh
        assert fresh <= timedelta(days=3, minutes=5), fresh
        assert fresh > leftover_at_dismissal + timedelta(hours=1), (
            f'clock not refreshed: fresh={fresh} '
            f'leftover={leftover_at_dismissal}')
        assert db.session.get(Deal, deal.id).status == 'active'
        # And the sweep does NOT release it now.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_s1_1'):
            released = auto_release_sweep()
        assert deal.id not in released
        assert db.session.get(
            DealMilestone, m1.id).status == 'awaiting_confirmation'

    def test_out_of_order_confirm_refused_after_reversal_reopen(
            self, app, sample_user, second_user):
        """P-B: step 1 released, step 2 marked done, step 1's
        transfer then fails — step 1 returns to awaiting
        confirmation while step 2 is awaiting too. Confirming
        (or releasing) step 2 while step 1 is still unpaid is
        refused; step 1 itself still confirms fine."""
        deal, milestones, tr1, rs1 = self._pay_step_1(
            app, sample_user, second_user)
        m1, m2 = milestones
        # Step 2 is current and awaiting funding — fund it before
        # it can be marked done.
        assert db.session.get(
            DealMilestone, m2.id).status == 'awaiting_funding'
        self._fund_step(app, deal, m2, pi='pi_ms_2')
        assert mark_milestone_done(deal, m2, second_user)[0] is True
        db.session.commit()
        # Step 1's transfer fails after it was reported paid: the
        # step reopens to awaiting_confirmation.
        handle_transfer_event(
            'transfer.failed', SimpleNamespace(id=tr1))
        db.session.commit()
        m1 = db.session.get(DealMilestone, m1.id)
        m2 = db.session.get(DealMilestone, m2.id)
        assert m1.status == 'awaiting_confirmation'
        assert m2.status == 'awaiting_confirmation'
        assert db.session.get(Deal, deal.id).status == 'active'
        ok, msg = confirm_milestone(deal, m2, sample_user)
        assert ok is False
        assert 'order' in msg
        ok, msg = release_milestone_escrow(deal, m2)
        assert ok is False
        assert 'order' in msg
        # Step 1 is the current step again — it still confirms,
        # and the retry does NOT capture its PI a second time
        # (captured_at is set: only the transfer is re-attempted).
        rs2 = _RealisticStripe()
        rs2.add_pi('pi_ms_1', 5150)
        rs2.set_pi_status('pi_ms_1', 'succeeded', captured_cents=5000)
        rs2.add_pi('pi_ms_2', 5150)
        with rs2:
            ok, _msg = confirm_milestone(deal, m1, sample_user)
        assert ok is True
        assert rs2.capture_count('pi_ms_1') == 0
        assert len(rs2.transfers) == 1
        assert rs2.transfers[0]['source'] == 'pi_ms_1'
        assert db.session.get(
            DealMilestone, m1.id).status == 'released'

    def test_blank_step_title_rejected_by_engine(
            self, app, sample_user):
        """P-C: a blank / whitespace-only step title is refused
        by validate_milestone_set (the form already refuses it —
        this is the engine backstop, so a bypassed form can never
        fund a nameless step)."""
        with pytest.raises(ValueError):
            validate_milestone_set(
                100, [('   ', 50), ('Build the cabinets', 50)])
        with pytest.raises(ValueError):
            validate_milestone_set(
                100, [('', 50), ('Build the cabinets', 50)])
        deal = _make_deal(sample_user, kind='milestone', price=100)
        db.session.add(DealMilestone(
            deal_id=deal.id, title='  ', amount=50, sort_order=0))
        db.session.add(DealMilestone(
            deal_id=deal.id, title='Build the cabinets', amount=50,
            sort_order=1))
        db.session.commit()
        with pytest.raises(ValueError):
            validate_milestone_set(
                deal.price, list(deal.milestones))
        # A titled set still passes.
        assert validate_milestone_set(
            100, [('Design the kitchen', 50),
                  ('Build the cabinets', 50)]) == [
            Decimal('50'), Decimal('50')]

    # -- floors / validation --------------------------------------------

    def test_milestone_floor_model(self, app, sample_user):
        """$20 is the milestone total floor — $19 raises, $20
        passes, $0 and None raise (a $0 total could never split
        into $5+ steps), and the kwarg-order bypass is closed
        (price before kind)."""
        from models.deal import MIN_MILESTONE_PRICE_CAD
        assert MIN_MILESTONE_PRICE_CAD == 20
        with pytest.raises(ValueError):
            Deal(kind='milestone', poster_id=sample_user.id, price=19,
                 title='Cheap milestone job', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='milestone', poster_id=sample_user.id, price=0,
                 title='Free milestone job', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='milestone', poster_id=sample_user.id, price=None,
                 title='Priceless milestone', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(price=19, kind='milestone', poster_id=sample_user.id,
                 title='Cheap milestone job', description='y' * 30)
        ok = Deal(kind='milestone', poster_id=sample_user.id, price=20,
                  title='Twenty dollar job', description='y' * 30)
        db.session.add(ok)
        db.session.commit()

    def test_milestone_floor_at_form(
            self, app, client, sample_user, login_as):
        """The form rejects a $19 total and accepts $20."""
        login_as(client, 'testuser@example.com')
        resp = self._post_milestone(
            client, price='19',
            steps=(('Only step one', '10'), ('Only step two', '9')))
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'at least $20' in resp.data
        resp = self._post_milestone(
            client, price='20',
            steps=(('Only step one', '10'), ('Only step two', '10')))
        assert resp.status_code == 302
        assert Deal.query.count() == 1

    def test_milestone_sum_mismatch_rejected(
            self, app, client, sample_user, second_user, login_as):
        """Steps must add up to the total exactly: 40 + 50 != 100
        is refused at the form, at the engine validator, and at
        the fund backstop (a persisted mismatched set cannot be
        funded) — never silently adjusted."""
        login_as(client, 'testuser@example.com')
        resp = self._post_milestone(
            client, price='100',
            steps=(('Design the kitchen', '40'),
                   ('Build the cabinets', '50')))
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'add up to the total price' in resp.data
        with pytest.raises(ValueError):
            validate_milestone_set(
                100, [('Design the kitchen', Decimal('40')),
                      ('Build the cabinets', Decimal('50'))])
        ok = validate_milestone_set(
            100, [('Design the kitchen', Decimal('50')),
                  ('Build the cabinets', Decimal('50'))])
        assert ok == [Decimal('50'), Decimal('50')]
        # The fund backstop: a milestone job NEVER funds at the
        # deal level (one hold per step) — fund_deal refuses it
        # outright, so a mismatched set persisted behind the
        # form's back can never hold the poster's money.
        deal = _make_deal(sample_user, kind='milestone', price=100)
        for order, amount in enumerate((40, 50)):
            db.session.add(DealMilestone(
                deal_id=deal.id, title=f'Step {order + 1}',
                amount=amount, sort_order=order))
        db.session.commit()
        with pytest.raises(ValueError, match='one step at a time'):
            fund_deal(deal, 'https://example.test/success',
                      'https://example.test/cancel')

    def test_milestone_count_rules(
            self, app, client, sample_user, login_as):
        """At least 2 steps (a 1-step job is a gig — the form
        points at gigs) and at most 5 (the engine validator
        refuses 6); 5 steps pass the validator."""
        login_as(client, 'testuser@example.com')
        resp = self._post_milestone(
            client, price='50', steps=(('Only step', '50'),))
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'at least 2 steps' in resp.data
        assert b'one-step job is a gig' in resp.data
        with pytest.raises(ValueError):
            validate_milestone_set(
                100, [(f'Step {i}', Decimal('20'))
                      for i in range(6)])
        ok = validate_milestone_set(
            100, [(f'Step {i}', Decimal('20')) for i in range(5)])
        assert len(ok) == 5

    def test_milestone_amount_floor(
            self, app, client, sample_user, login_as):
        """Each step needs at least $5 — a $4 step is refused at
        the form and at the engine validator."""
        login_as(client, 'testuser@example.com')
        resp = self._post_milestone(
            client, price='100',
            steps=(('Design the kitchen', '4'),
                   ('Build the cabinets', '96')))
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'at least $5' in resp.data
        with pytest.raises(ValueError):
            validate_milestone_set(
                100, [('Design the kitchen', Decimal('4')),
                      ('Build the cabinets', Decimal('96'))])

    # -- posting / board / detail ----------------------------------------

    def test_milestone_post_stores_steps(
            self, app, client, sample_user, login_as):
        """Posting stores the steps (titles, amounts, order) on
        the held deal, and the post page offers milestone in the
        kind selector with the steps block. No money is held at
        posting — the job lists at once, waiting for a provider."""
        login_as(client, 'testuser@example.com')
        resp = client.get('/deals/post?kind=milestone')
        assert resp.status_code == 200
        assert b'selected value="milestone"' in resp.data
        assert b'Milestone steps' in resp.data
        resp = self._post_milestone(client)
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal is not None
        assert deal.kind == 'milestone'
        assert deal.status == 'held'
        assert deal.payment_status == 'unsecured'
        assert deal.stripe_payment_intent is None
        assert deal.price == Decimal('100')
        assert deal.payer_is_poster is True
        milestones = DealMilestone.query.filter_by(
            deal_id=deal.id).order_by(
            DealMilestone.sort_order).all()
        assert [(m.title, m.amount) for m in milestones] == [
            ('Design the kitchen', Decimal('50')),
            ('Build the cabinets', Decimal('50')),
        ]
        assert all(m.status == 'pending' for m in milestones)
        assert all(m.payment_intent_id is None for m in milestones)

    def test_milestone_board_and_detail(
            self, app, client, sample_user, second_user, login_as):
        """A posted milestone job lists on the board (kind filter
        finds it, the gig filter does not — it is visible from
        'held' with no money held yet) and the detail shows the
        step checklist, the progress line and the per-step
        protection explainer. Before take, both steps show
        Pending (neither is funded)."""
        deal = self._milestone_posted(
            app, client, sample_user, login_as)
        resp = client.get('/deals/?kind=milestone')
        assert resp.status_code == 200
        assert b'Renovate my kitchen cabinets' in resp.data
        resp = client.get('/deals/?kind=gig')
        assert b'Renovate my kitchen cabinets' not in resp.data
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Milestone steps' in resp.data
        assert b'Design the kitchen' in resp.data
        assert b'Build the cabinets' in resp.data
        assert b'Step 1 of 2' in resp.data
        assert b'CA$0.00 of CA$100.00 released' in resp.data
        assert b'Each step gets its own card authorization' in resp.data
        assert b'Current step' in resp.data
        assert b'Pending' in resp.data
        assert b'Funded' not in resp.data
        assert b'Awaiting funding' not in resp.data

    def test_milestone_role_buttons(
            self, app, client, sample_user, second_user, login_as):
        """Only the current step has action buttons, and only for
        the right side: while step 1 awaits funding, the POSTER
        sees 'Fund step 1 ($50.00)' and the provider sees no
        action at all; once funded, the provider sees 'Mark step
        done' (the poster does not); once marked, the poster sees
        'Confirm step done' (the provider does not). The
        gig-style mark-done/confirm buttons never show for
        milestone jobs."""
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1 = milestones[0]
        # Step 1 awaits funding: only the poster has an action.
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Fund step 1 (CA$50.00)' in resp.data
        assert b'Awaiting funding' in resp.data
        assert b'Mark step done' not in resp.data
        assert b'Confirm step done' not in resp.data
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Fund step 1' not in resp.data
        assert b'Mark step done' not in resp.data
        assert b'Confirm step done' not in resp.data
        assert b'>Mark done<' not in resp.data
        assert b'>Confirm<' not in resp.data
        # Funded: the provider marks done, the poster does not.
        self._fund_step(app, deal, m1, pi='pi_rb_1')
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Mark step done' in resp.data
        assert b'Fund step 1' not in resp.data
        assert b'Confirm step done' not in resp.data
        assert b'Funded' in resp.data
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'Mark step done' not in resp.data
        assert b'Confirm step done' not in resp.data
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'Confirm step done' in resp.data
        assert b'Mark step done' not in resp.data
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'Confirm step done' not in resp.data
        assert b'Waiting for confirmation' in resp.data

    def test_milestone_draft_round_trip(
            self, app, client, sample_user, login_as):
        """Draft-first posting keeps the step list: an anonymous
        submit stashes the titles + amounts, and after sign-in
        the draft restores them on the post page."""
        resp = self._post_milestone(client)
        assert resp.status_code == 302
        assert '/auth/login' in resp.location
        assert Deal.query.count() == 0
        login_as(client, 'testuser@example.com')
        resp = client.get('/deals/post?draft=1')
        assert resp.status_code == 200
        assert b'Design the kitchen' in resp.data
        assert b'Build the cabinets' in resp.data
        assert b'Milestone steps' in resp.data
        resp = self._post_milestone(client)
        assert resp.status_code == 302
        deal = Deal.query.first()
        assert deal is not None
        assert deal.status == 'held'
        assert DealMilestone.query.filter_by(
            deal_id=deal.id).count() == 2

    # -- take ------------------------------------------------------------

    def test_milestone_take_rules(
            self, app, client, sample_user, second_user, login_as):
        """The poster cannot take their own job; a deactivated
        user cannot take; the provider takes and the deal goes
        active — step 1 becomes current in 'awaiting_funding'
        (the poster is told to fund it), step 2 stays pending
        with no hold."""
        deal = self._milestone_posted(
            app, client, sample_user, login_as)
        # The poster cannot take their own job (route + engine).
        login_as(client, 'testuser@example.com')
        resp = client.post(f'/deals/{deal.id}/take')
        assert resp.status_code == 302
        assert db.session.get(Deal, deal.id).fulfiller_id is None
        assert take_deal(deal, sample_user)[0] is False
        # A deactivated user is refused. (The fixture object is
        # stale — the fixtures live in another session — so the
        # take uses the freshly loaded row, like the engine does.)
        from models.user import User
        deactivated = db.session.get(User, second_user.id)
        deactivated.is_active = False
        db.session.commit()
        assert take_deal(deal, deactivated)[0] is False
        deactivated.is_active = True
        db.session.commit()
        # The provider takes: active, step 1 awaiting funding,
        # step 2 still pending with no hold.
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take')
        assert resp.status_code == 302
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert deal.fulfiller_id == second_user.id
        steps = DealMilestone.query.filter_by(
            deal_id=deal.id).order_by(
            DealMilestone.sort_order).all()
        assert steps[0].status == 'awaiting_funding'
        assert steps[0].payment_intent_id is None
        assert steps[1].status == 'pending'
        assert steps[1].payment_intent_id is None
        # The poster was told to fund step 1.
        fund_note = Notification.query.filter_by(
            recipient_id=sample_user.id, type='deal_funded').all()
        assert any('Fund step 1' in (n.title or '')
                   for n in fund_note)

    # -- full lifecycle ---------------------------------------------------

    def test_milestone_lifecycle_end_to_end(
            self, app, client, sample_user, second_user, login_as):
        """Post -> NO Checkout at posting, deal held with no money
        held -> provider takes -> step 1 awaiting funding (step 2
        has no hold, poster not charged) -> poster funds step 1
        ($51.50 hold, its own PI) -> webhook secures -> provider
        marks done -> poster confirms -> capture $50 from step
        1's PI ONLY -> provider $45.84 / platform $2.41, step 1
        released -> step 2 becomes current awaiting funding
        (still no PI) -> poster funds step 2 ($51.50, a DIFFERENT
        PI) -> mark done -> 3-day sweep releases -> provider
        another $45.84 / platform $2.41, deal completed. Totals:
        provider $91.68 / platform $4.82 / poster charged $51.50
        + $51.50 across the two holds (never $103 up front).
        Step 1's PI was captured exactly once and never touched
        again — the realistic mock raises on a second capture."""
        _set_stripe_keys()
        _connect_account(second_user)  # the provider is the payee
        deal = self._milestone_posted(
            app, client, sample_user, login_as)
        milestones = DealMilestone.query.filter_by(
            deal_id=deal.id).order_by(
            DealMilestone.sort_order).all()
        m1, m2 = milestones
        # The provider takes it: step 1 awaits funding.
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/take')
        assert resp.status_code == 302
        assert db.session.get(Deal, deal.id).status == 'active'
        m1 = db.session.get(DealMilestone, m1.id)
        m2 = db.session.get(DealMilestone, m2.id)
        assert m1.status == 'awaiting_funding'
        assert m1.payment_intent_id is None
        assert m2.status == 'pending'
        assert m2.payment_intent_id is None
        # Step 1: the poster funds it through the route — a $50
        # step holds $51.50 (step + 3%), its own PI, its own
        # idempotency key.
        login_as(client, 'testuser@example.com')
        session = SimpleNamespace(url='https://checkout.stripe.test/ms1')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = client.get(f'/deals/milestones/{m1.id}/fund')
        assert resp.status_code == 302
        assert resp.location == 'https://checkout.stripe.test/ms1'
        kwargs = create.call_args.kwargs
        assert kwargs['payment_intent_data'] == {'capture_method': 'manual'}
        assert kwargs['metadata'] == {
            'deal_id': deal.id, 'milestone_id': m1.id}
        assert kwargs['idempotency_key'] == (
            f'deal-{deal.id}-milestone-{m1.id}-5150')
        assert kwargs['line_items'][0]['price_data']['unit_amount'] == 5150
        resp = self._deal_webhook(client, deal.id, pi='pi_ms_1',
                                  milestone_id=m1.id)
        assert resp.status_code == 200
        m1 = db.session.get(DealMilestone, m1.id)
        assert m1.status == 'pending'
        assert m1.payment_intent_id == 'pi_ms_1'
        # The provider is told the step is funded.
        fund_note = Notification.query.filter_by(
            recipient_id=second_user.id, type='deal_funded').all()
        assert any('Step funded' in (n.title or '')
                   for n in fund_note)
        # Step 1: provider marks done (route), poster confirms
        # (route) — the release captures exactly $50 from step
        # 1's OWN PI, under the realistic mock.
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/milestones/{m1.id}/mark-done')
        assert resp.status_code == 302
        m1 = db.session.get(DealMilestone, m1.id)
        assert m1.status == 'awaiting_confirmation'
        assert m1.auto_release_at is not None
        # The 3-day clock: the gig default, not 48h. (SQLite
        # reads the stored deadline back naive — normalize it
        # before comparing with the aware utc_now().)
        assert _as_aware_utc(
            m1.auto_release_at) - utc_now() > timedelta(days=2)
        assert _as_aware_utc(
            m1.auto_release_at) - utc_now() <= timedelta(days=3)
        login_as(client, 'testuser@example.com')
        rs1 = _RealisticStripe()
        rs1.add_pi('pi_ms_1', 5150)
        with rs1:
            resp = client.post(f'/deals/milestones/{m1.id}/confirm')
        assert resp.status_code == 302
        assert rs1.capture_calls == [('pi_ms_1', 5000)]
        assert len(rs1.transfers) == 1
        assert rs1.transfers[0]['amount'] == 4584
        assert rs1.transfers[0]['source'] == 'pi_ms_1'
        m1 = db.session.get(DealMilestone, m1.id)
        assert m1.status == 'released'
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert milestone_released_total(deal) == Decimal('50')
        assert current_milestone(deal).id == m2.id
        # Step 2 became current and awaits funding — still no PI,
        # poster still not charged for it.
        m2 = db.session.get(DealMilestone, m2.id)
        assert m2.status == 'awaiting_funding'
        assert m2.payment_intent_id is None
        payout1 = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        assert payout1 is not None
        assert payout1.kind == 'seller'
        assert payout1.recipient_id == second_user.id
        assert payout1.gross_amount == Decimal('50')
        assert payout1.amount == Decimal('45.84')
        assert payout1.platform_fee == Decimal('2.41')
        assert payout1.status == 'processing'
        assert payout1.stripe_transfer_id == rs1.transfers[0]['id']
        # Step 2: the poster funds it — a DIFFERENT PI, another
        # $51.50 hold. The poster was never charged $103 up front.
        session2 = SimpleNamespace(url='https://checkout.stripe.test/ms2')
        with patch('stripe.checkout.Session.create',
                   return_value=session2) as create2:
            resp = client.get(f'/deals/milestones/{m2.id}/fund')
        assert resp.status_code == 302
        assert resp.location == 'https://checkout.stripe.test/ms2'
        kwargs2 = create2.call_args.kwargs
        assert kwargs2['metadata'] == {
            'deal_id': deal.id, 'milestone_id': m2.id}
        assert kwargs2['idempotency_key'] == (
            f'deal-{deal.id}-milestone-{m2.id}-5150')
        assert kwargs2['line_items'][0]['price_data']['unit_amount'] == 5150
        assert kwargs2['idempotency_key'] != kwargs['idempotency_key']
        resp = self._deal_webhook(client, deal.id, pi='pi_ms_2',
                                  milestone_id=m2.id)
        assert resp.status_code == 200
        m2 = db.session.get(DealMilestone, m2.id)
        assert m2.status == 'pending'
        assert m2.payment_intent_id == 'pi_ms_2'
        assert m2.payment_intent_id != m1.payment_intent_id
        # Step 2: provider marks done, the poster stays silent —
        # the 3-day sweep releases exactly that step, from ITS
        # OWN PI. Step 1's PI is never touched again.
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/milestones/{m2.id}/mark-done')
        assert resp.status_code == 302
        m2 = db.session.get(DealMilestone, m2.id)
        assert m2.status == 'awaiting_confirmation'
        # The sweep does nothing before the deadline.
        assert auto_release_sweep() == []
        m2.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        rs2 = _RealisticStripe()
        rs2.add_pi('pi_ms_1', 5150)
        rs2.set_pi_status('pi_ms_1', 'succeeded', captured_cents=5000)
        rs2.add_pi('pi_ms_2', 5150)
        with rs2:
            released = auto_release_sweep()
        assert deal.id in released
        assert rs2.capture_calls == [('pi_ms_2', 5000)]
        assert rs2.capture_count('pi_ms_1') == 0
        assert len(rs2.transfers) == 1
        assert rs2.transfers[0]['source'] == 'pi_ms_2'
        m2 = db.session.get(DealMilestone, m2.id)
        assert m2.status == 'released'
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert current_milestone(deal) is None
        payout2 = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m2.id).first()
        assert payout2 is not None
        assert payout2.id != payout1.id
        assert payout2.amount == Decimal('45.84')
        assert payout2.platform_fee == Decimal('2.41')
        # Both transfers landing completes the deal — not before.
        handle_transfer_event(
            'transfer.paid',
            SimpleNamespace(id=rs1.transfers[0]['id']))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'active'
        handle_transfer_event(
            'transfer.paid',
            SimpleNamespace(id=rs2.transfers[0]['id']))
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'
        payouts = DealPayout.query.filter_by(
            deal_id=deal.id).order_by(DealPayout.created_at).all()
        assert len(payouts) == 2
        assert sum(p.amount for p in payouts) == Decimal('91.68')
        assert sum(p.platform_fee for p in payouts) == Decimal('4.82')
        assert all(p.status == 'completed' for p in payouts)

    # -- sequential steps -------------------------------------------------

    def test_milestone_sequential_mark_done_refused(
            self, app, client, sample_user, second_user, login_as):
        """Step 2 cannot be marked done before step 1 is released
        — refused by the engine and by the route, and step 2 stays
        pending. An unfunded step cannot be marked done either
        (the poster has to fund it first). Once step 1 releases,
        step 2 still needs funding before it is markable."""
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        ok, _msg = mark_milestone_done(deal, m2, second_user)
        assert ok is False
        assert db.session.get(DealMilestone, m2.id).status == 'pending'
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/milestones/{m2.id}/mark-done')
        assert resp.status_code == 302
        assert db.session.get(DealMilestone, m2.id).status == 'pending'
        # Step 1 itself is unfunded: marking it done is refused
        # until the poster funds it.
        ok, msg = mark_milestone_done(deal, m1, second_user)
        assert ok is False
        assert 'funding' in msg
        self._fund_step(app, deal, m1, pi='pi_seq_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        _set_stripe_keys()
        _connect_account(second_user)
        rs = _RealisticStripe()
        rs.add_pi('pi_seq_1', 5150)
        with rs:
            ok, _msg = confirm_milestone(deal, m1, sample_user)
        assert ok is True
        # Step 2 is current now, but still unfunded — marking
        # done is refused until the poster funds it too.
        assert db.session.get(
            DealMilestone, m2.id).status == 'awaiting_funding'
        ok, msg = mark_milestone_done(deal, m2, second_user)
        assert ok is False
        assert 'funding' in msg
        self._fund_step(app, deal, m2, pi='pi_seq_2')
        assert mark_milestone_done(deal, m2, second_user)[0] is True

    def test_milestone_confirm_roles_refused(
            self, app, sample_user, second_user):
        """Out-of-order confirm is refused; the provider cannot
        confirm their own step (poster-only); the poster cannot
        mark a step done (provider-only); an unfunded step cannot
        be marked done at all."""
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        # Out of order: step 2 is not awaiting confirmation.
        ok, _msg = confirm_milestone(deal, m2, sample_user)
        assert ok is False
        # The poster cannot mark a step done.
        ok, _msg = mark_milestone_done(deal, m1, sample_user)
        assert ok is False
        assert db.session.get(
            DealMilestone, m1.id).status == 'awaiting_funding'
        # An unfunded step cannot be marked done, by anyone.
        ok, msg = mark_milestone_done(deal, m1, second_user)
        assert ok is False
        assert 'funding' in msg
        assert db.session.get(
            DealMilestone, m1.id).status == 'awaiting_funding'
        # The provider cannot confirm their own step.
        self._fund_step(app, deal, m1, pi='pi_cr_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        ok, _msg = confirm_milestone(deal, m1, second_user)
        assert ok is False
        assert db.session.get(
            DealMilestone, m1.id).status == 'awaiting_confirmation'

    # -- sweep ------------------------------------------------------------

    def test_milestone_sweep_releases_only_current_step(
            self, app, sample_user, second_user):
        """3 steps ($40/$30/$30): step 1 confirmed and paid, step 2
        marked done and left past its 3-day deadline — the sweep
        releases exactly step 2 (from step 2's own PI), step 3
        becomes current awaiting funding, and the deal is NOT
        completed."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user,
            steps=(('Step one', 40), ('Step two', 30), ('Step three', 30)))
        m1, m2, m3 = milestones
        self._fund_step(app, deal, m1, pi='pi_sw_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        rs1 = _RealisticStripe()
        rs1.add_pi('pi_sw_1', 4120)
        with rs1:
            ok, _msg = confirm_milestone(deal, m1, sample_user)
        assert ok is True
        assert rs1.capture_calls == [('pi_sw_1', 4000)]
        db.session.commit()
        self._fund_step(app, deal, m2, pi='pi_sw_2')
        assert mark_milestone_done(deal, m2, second_user)[0] is True
        db.session.commit()
        # The sweep does nothing before the deadline.
        assert auto_release_sweep() == []
        assert db.session.get(
            DealMilestone, m2.id).status == 'awaiting_confirmation'
        m2.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        rs2 = _RealisticStripe()
        rs2.add_pi('pi_sw_1', 4120)
        rs2.set_pi_status('pi_sw_1', 'succeeded', captured_cents=4000)
        rs2.add_pi('pi_sw_2', 3090)
        with rs2:
            released = auto_release_sweep()
        assert deal.id in released
        assert rs2.capture_calls == [('pi_sw_2', 3000)]
        assert rs2.capture_count('pi_sw_1') == 0
        assert db.session.get(DealMilestone, m1.id).status == 'released'
        assert db.session.get(DealMilestone, m2.id).status == 'released'
        assert db.session.get(DealMilestone, m3.id).status == 'awaiting_funding'
        assert db.session.get(
            DealMilestone, m3.id).payment_intent_id is None
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert current_milestone(deal).id == m3.id
        assert milestone_released_total(deal) == Decimal('70')

    # -- disputes ----------------------------------------------------------

    def test_milestone_dispute_upheld_mid_job_unfunded_step(
            self, app, sample_user, second_user, sample_admin):
        """Dispute after step 1 was paid, step 2 still UNFUNDED
        (awaiting funding, no hold): upheld ends the deal
        refunded, step 2 is cancelled, step 1 stays released/paid
        — and NO Stripe call happens at all, because nothing was
        held. The message says exactly that: no money was held,
        nothing was charged."""
        deal, milestones, _tr_id, _rs = self._pay_step_1(
            app, sample_user, second_user)
        m1, m2 = milestones
        assert db.session.get(
            DealMilestone, m2.id).status == 'awaiting_funding'
        assert db.session.get(
            DealMilestone, m2.id).payment_intent_id is None
        dispute, error = open_dispute(
            deal, sample_user,
            'The second step was never started, I want my money back.')
        assert dispute is not None, error
        assert db.session.get(Deal, deal.id).status == 'disputed'
        db.session.commit()
        rs = _RealisticStripe()
        with rs:
            ok, _msg = resolve_dispute(
                dispute, sample_admin, 'upheld', 'Step 2 never started.')
        assert ok is True
        # Nothing was held, so Stripe was never touched — no
        # cancel, no capture, no refund.
        assert rs.cancel_calls == []
        assert rs.capture_calls == []
        assert rs.refunds == []
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'refunded'
        assert deal.payment_status == 'refunded'
        assert db.session.get(DealMilestone, m1.id).status == 'released'
        assert db.session.get(DealMilestone, m2.id).status == 'cancelled'
        # The provider stays on the deal: they did step 1 and were
        # paid for it.
        assert deal.fulfiller_id == second_user.id
        assert DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).count() == 1
        refund_note = Notification.query.filter_by(
            recipient_id=sample_user.id, type='deal_refunded').all()
        assert any('No money was held' in (n.body or '')
                   for n in refund_note)

    def test_milestone_dispute_upheld_mid_job_funded_step(
            self, app, sample_user, second_user, sample_admin):
        """Dispute after step 1 was paid, step 2 FUNDED ($50
        held): upheld cancels step 2's hold — and only that hold
        — back to the poster, step 2 is cancelled, the deal ends
        refunded, step 1 stays paid. The message says the hold
        was released, not that a balance was refunded."""
        deal, milestones, _tr_id, _rs = self._pay_step_1(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m2, pi='pi_du_2')
        dispute, error = open_dispute(
            deal, sample_user,
            'The second step was never started, I want my money back.')
        assert dispute is not None, error
        assert db.session.get(Deal, deal.id).status == 'disputed'
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_du_2', 5150)
        with rs:
            ok, _msg = resolve_dispute(
                dispute, sample_admin, 'upheld', 'Step 2 never started.')
        assert ok is True
        # Step 2's hold — and only step 2's hold — was released.
        assert rs.cancel_calls == ['pi_du_2']
        assert rs.capture_calls == []
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'refunded'
        assert deal.payment_status == 'refunded'
        assert db.session.get(DealMilestone, m1.id).status == 'released'
        assert db.session.get(DealMilestone, m2.id).status == 'cancelled'
        assert deal.fulfiller_id == second_user.id
        refund_note = Notification.query.filter_by(
            recipient_id=sample_user.id, type='deal_refunded').all()
        assert any('hold was released back to the poster'
                   in (n.body or '') for n in refund_note)
        assert not any('remaining held balance' in (n.body or '')
                       for n in refund_note)

    def test_milestone_dispute_upheld_uneven_steps(
            self, app, sample_user, second_user, sample_admin):
        """Uneven $30/$70 steps: step 1 ($30) paid, step 2 ($70)
        funded — upheld cancels step 2's $72.10 hold, step 1
        stays paid at $27.39 / $1.44, deal refunded."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user,
            price=100,
            steps=(('First part', 30), ('Second part', 70)))
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_un_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        rs1 = _RealisticStripe()
        rs1.add_pi('pi_un_1', 3090)
        with rs1:
            ok, _msg = confirm_milestone(deal, m1, sample_user)
        assert ok is True
        payout1 = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        assert payout1.amount == Decimal('27.39')
        assert payout1.platform_fee == Decimal('1.44')
        self._fund_step(app, deal, m2, pi='pi_un_2')
        dispute, error = open_dispute(
            deal, sample_user,
            'The second part was never started.')
        assert dispute is not None, error
        db.session.commit()
        rs2 = _RealisticStripe()
        rs2.add_pi('pi_un_2', 7210)
        with rs2:
            ok, _msg = resolve_dispute(
                dispute, sample_admin, 'upheld', 'Step 2 never started.')
        assert ok is True
        assert rs2.cancel_calls == ['pi_un_2']
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'refunded'
        assert db.session.get(DealMilestone, m1.id).status == 'released'
        assert db.session.get(DealMilestone, m2.id).status == 'cancelled'
        assert DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).count() == 1

    def test_milestone_dispute_dismissed_resumes(
            self, app, sample_user, second_user, sample_admin):
        """Dispute after step 1 was paid: while it is open the
        step cannot release (frozen); dismissed, the deal resumes
        where it was and step 2 — still awaiting funding — can be
        funded and marked done again."""
        deal, milestones, _tr_id, _rs = self._pay_step_1(
            app, sample_user, second_user)
        m1, m2 = milestones
        dispute, error = open_dispute(
            deal, sample_user,
            'I think step 2 should have started already, please check.')
        assert dispute is not None, error
        db.session.commit()
        assert mark_milestone_done(deal, m2, second_user)[0] is False
        ok, _msg = release_milestone_escrow(deal, m2)
        assert ok is False
        ok, _msg = resolve_dispute(dispute, sample_admin, 'dismissed')
        assert ok is True
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert db.session.get(DealMilestone, m1.id).status == 'released'
        assert db.session.get(
            DealMilestone, m2.id).status == 'awaiting_funding'
        self._fund_step(app, deal, m2, pi='pi_dd_2')
        assert mark_milestone_done(deal, m2, second_user)[0] is True

    # -- cancel ------------------------------------------------------------

    def test_milestone_cancel_mid_job(
            self, app, sample_user, second_user):
        """Cancel after step 1 was paid and step 2 FUNDED: step
        2's hold is released, the deal ends cancelled, step 2 is
        cancelled and step 1 stays paid. The provider cannot
        cancel; after all steps release, cancel is refused."""
        deal, milestones, _tr_id, _rs = self._pay_step_1(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m2, pi='pi_cx_2')
        # The provider cannot cancel unilaterally — a dispute is
        # their remedy.
        ok, _msg = cancel_deal(deal, second_user)
        assert ok is False
        assert db.session.get(Deal, deal.id).status == 'active'
        rs = _RealisticStripe()
        rs.add_pi('pi_cx_2', 5150)
        with rs:
            ok, msg = cancel_deal(deal, sample_user)
        assert ok is True
        assert 'hold was released' in msg
        assert 'Steps already paid stay paid' in msg
        assert rs.cancel_calls == ['pi_cx_2']
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'cancelled'
        assert deal.payment_status == 'refunded'
        assert db.session.get(DealMilestone, m1.id).status == 'released'
        assert db.session.get(DealMilestone, m2.id).status == 'cancelled'
        # Cancel after completion is refused.
        deal2, milestones2, tr2_1, _rs2 = self._pay_step_1(
            app, sample_user, second_user)
        self._fund_step(app, deal2, milestones2[1], pi='pi_cx_2b')
        assert mark_milestone_done(
            deal2, milestones2[1], second_user)[0] is True
        db.session.commit()
        rs2 = _RealisticStripe()
        rs2.add_pi('pi_cx_2b', 5150)
        with rs2:
            ok, _msg = confirm_milestone(
                deal2, milestones2[1], sample_user)
        assert ok is True
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id=tr2_1))
        handle_transfer_event(
            'transfer.paid',
            SimpleNamespace(id=rs2.transfers[0]['id']))
        db.session.commit()
        assert db.session.get(Deal, deal2.id).status == 'completed'
        ok, _msg = cancel_deal(deal2, sample_user)
        assert ok is False

    def test_milestone_cancel_unfunded_step(
            self, app, sample_user, second_user):
        """Cancel after step 1 was paid, step 2 still UNFUNDED:
        no hold exists, so Stripe is never touched, the deal ends
        cancelled — and the message says exactly that: no money
        was held, nothing was charged. Step 1 stays paid."""
        deal, milestones, _tr_id, _rs = self._pay_step_1(
            app, sample_user, second_user)
        m1, m2 = milestones
        rs = _RealisticStripe()
        with rs:
            ok, msg = cancel_deal(deal, sample_user)
        assert ok is True
        assert 'no money was held' in msg
        assert 'Steps already paid stay paid' in msg
        assert rs.cancel_calls == []
        assert rs.capture_calls == []
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'cancelled'
        assert db.session.get(DealMilestone, m1.id).status == 'released'
        assert db.session.get(DealMilestone, m2.id).status == 'cancelled'
        cancel_note = Notification.query.filter_by(
            recipient_id=second_user.id, type='deal_cancelled').all()
        assert any('no money was held' in (n.body or '').lower()
                   for n in cancel_note)

    # -- reward + gig-style refusals ---------------------------------------

    def test_milestone_reward_rejected(
            self, app, client, sample_user, second_user, login_as):
        """No referral reward on milestone jobs — the form rejects
        it, and fund_deal refuses a milestone deal outright (one
        hold per step — there is no deal-level fund to attach a
        reward to)."""
        login_as(client, 'testuser@example.com')
        resp = self._post_milestone(client, referral_reward='50')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'referral or gig deal' in resp.data
        deal = _make_deal(
            sample_user, kind='milestone', price=100,
            referral_reward=50)
        for order, amount in enumerate((50, 50)):
            db.session.add(DealMilestone(
                deal_id=deal.id, title=f'Step {order + 1}',
                amount=amount, sort_order=order))
        db.session.commit()
        with pytest.raises(ValueError, match='referral reward'):
            fund_deal(deal, 'https://example.test/success',
                      'https://example.test/cancel')

    def test_milestone_gig_style_refused(
            self, app, sample_user, second_user):
        """mark_done / confirm_deal / release_deal_escrow refuse
        milestone jobs outright — a gig-style release must never
        pay out the whole hold."""
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        ok, _msg = mark_done(deal, second_user)
        assert ok is False
        ok, _msg = confirm_deal(deal, sample_user)
        assert ok is False
        ok, _msg = release_deal_escrow(deal, require_both=False)
        assert ok is False
        assert db.session.get(Deal, deal.id).status == 'active'
        # The gig-style calls changed nothing: step 1 still
        # awaits funding, step 2 still pending.
        assert db.session.get(
            DealMilestone, milestones[0].id).status == 'awaiting_funding'
        assert db.session.get(
            DealMilestone, milestones[1].id).status == 'pending'

    # -- retry --------------------------------------------------------------

    def test_milestone_retry_after_connect_ready(
            self, app, sample_user, second_user):
        """The provider confirms a step before finishing Connect
        onboarding: the payout waits (milestone stays awaiting
        confirmation). Once they finish setup, retry_deal_payouts
        releases that step — it does not wait for the 3-day
        deadline — capturing exactly $50 from the step's own PI."""
        _set_stripe_keys()
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1 = milestones[0]
        self._fund_step(app, deal, m1, pi='pi_rt_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        ok, _msg = confirm_milestone(deal, m1, sample_user)
        assert ok is False
        assert 'payout setup' in _msg
        assert db.session.get(
            DealMilestone, m1.id).status == 'awaiting_confirmation'
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        assert payout is not None
        assert payout.status == 'pending'
        assert 'payout setup' in (payout.failure_reason or '')
        # The provider finishes Connect onboarding.
        _connect_account(second_user)
        rs = _RealisticStripe()
        rs.add_pi('pi_rt_1', 5150)
        with rs:
            results = retry_deal_payouts(second_user.id)
        assert len(results) == 1
        assert results[0][0] == deal.id
        assert results[0][1] is True
        assert rs.capture_calls == [('pi_rt_1', 5000)]
        assert db.session.get(DealMilestone, m1.id).status == 'released'
        assert db.session.get(Deal, deal.id).status == 'active'

    # -- redesign: realistic Stripe, one hold per step -------------

    def test_milestone_second_capture_fails_loudly(
            self, app, sample_user, second_user):
        """The realistic mock enforces real Stripe: a PI captures
        ONCE. (a) Releasing an already-released step is refused
        by the engine WITHOUT any second capture call. (b) A step
        whose PI is already succeeded with a captured amount that
        does NOT match the step is refused LOUDLY — no transfer
        is attempted on the back of ensure_captured's
        succeeded-shortcut (the Phase 5 M1 failure mode: fake
        success, then a transfer against an empty charge
        balance). A succeeded PI whose amount_received DOES match
        the step heals instead — see
        test_milestone_capture_crash_heals_on_retry."""
        _set_stripe_keys()
        _connect_account(second_user)
        # (a) Duplicate release: step 1 paid, release it again.
        deal, milestones, _tr_id, rs1 = self._pay_step_1(
            app, sample_user, second_user)
        m1, m2 = milestones
        rs = _RealisticStripe()
        rs.add_pi('pi_ms_1', 5150)
        rs.set_pi_status('pi_ms_1', 'succeeded', captured_cents=5000)
        with rs:
            ok, msg = release_milestone_escrow(deal, m1)
        assert ok is False
        assert 'not waiting for confirmation' in msg
        assert rs.capture_calls == []
        assert rs.transfers == []
        # (b) Already-succeeded PI, captured amount != step amount.
        deal2, milestones2 = self._milestone_active(
            app, sample_user, second_user)
        n1 = milestones2[0]
        self._fund_step(app, deal2, n1, pi='pi_sc_1')
        assert mark_milestone_done(deal2, n1, second_user)[0] is True
        db.session.commit()
        rs2 = _RealisticStripe()
        rs2.add_pi('pi_sc_1', 5150)
        # The PI was captured outside this step's release for the
        # FULL authorized amount ($51.50) — not the $50 step — so
        # the money is not this step's and the guard must refuse.
        rs2.set_pi_status('pi_sc_1', 'succeeded', captured_cents=5150)
        with rs2:
            ok, msg = confirm_milestone(deal2, n1, sample_user)
        assert ok is False
        assert 'already captured' in msg
        # No transfer was attempted — the engine refused loudly
        # instead of pretending the capture worked.
        assert rs2.capture_calls == []
        assert rs2.transfers == []
        payout = DealPayout.query.filter_by(
            deal_id=deal2.id, milestone_id=n1.id).first()
        assert payout is not None
        assert payout.status == 'failed'
        assert 'already captured' in (payout.failure_reason or '')
        assert db.session.get(
            DealMilestone, n1.id).status == 'awaiting_confirmation'

    def _crash_step_transfer(self, deal, milestone, rs, pi_id,
                              capture_cents=5000, transfer_cents=4584):
        """Replay the release crash exactly (M1 window b): the
        capture + transfer land at Stripe, the DB commit never
        happens — so no payout row exists for the step. Must be
        called inside the mock's context. Returns the created
        transfer. Defaults are a $50 step (provider $45.84)."""
        stripe.PaymentIntent.capture(
            pi_id, amount_to_capture=capture_cents)
        return stripe.Transfer.create(
            amount=transfer_cents, currency='CAD',
            destination='acct_deal_test',
            source_transaction=pi_id,
            metadata={'deal_id': deal.id,
                      'payout_id': 'rolled-back-row-id',
                      'milestone_id': milestone.id},
            idempotency_key='deal-payout-rolled-back-row-id')

    def test_milestone_capture_crash_heals_on_retry(
            self, app, sample_user, second_user):
        """M1 (crash window a): the release crashes between the
        capture and the commit — the $50 capture lands at Stripe
        but the payout row records nothing. The retry must HEAL:
        the PI is succeeded with amount_received == the step
        amount, so the release proceeds to the transfer instead
        of hitting the loud guard forever. Exactly one capture
        (the outside one) and exactly one transfer."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_hc_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_hc_1', 5150)
        # The crash: the capture landed at Stripe (outside the
        # app), the DB commit never happened — captured_at is
        # unset and no payout row records the capture.
        rs.set_pi_status('pi_hc_1', 'succeeded', captured_cents=5000)
        with rs:
            ok, msg = confirm_milestone(deal, m1, sample_user)
        assert ok is True, msg
        # No second capture was attempted — the PI already
        # succeeded; the release went straight to the transfer.
        assert rs.capture_calls == []
        assert len(rs.transfers) == 1
        assert rs.transfers[0]['amount'] == 4584
        assert rs.transfers[0]['source'] == 'pi_hc_1'
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        assert payout is not None
        assert payout.captured_at is not None
        assert payout.status == 'processing'
        assert payout.stripe_transfer_id == rs.transfers[0]['id']
        assert db.session.get(
            DealMilestone, m1.id).status == 'released'
        # The transfer landing completes the payout, and a
        # further release attempt is a no-op, not a second
        # transfer.
        handle_transfer_event(
            'transfer.paid',
            SimpleNamespace(id=rs.transfers[0]['id']))
        db.session.commit()
        assert db.session.get(
            DealPayout, payout.id).status == 'completed'
        with rs:
            ok, msg = release_milestone_escrow(deal, m1)
        assert ok is False
        assert 'not waiting for confirmation' in msg
        assert len(rs.transfers) == 1

    def test_milestone_transfer_crash_reconciles_via_webhook(
            self, app, sample_user, second_user):
        """M1 (crash window b) + S2: the release crashes AFTER
        Transfer.create but BEFORE the commit — the transfer
        exists at Stripe, the payout row rolled back, and the
        transfer.paid webhook finds no payout. The retry alone
        cannot pay twice (Stripe's charge-balance check blocks a
        second transfer against the $2.41 remainder), and the
        webhook RECONCILES the orphan from the transfer's
        metadata (deal_id + milestone_id): the payout is
        recreated and marked paid, the step releases, the next
        step advances — and a later cancel must NOT refund the
        captured $50 (the provider already kept $45.84)."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_tc_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_tc_1', 5150)
        with rs:
            tr = self._crash_step_transfer(deal, m1, rs, 'pi_tc_1')
        assert DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).count() == 0
        # The retry comes first: the capture heals (amount
        # received == step amount) but the transfer is blocked —
        # the first transfer already drew the charge down to
        # $2.41 — so no second transfer is ever created.
        with rs:
            ok, msg = confirm_milestone(deal, m1, sample_user)
        assert ok is False
        assert 'Transfer failed' in msg
        assert len(rs.transfers) == 1
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        assert payout is not None
        assert payout.status == 'failed'
        # Then the transfer.paid webhook arrives for the unknown
        # transfer id — with the transfer's metadata attached,
        # as the real Stripe event carries it.
        with rs:
            reconciled = handle_transfer_event(
                'transfer.paid',
                SimpleNamespace(
                    id=tr.id, amount=4584,
                    metadata={'deal_id': deal.id,
                              'payout_id': 'rolled-back-row-id',
                              'milestone_id': m1.id}))
        db.session.commit()
        assert reconciled is not None
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        assert payout.status == 'completed'
        assert payout.stripe_transfer_id == tr.id
        assert payout.captured_at is not None
        assert payout.amount == Decimal('45.84')
        assert db.session.get(
            DealMilestone, m1.id).status == 'released'
        assert db.session.get(
            DealMilestone, m2.id).status == 'awaiting_funding'
        assert len(rs.transfers) == 1
        # A further release attempt is a no-op — still exactly
        # one transfer.
        with rs:
            ok, msg = release_milestone_escrow(deal, m1)
        assert ok is False
        assert 'not waiting for confirmation' in msg
        assert len(rs.transfers) == 1
        # And the poster cancelling now does NOT refund the
        # captured $50: step 1 already paid the provider.
        with rs:
            ok, msg = cancel_deal(deal, sample_user)
        db.session.commit()
        assert ok is True
        assert 'Steps already paid stay paid' in msg
        assert rs.refunds == []
        assert db.session.get(Deal, deal.id).status == 'cancelled'

    def test_cancel_refused_when_transfer_drew_on_step_hold(
            self, app, sample_user, second_user):
        """MUST (fix round 2): the release crashes AFTER
        Transfer.create but BEFORE the commit, and the poster
        cancels BEFORE transfer.paid arrives. The cancel must be
        REFUSED — the $50 capture already paid the provider
        $45.84 at Stripe, so refunding it would double-pay
        (poster $50 back + provider $45.84 kept = platform
        -$47.59). The deal stays awaiting confirmation with the
        step unpaid and no refund issued, and the late webhook
        then reconciles the orphan: the step releases, the
        provider keeps $45.84, the poster is NOT refunded."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_cr_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_cr_1', 5150)
        with rs:
            tr = self._crash_step_transfer(deal, m1, rs, 'pi_cr_1')
        assert DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).count() == 0
        # The poster cancels BEFORE the webhook arrives.
        with rs:
            ok, msg = cancel_deal(deal, sample_user)
        db.session.commit()
        assert ok is False, msg
        assert 'already in progress' in msg
        assert rs.refunds == []
        assert db.session.get(Deal, deal.id).status == 'active'
        assert db.session.get(
            DealMilestone, m1.id).status == 'awaiting_confirmation'
        assert db.session.get(
            DealMilestone, m1.id).payment_intent_id == 'pi_cr_1'
        # The late webhook arrives and reconciles the orphan.
        with rs:
            reconciled = handle_transfer_event(
                'transfer.paid',
                SimpleNamespace(
                    id=tr.id, amount=4584,
                    metadata={'deal_id': deal.id,
                              'payout_id': 'rolled-back-row-id',
                              'milestone_id': m1.id}))
        db.session.commit()
        assert reconciled is not None
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        assert payout.status == 'completed'
        assert payout.stripe_transfer_id == tr.id
        assert payout.amount == Decimal('45.84')
        assert db.session.get(
            DealMilestone, m1.id).status == 'released'
        # Exactly one transfer, zero refunds: the provider kept
        # $45.84, the poster got nothing back.
        assert len(rs.transfers) == 1
        assert rs.refunds == []
        # And cancelling NOW (step 1 paid, step 2 unfunded)
        # succeeds without refunding anything.
        with rs:
            ok, msg = cancel_deal(deal, sample_user)
        db.session.commit()
        assert ok is True
        assert 'Steps already paid stay paid' in msg
        assert rs.refunds == []

    def test_cancel_refunds_in_full_when_no_transfer_drew(
            self, app, sample_user, second_user):
        """Negative: a succeeded PI with NO transfer drawn on it
        still refunds in full — the guard must not block
        legitimate cancels. (Crash window (a): the capture
        landed, the transfer never did.)"""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_cn_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_cn_1', 5150)
        # The capture landed at Stripe; no transfer was ever
        # created for this charge.
        rs.set_pi_status('pi_cn_1', 'succeeded', captured_cents=5000)
        with rs:
            ok, msg = cancel_deal(deal, sample_user)
        db.session.commit()
        assert ok is True, msg
        assert len(rs.refunds) == 1
        assert rs.refunds[0]['payment_intent'] == 'pi_cn_1'
        assert rs.refunds[0]['amount'] == 5000
        assert db.session.get(Deal, deal.id).status == 'cancelled'

    def test_cancel_refused_when_stripe_unreachable_during_transfer_check(
            self, app, sample_user, second_user):
        """Fail closed: Stripe answers the PI status check but
        the transfer list is unreachable — the cancel is refused
        with 'could not verify', nothing is refunded, and the
        deal/step are untouched (a blocked legitimate refund is
        recoverable by retrying; a double-pay is not)."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_cd_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_cd_1', 5150)
        rs.set_pi_status('pi_cd_1', 'succeeded', captured_cents=5000)

        def list_down(*args, **kwargs):
            raise stripe.error.APIConnectionError('network down')

        with rs, patch('stripe.Transfer.list', side_effect=list_down):
            ok, msg = cancel_deal(deal, sample_user)
        db.session.commit()
        assert ok is False
        assert 'Could not verify' in msg
        assert rs.refunds == []
        assert db.session.get(Deal, deal.id).status == 'active'
        assert db.session.get(
            DealMilestone, m1.id).status == 'awaiting_confirmation'
        assert db.session.get(
            DealMilestone, m1.id).payment_intent_id == 'pi_cd_1'

    def test_orphan_transfer_does_not_overwrite_processing_payout(
            self, app, sample_user, second_user):
        """LOW: a payout already 'processing' under transfer A
        must not be re-matched by a spurious second transfer
        carrying copied metadata — the orphan matcher leaves it
        alone (its own transfer.paid completes it through the
        fast path)."""
        deal, milestones, tr1, rs1 = self._pay_step_1(
            app, sample_user, second_user)
        m1, m2 = milestones
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        assert payout.status == 'processing'
        assert payout.stripe_transfer_id == tr1
        # A spurious second transfer naming the same step.
        with rs1:
            result = handle_transfer_event(
                'transfer.paid',
                SimpleNamespace(
                    id='tr_spurious_9', amount=4584,
                    metadata={'deal_id': deal.id,
                              'payout_id': 'copied-row-id',
                              'milestone_id': m1.id}))
        db.session.commit()
        assert result is None
        payout = db.session.get(DealPayout, payout.id)
        assert payout.status == 'processing'
        assert payout.stripe_transfer_id == tr1

    def test_orphan_transfer_without_amount_does_not_match_step(
            self, app, sample_user, second_user):
        """LOW: an orphan transfer carrying the step's metadata
        but NO amount must not match 'anything' — it is left
        alone, the step stays awaiting confirmation, and no
        payout is marked paid."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_on_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_on_1', 5150)
        with rs:
            result = handle_transfer_event(
                'transfer.paid',
                SimpleNamespace(
                    id='tr_no_amount_9', amount=None,
                    metadata={'deal_id': deal.id,
                              'payout_id': 'rolled-back-row-id',
                              'milestone_id': m1.id}))
        db.session.commit()
        assert result is None
        assert db.session.get(
            DealMilestone, m1.id).status == 'awaiting_confirmation'
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        if payout is not None:
            # The matcher may create the row while looking, but
            # it must never mark it paid.
            assert payout.status == 'pending'
            assert payout.stripe_transfer_id is None

    def test_milestone_orphan_transfer_reconciles_via_retrieve(
            self, app, sample_user, second_user):
        """S2 (retrieve fallback): the transfer.paid webhook
        object carries no metadata — the reconciliation retrieves
        the transfer from Stripe and matches it the same way."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_tr_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_tr_1', 5150)
        with rs:
            tr = self._crash_step_transfer(deal, m1, rs, 'pi_tr_1')
            reconciled = handle_transfer_event(
                'transfer.paid', SimpleNamespace(id=tr.id))
        db.session.commit()
        assert reconciled is not None
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        assert payout is not None
        assert payout.status == 'completed'
        assert payout.stripe_transfer_id == tr.id
        assert db.session.get(
            DealMilestone, m1.id).status == 'released'

    def test_milestone_orphan_transfer_unmatched_is_logged(
            self, app, sample_user, second_user):
        """S2: a transfer.paid for a transfer id the app never
        recorded, whose metadata names NO deal/step it knows, is
        NOT silently dropped: it is logged (warning) and returns
        None, so the space/tip handlers still get their turn.
        The log is captured with a handler owned by this test:
        pytest's caplog capture goes missing when the audit27/28
        files run first — their migration checks execute
        migrations/env.py, whose fileConfig() disables all
        already-created loggers (disable_existing_loggers
        defaults True), so the utils.payments logger is
        disabled=True by the time this test runs and neither
        caplog nor a plain handler sees anything. The test
        re-enables its logger (restored afterwards) instead of
        relying on global capture state."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_un_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_un_1', 5150)
        messages = []

        class _ListHandler(logging.Handler):
            def emit(self, record):
                messages.append(record.getMessage())

        handler = _ListHandler()
        handler.setLevel(logging.WARNING)
        payments_logger = logging.getLogger('utils.payments')
        old_level = payments_logger.level
        old_disabled = payments_logger.disabled
        old_disable = logging.getLogger().manager.disable
        payments_logger.addHandler(handler)
        payments_logger.setLevel(logging.WARNING)
        payments_logger.disabled = False
        logging.disable(logging.NOTSET)
        try:
            with rs:
                result = handle_transfer_event(
                    'transfer.paid',
                    SimpleNamespace(
                        id='tr_unknown_1', amount=4584,
                        metadata={'deal_id': 'no-such-deal',
                                  'milestone_id': 'no-such-step'}))
        finally:
            payments_logger.removeHandler(handler)
            payments_logger.setLevel(old_level)
            payments_logger.disabled = old_disabled
            logging.disable(old_disable)
        assert result is None
        assert any('tr_unknown_1' in m for m in messages), messages
        # Nothing was reconciled: no payout, step still waiting.
        assert DealPayout.query.filter_by(
            deal_id=deal.id).count() == 0
        assert db.session.get(
            DealMilestone, m1.id).status == 'awaiting_confirmation'

    def test_milestone_release_race_threaded(
            self, app, sample_user, second_user):
        """S3: two concurrent releases of the same step (a confirm
        racing the sweep) — exactly ONE transfer is created and
        the payout ends completed (not failed): the loser sees
        the winner's processing payout under the row lock instead
        of overwriting it with a failed one."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_rc_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        deal_id, m1_id = deal.id, m1.id
        rs = _RealisticStripe()
        rs.add_pi('pi_rc_1', 5150)
        loaded = threading.Barrier(2)
        results = {}

        def racer(key):
            from models.deal import Deal
            from models.deal_milestone import DealMilestone
            try:
                with app.app_context():
                    d = db.session.get(Deal, deal_id)
                    m = db.session.get(DealMilestone, m1_id)
                    # Detach the stale objects and drop this
                    # thread's session (releasing its SQLite read
                    # lock) so the other thread's commit is never
                    # blocked behind it; the objects are
                    # re-attached below, still stale — same
                    # pattern as the join-cap race test.
                    db.session.expunge(d)
                    db.session.expunge(m)
                    db.session.remove()
                    loaded.wait(timeout=10)
                    db.session.add(d)
                    db.session.add(m)
                    ok, msg = release_milestone_escrow(d, m)
                    if ok:
                        db.session.commit()
                        results[key] = ('released', msg)
                    else:
                        db.session.rollback()
                        results[key] = ('refused', msg)
            except Exception as exc:  # noqa: BLE001 — record it
                results[key] = ('error', repr(exc))

        with rs:
            t1 = threading.Thread(target=racer, args=('A',))
            t2 = threading.Thread(target=racer, args=('B',))
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)
        assert not t1.is_alive() and not t2.is_alive()
        assert all(v[0] in ('released', 'refused')
                   for v in results.values()), results
        assert len(rs.transfers) == 1
        assert rs.transfers[0]['amount'] == 4584
        assert rs.capture_count('pi_rc_1') == 1
        db.session.expire_all()
        payout = DealPayout.query.filter_by(
            deal_id=deal_id, milestone_id=m1_id).first()
        assert payout is not None
        assert payout.status in ('processing', 'completed')
        # Deliver transfer.paid: the payout completes (not failed).
        handle_transfer_event(
            'transfer.paid',
            SimpleNamespace(id=rs.transfers[0]['id']))
        db.session.commit()
        assert db.session.get(
            DealPayout, payout.id).status == 'completed'
        assert db.session.get(
            DealMilestone, m1_id).status == 'released'

    def test_milestone_secured_rejects_crossed_and_wrong_amount_pi(
            self, app, sample_user, second_user):
        """LOW: mark_milestone_secured verifies the PI before
        recording it — a crossed PI (step 1's already-captured
        hold offered for step 2) and a wrong-amount PI ($99.99
        for a $50 step) are both refused, the authorization is
        cancelled where possible, and the step stays awaiting
        funding with no PI recorded. A correctly-funded step
        still secures afterwards."""
        _set_stripe_keys()
        _connect_account(second_user)
        # Pay step 1 normally, so its PI is succeeded.
        deal, milestones, _tr, _rs1 = self._pay_step_1(
            app, sample_user, second_user)
        m1, m2 = milestones
        # Crossed: step 2's webhook carries step 1's PI.
        rs = _RealisticStripe()
        rs.add_pi('pi_ms_1', 5150)
        rs.set_pi_status('pi_ms_1', 'succeeded', captured_cents=5000)
        with rs:
            ok = mark_milestone_secured(deal, m2, 'pi_ms_1')
        assert ok is False
        m2r = db.session.get(DealMilestone, m2.id)
        assert m2r.status == 'awaiting_funding'
        assert m2r.payment_intent_id is None
        # A succeeded PI cannot be cancelled — no cancel call,
        # and no orphan recorded for money that already paid
        # step 1.
        assert rs.cancel_calls == []
        assert db.session.get(
            Deal, deal.id).orphaned_payment_intent is None
        # Wrong amount: a $99.99 hold for a $50 step.
        rs2 = _RealisticStripe()
        rs2.add_pi('pi_wrong_amt', 9999)
        with rs2:
            ok = mark_milestone_secured(deal, m2, 'pi_wrong_amt')
        assert ok is False
        assert rs2.cancel_calls == ['pi_wrong_amt']
        m2r = db.session.get(DealMilestone, m2.id)
        assert m2r.status == 'awaiting_funding'
        assert m2r.payment_intent_id is None
        # The step still funds normally with a correct hold.
        self._fund_step(app, deal, m2, pi='pi_ms_2')
        assert db.session.get(
            DealMilestone, m2.id).status == 'pending'
        assert db.session.get(
            DealMilestone, m2.id).payment_intent_id == 'pi_ms_2'

    def test_milestone_hold_expires_before_mark_done(
            self, app, sample_user, second_user):
        """A step's hold expires BEFORE the provider marks it done:
        the mark is refused, the step returns to awaiting_funding
        with its dead PI cleared, the deal is NOT cancelled, both
        sides are told to fund again — and the step can then be
        funded again (new hold) and proceeds normally."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_ex_1')
        rs = _RealisticStripe()
        rs.add_pi('pi_ex_1', 5150)
        rs.expire_pi('pi_ex_1')
        with rs:
            ok, msg = mark_milestone_done(deal, m1, second_user)
        assert ok is False
        assert 'expired' in msg
        db.session.commit()
        m1 = db.session.get(DealMilestone, m1.id)
        assert m1.status == 'awaiting_funding'
        assert m1.payment_intent_id is None
        assert m1.auto_release_at is None
        assert db.session.get(Deal, deal.id).status == 'active'
        poster_note = Notification.query.filter_by(
            recipient_id=sample_user.id, type='deal_funded').all()
        assert any('Fund step 1 again' in (n.title or '')
                   for n in poster_note)
        provider_note = Notification.query.filter_by(
            recipient_id=second_user.id, type='deal_funded').all()
        assert any('needs funding again' in (n.title or '')
                   for n in provider_note)
        # Re-fund with a fresh hold and proceed normally.
        self._fund_step(app, deal, m1, pi='pi_ex_1b')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        rs2 = _RealisticStripe()
        rs2.add_pi('pi_ex_1b', 5150)
        with rs2:
            ok, _msg = confirm_milestone(deal, m1, sample_user)
        assert ok is True
        assert rs2.capture_calls == [('pi_ex_1b', 5000)]
        assert db.session.get(
            DealMilestone, m1.id).status == 'released'

    def test_milestone_capture_fails_at_release(
            self, app, sample_user, second_user):
        """A step's hold expires AFTER the provider marks it done:
        the confirm/sweep capture fails, the step returns to
        awaiting_funding with its dead PI cleared, the deal is NOT
        cancelled — and the step can then be funded again (new
        hold) and proceeds normally."""
        _set_stripe_keys()
        _connect_account(second_user)
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        self._fund_step(app, deal, m1, pi='pi_cf_1')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        db.session.commit()
        rs = _RealisticStripe()
        rs.add_pi('pi_cf_1', 5150)
        rs.expire_pi('pi_cf_1')
        with rs:
            ok, msg = confirm_milestone(deal, m1, sample_user)
        assert ok is False
        assert 'expired' in msg
        assert rs.capture_calls == []
        assert rs.transfers == []
        db.session.commit()
        m1 = db.session.get(DealMilestone, m1.id)
        assert m1.status == 'awaiting_funding'
        assert m1.payment_intent_id is None
        assert db.session.get(Deal, deal.id).status == 'active'
        payout = DealPayout.query.filter_by(
            deal_id=deal.id, milestone_id=m1.id).first()
        assert payout is not None
        assert payout.status == 'failed'
        # Re-fund with a fresh hold and proceed normally.
        self._fund_step(app, deal, m1, pi='pi_cf_1b')
        assert mark_milestone_done(deal, m1, second_user)[0] is True
        rs2 = _RealisticStripe()
        rs2.add_pi('pi_cf_1b', 5150)
        with rs2:
            ok, _msg = confirm_milestone(deal, m1, sample_user)
        assert ok is True
        assert rs2.capture_calls == [('pi_cf_1b', 5000)]
        assert db.session.get(
            DealMilestone, m1.id).status == 'released'

    def test_milestone_fund_step_route(
            self, app, client, sample_user, second_user, login_as):
        """GET /deals/milestones/<id>/fund: only the poster can
        fund, only the current step while it awaits funding, and
        a funded step never holds twice. Stripe disabled flashes
        the step wording."""
        _set_stripe_keys()
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        # The provider cannot fund the poster's step.
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/milestones/{m1.id}/fund')
        assert resp.status_code == 302
        assert db.session.get(
            DealMilestone, m1.id).payment_intent_id is None
        # Step 2 is not current: the poster cannot fund it early.
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/milestones/{m2.id}/fund')
        assert resp.status_code == 302
        assert db.session.get(
            DealMilestone, m2.id).payment_intent_id is None
        # Stripe disabled: no Checkout, step wording.
        app.config['STRIPE_ENABLED'] = False
        try:
            resp = client.get(
                f'/deals/milestones/{m1.id}/fund',
                follow_redirects=True)
            assert resp.status_code == 200
            assert ('Payments are currently unavailable — this step '
                    'cannot be secured right now.').encode() in resp.data
        finally:
            app.config['STRIPE_ENABLED'] = True
        # The poster funds step 1 through the route.
        session = SimpleNamespace(url='https://checkout.stripe.test/fsr')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = client.get(f'/deals/milestones/{m1.id}/fund')
        assert resp.status_code == 302
        assert resp.location == 'https://checkout.stripe.test/fsr'
        assert create.call_args.kwargs['metadata'] == {
            'deal_id': deal.id, 'milestone_id': m1.id}
        # The webhook secures the step; funding it again is then
        # refused (the step is funded, not awaiting funding).
        resp = self._deal_webhook(
            client, deal.id, pi='pi_fsr_1', milestone_id=m1.id)
        assert resp.status_code == 200
        assert db.session.get(
            DealMilestone, m1.id).status == 'pending'
        resp = client.get(f'/deals/milestones/{m1.id}/fund')
        assert resp.status_code == 302
        assert db.session.get(
            DealMilestone, m1.id).payment_intent_id == 'pi_fsr_1'

    def test_milestone_webhook_secures_step(
            self, app, client, sample_user, second_user, login_as):
        """The webhook routes a step Checkout (milestone_id in the
        metadata) to the step, not the deal: the step becomes
        funded with its own PI, the deal carries no deal-level PI.
        A redelivery is a no-op. A late checkout (deal cancelled
        first) has its authorization cancelled; an unknown
        milestone id does the same."""
        _set_stripe_keys()
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        # Secure step 1 through the webhook.
        resp = self._deal_webhook(
            client, deal.id, pi='pi_wh_1', milestone_id=m1.id)
        assert resp.status_code == 200
        m1 = db.session.get(DealMilestone, m1.id)
        assert m1.status == 'pending'
        assert m1.payment_intent_id == 'pi_wh_1'
        assert db.session.get(Deal, deal.id).stripe_payment_intent is None
        assert db.session.get(Deal, deal.id).payment_status == 'unsecured'
        # Redelivery: no-op, same PI.
        resp = self._deal_webhook(
            client, deal.id, pi='pi_wh_1', milestone_id=m1.id)
        assert resp.status_code == 200
        assert db.session.get(
            DealMilestone, m1.id).payment_intent_id == 'pi_wh_1'
        # A deal-level Checkout (no milestone_id) for a milestone
        # deal is invalid: the authorization is cancelled, the
        # deal is NOT secured.
        rs = _RealisticStripe()
        rs.add_pi('pi_wh_deal', 10000)
        with rs:
            resp = self._deal_webhook(client, deal.id, pi='pi_wh_deal')
        assert resp.status_code == 200
        assert rs.cancel_calls == ['pi_wh_deal']
        assert db.session.get(Deal, deal.id).payment_status == 'unsecured'
        assert db.session.get(Deal, deal.id).stripe_payment_intent is None
        # A late checkout (deal cancelled first) is cancelled too.
        # The cancel releases step 1's hold first.
        rs_cancel = _RealisticStripe()
        rs_cancel.add_pi('pi_wh_1', 5150)
        with rs_cancel:
            ok, _msg = cancel_deal(
                db.session.get(Deal, deal.id), sample_user)
        assert ok is True
        assert rs_cancel.cancel_calls == ['pi_wh_1']
        db.session.commit()
        rs2 = _RealisticStripe()
        rs2.add_pi('pi_wh_late', 5150)
        with rs2:
            resp = self._deal_webhook(
                client, deal.id, pi='pi_wh_late', milestone_id=m2.id)
        assert resp.status_code == 200
        assert rs2.cancel_calls == ['pi_wh_late']
        # An unknown milestone id: cancelled, still 200.
        rs3 = _RealisticStripe()
        rs3.add_pi('pi_wh_unknown', 5150)
        with rs3:
            resp = self._deal_webhook(
                client, deal.id, pi='pi_wh_unknown',
                milestone_id='no-such-milestone')
        assert resp.status_code == 200
        assert rs3.cancel_calls == ['pi_wh_unknown']

    def test_milestone_fund_step_requires_current(
            self, app, sample_user, second_user):
        """Engine guards: funding a future step is refused, and
        funding an already-funded step is refused."""
        deal, milestones = self._milestone_active(
            app, sample_user, second_user)
        m1, m2 = milestones
        with pytest.raises(ValueError, match='order'):
            fund_milestone_step(
                deal, m2, 'https://example.test/success',
                'https://example.test/cancel')
        self._fund_step(app, deal, m1, pi='pi_fc_1')
        with pytest.raises(ValueError, match='already funded'):
            fund_milestone_step(
                deal, m1, 'https://example.test/success',
                'https://example.test/cancel')

    def test_milestone_deal_level_fund_refused(
            self, app, client, sample_user, second_user, login_as):
        """The deal-level fund route refuses milestone jobs (no
        full-price hold exists any more) and fund_deal refuses
        them too — the poster funds steps from the detail page."""
        deal = self._milestone_posted(
            app, client, sample_user, login_as)
        login_as(client, 'testuser@example.com')
        resp = client.get(
            f'/deals/{deal.id}/fund', follow_redirects=True)
        assert resp.status_code == 200
        assert b'one step at a time' in resp.data
        assert db.session.get(Deal, deal.id).payment_status == 'unsecured'
        with pytest.raises(ValueError, match='one step at a time'):
            fund_deal(deal, 'https://example.test/success',
                      'https://example.test/cancel')


# ---------------------------------------------------------------------------
# Phase 5 audit follow-ups — P-D (milestone posting disabled)
# ---------------------------------------------------------------------------

class TestPhase5PostingDisabled:
    """P-D: milestone posting is DISABLED in app code until the
    money-movement redesign lands — these tests run WITHOUT the
    Phase 5 enable-fixture, so they see the flag as the app
    ships it (off)."""

    def _post_milestone(self, client, price='100',
                        steps=(('Design the kitchen', '50'),
                               ('Build the cabinets', '50'))):
        data = {
            'kind': 'milestone', 'category': 'home_services',
            'title': 'Renovate my kitchen cabinets',
            'description': 'Design and build new kitchen cabinets in Laval, two steps.',
            'price': price, 'currency': 'CAD',
            'location': 'Laval, QC', 'attestation': 'y',
        }
        for i, (title, amount) in enumerate(steps, start=1):
            data[f'milestone_title_{i}'] = title
            data[f'milestone_amount_{i}'] = amount
        return client.post('/deals/post', data=data)

    def test_milestone_posting_refused_while_disabled(
            self, app, client, sample_user, login_as, monkeypatch):
        """With the flag off the form no longer offers 'milestone'
        as a kind, a forged POST naming it is refused by the
        route, and ?kind=milestone does not preselect it — while
        ?kind=gig still preselects fine. (The flag defaults ON
        since the redesign passed re-audit; this test turns it
        off to prove the kill-switch still works.)"""
        import utils.deals as deal_engine
        monkeypatch.setattr(
            deal_engine, 'MILESTONE_POSTING_ENABLED', False)
        from blueprints.deals.forms import DealForm
        with app.test_request_context():
            form = DealForm()
            assert 'milestone' not in [
                k for k, _label in form.kind.choices]
            assert 'gig' in [k for k, _label in form.kind.choices]
        resp = client.get('/deals/post')
        assert resp.status_code == 200
        assert b'value="milestone"' not in resp.data
        resp = client.get('/deals/post?kind=milestone')
        assert resp.status_code == 200
        assert b'<option selected value="milestone">' not in resp.data
        assert b'<option selected value="gig">' not in resp.data
        resp = client.get('/deals/post?kind=gig')
        assert resp.status_code == 200
        assert b'<option selected value="gig">' in resp.data
        login_as(client, 'testuser@example.com')
        resp = self._post_milestone(client)
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'paused' in resp.data

    def test_milestone_posting_works_with_flag_on(
            self, app, client, sample_user, login_as, monkeypatch):
        """The same POST succeeds when the flag is enabled
        (test-only override) — the gate is the flag, not the
        milestone flow itself."""
        import utils.deals as deal_engine
        monkeypatch.setattr(
            deal_engine, 'MILESTONE_POSTING_ENABLED', True)
        login_as(client, 'testuser@example.com')
        resp = self._post_milestone(client)
        assert resp.status_code == 302
        assert Deal.query.count() == 1
        assert Deal.query.first().kind == 'milestone'


class TestPhase6Event:
    def _make_user(self, email, full_name):
        """A plain user (no profile needed to join an event)."""
        from werkzeug.security import generate_password_hash
        from models.user import User
        user = User(
            email=email, full_name=full_name,
            password_hash=generate_password_hash('Pass123!'),
            role='user', is_active=True, email_verified=True)
        db.session.add(user)
        db.session.commit()
        db.session.refresh(user)
        return user

    def _post_event(self, client, price='50', max_participants='',
                    event_date='2030-06-15', event_time='18:00',
                    category='electronics', location='Laval, QC',
                    reward=''):
        data = {
            'kind': 'event', 'category': category,
            'title': 'Summer coding workshop in Laval',
            'description': 'A hands-on afternoon workshop on building your first web app.',
            'price': price, 'currency': 'CAD',
            'location': location, 'attestation': 'y',
        }
        if max_participants != '':
            data['max_participants'] = max_participants
        if event_date != '':
            data['event_date'] = event_date
        if event_time != '':
            data['event_time'] = event_time
        if reward:
            data['referral_reward'] = reward
        return client.post('/deals/post', data=data)

    def _event_held(self, app, client, sample_user, login_as,
                    price='50', max_participants='',
                    event_date='2030-06-15', event_time='18:00'):
        """A posted event: held, unsecured, listed at once."""
        before = {d.id for d in Deal.query.all()}
        login_as(client, 'testuser@example.com')
        resp = self._post_event(
            client, price=price, max_participants=max_participants,
            event_date=event_date, event_time=event_time)
        assert resp.status_code == 302, resp.data
        deal = next(
            d for d in Deal.query.all() if d.id not in before)
        assert deal.kind == 'event'
        assert deal.status == 'held'
        assert deal.payment_status == 'unsecured'
        assert deal.payer_is_poster is False
        return deal

    def _deal_webhook(self, client, deal_id, pi='pi_ev_test',
                      contribution_id=None, buyer_id=None):
        """Deliver a checkout.session.completed event for a deal
        Checkout session, optionally for one event ticket."""
        metadata = {'deal_id': deal_id}
        if contribution_id:
            metadata['contribution_id'] = contribution_id
        if buyer_id:
            metadata['buyer_id'] = buyer_id
        event = {
            'id': f'evt_{uuid.uuid4().hex[:8]}',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': f'cs_{uuid.uuid4().hex[:8]}',
                'payment_intent': pi,
                'metadata': metadata,
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            return client.post(
                '/bounties/stripe-webhook', data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'})

    def _join_and_fund(self, client, deal, email, login_as, pi):
        """One attendee joins and funds their ticket through the
        routes with a mocked Checkout + webhook. Returns the held
        DealContribution. Asserts the Checkout total is ticket +
        3% ($50 -> $51.50) and the metadata names the ticket."""
        login_as(client, email)
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302, resp.data
        assert '/contributions/' in resp.location
        contribution_id = resp.location.rsplit(
            '/contributions/', 1)[1].rsplit('/fund', 1)[0]
        contribution = db.session.get(
            DealContribution, contribution_id)
        assert contribution is not None
        assert contribution.status == 'pending'
        assert contribution.amount == Decimal('50')
        session = SimpleNamespace(url='https://checkout.stripe.test/ev')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = client.get(
                f'/deals/contributions/{contribution.id}/fund')
        assert resp.status_code == 302
        assert resp.location == 'https://checkout.stripe.test/ev'
        kwargs = create.call_args.kwargs
        assert kwargs['payment_intent_data'] == {'capture_method': 'manual'}
        # $50 ticket + 3% fee = $51.50 charged at Checkout.
        assert kwargs['line_items'][0]['price_data']['unit_amount'] == 5150
        assert kwargs['metadata']['deal_id'] == deal.id
        assert kwargs['metadata']['contribution_id'] == contribution.id
        assert contribution.id in kwargs['idempotency_key']
        assert contribution.transaction_fee == Decimal('1.50')
        # The webhook lands: the ticket is held.
        resp = self._deal_webhook(
            client, deal.id, pi=pi, contribution_id=contribution.id,
            buyer_id=contribution.contributor_id)
        assert resp.status_code == 200
        contribution = db.session.get(DealContribution, contribution.id)
        assert contribution.status == 'held'
        assert contribution.stripe_payment_intent == pi
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert deal.payment_status == 'secured'
        return contribution

    def _two_paid(self, app, client, sample_user, second_user,
                  third_user, login_as):
        """An event with two paid-in attendees (cap 2). Returns
        (deal, [ticket x2])."""
        _set_stripe_keys()
        _connect_account(sample_user)  # the organizer is the payee
        deal = self._event_held(
            app, client, sample_user, login_as, max_participants='2')
        contributions = [
            self._join_and_fund(
                client, deal, 'second@example.com', login_as, 'pi_ev_1'),
            self._join_and_fund(
                client, deal, 'third@example.com', login_as, 'pi_ev_2'),
        ]
        return deal, contributions

    def _mark_happened(self, client, deal):
        """The organizer marks the event happened via the route."""
        resp = client.post(f'/deals/{deal.id}/mark-happened')
        assert resp.status_code == 302, resp.data
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'awaiting_confirmation'
        assert deal.auto_release_at is not None
        return deal

    def _sweep_release(self, transfer_ids):
        """Run the auto-release sweep with the deadline already
        past, capturing the mocked transfers in order."""
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers(*transfer_ids):
            released = auto_release_sweep()
        return released

    # -- floor + posting ------------------------------------------------

    def test_event_floor_model(self, app, sample_user):
        """$5 is the event floor — $4.99/$4 raise, $5 passes,
        $0 and None raise (a $0 ticket is meaningless), and the
        kwarg-order bypass is closed (price before kind)."""
        from models.deal import MIN_EVENT_PRICE_CAD
        assert MIN_EVENT_PRICE_CAD == 5
        with pytest.raises(ValueError):
            Deal(kind='event', poster_id=sample_user.id, price=4,
                 title='Cheap event here', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='event', poster_id=sample_user.id,
                 price=Decimal('4.99'),
                 title='Cheap event here', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='event', poster_id=sample_user.id, price=0,
                 title='Free event here', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='event', poster_id=sample_user.id, price=None,
                 title='Priceless event', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(price=4, kind='event', poster_id=sample_user.id,
                 title='Cheap event here', description='y' * 30)
        ok = Deal(kind='event', poster_id=sample_user.id, price=5,
                  title='Five dollar event', description='y' * 30)
        db.session.add(ok)
        db.session.commit()

    def test_event_floor_at_form(
            self, app, client, sample_user, login_as):
        """The form rejects a $4 ticket, a $0 ticket and a missing
        price; $5 posts."""
        login_as(client, 'testuser@example.com')
        for price in ('4', '0', ''):
            resp = self._post_event(client, price=price)
            assert resp.status_code == 200
            assert Deal.query.count() == 0
            assert b'at least $5' in resp.data
        resp = self._post_event(client, price='5')
        assert resp.status_code == 302
        assert Deal.query.count() == 1

    def test_event_without_date_rejected(
            self, app, client, sample_user, login_as):
        """An event without a date is refused at the form (and by
        the route's defense-in-depth check): no row is created."""
        login_as(client, 'testuser@example.com')
        resp = self._post_event(client, event_date='')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'needs a date' in resp.data

    def test_event_post_stores_fields_board_and_detail(
            self, app, client, sample_user, second_user, login_as):
        """Posting stores the ticket price, the cap, the date/time
        and the place; the event lists at once on the board (kind
        filter finds it, date + 0/2 attendees shown) and the detail
        shows the date/time/place, the per-ticket price, the
        protection explainer and a Join button for a non-organizer
        — but no Mark event happened button with nobody paid in."""
        deal = self._event_held(
            app, client, sample_user, login_as, max_participants='2')
        assert deal.price == Decimal('50')
        assert deal.max_participants == 2
        assert deal.location == 'Laval, QC'
        assert deal.category == 'electronics'
        assert deal.event_date is not None
        assert '2030-06-15' in str(deal.event_date)
        resp = client.get('/deals/?kind=event')
        assert resp.status_code == 200
        assert b'Summer coding workshop' in resp.data
        assert b'Attendees: 0 / 2' in resp.data
        assert b'per ticket' in resp.data
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'per ticket' in resp.data
        assert b'Laval, QC' in resp.data
        assert b'Join this event' in resp.data
        assert b'Mark event happened' not in resp.data
        assert b'until the organizer marks the event as happened' in resp.data

    # -- join rules ------------------------------------------------------

    def test_event_join_rules(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """The organizer cannot join their own event; one ticket
        per attendee; a deactivated user is refused; take /
        mark-done / confirm refuse events outright."""
        _set_stripe_keys()
        deal = self._event_held(
            app, client, sample_user, login_as, max_participants='2')
        # The organizer cannot join.
        login_as(client, 'testuser@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 0
        # One ticket per attendee.
        self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_ev_1')
        login_as(client, 'second@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 1
        # A deactivated user is refused.
        fourth = self._make_user('fourth@example.com', 'Fourth User')
        fourth.is_active = False
        db.session.commit()
        login_as(client, 'fourth@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 1
        # take / mark-done / confirm refuse events outright.
        ok, _msg = take_deal(deal, second_user)
        assert ok is False
        ok, _msg = mark_done(deal, sample_user)
        assert ok is False
        ok, _msg = confirm_deal(deal, second_user)
        assert ok is False

    def test_event_reward_rejected(
            self, app, client, sample_user, login_as):
        """No referral reward on events: the form refuses it and
        fund_deal raises as the backstop (same pattern as sale)."""
        login_as(client, 'testuser@example.com')
        resp = self._post_event(client, reward='10')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        _set_stripe_keys()
        deal = _make_deal(sample_user, kind='event', price=50,
                          referral_reward=10)
        with pytest.raises(ValueError):
            fund_deal(deal, 'https://paid2match.work/ok',
                      'https://paid2match.work/cancel')

    def test_event_mark_happened_gates(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """Mark happened is organizer-only, needs at least one held
        ticket, and is refused before the event date/time passes
        (the booking gate)."""
        _set_stripe_keys()
        _connect_account(sample_user)
        deal = self._event_held(
            app, client, sample_user, login_as, max_participants='2')
        # No held tickets yet — refused.
        login_as(client, 'testuser@example.com')
        ok, _msg = mark_event_happened(deal, sample_user)
        assert ok is False
        # One paid ticket, but the event is still in the future.
        self._join_and_fund(
            client, deal, 'second@example.com', login_as, 'pi_ev_1')
        login_as(client, 'testuser@example.com')
        ok, _msg = mark_event_happened(deal, sample_user)
        assert ok is False
        assert db.session.get(Deal, deal.id).status == 'active'
        # A participant cannot mark it happened either.
        ok, _msg = mark_event_happened(deal, second_user)
        assert ok is False
        # The route refuses it too (before the date).
        resp = client.post(f'/deals/{deal.id}/mark-happened')
        assert resp.status_code == 302
        assert db.session.get(Deal, deal.id).status == 'active'
        # Move the event to the past: the organizer can mark it.
        deal.event_date = _past_booking_datetime()
        db.session.commit()
        deal = self._mark_happened(client, deal)
        assert deal.seller_confirmed is True

    # -- full lifecycle ---------------------------------------------------

    def test_event_lifecycle_end_to_end(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """Organizer posts ($50 ticket, max 2) -> 2 attendees join
        + fund (each ticket its own hold, $51.50 Checkout) -> a
        third join is refused at the cap -> organizer marks
        happened before the event date: refused -> move the date
        to the past, mark happened -> 48h sweep releases both ->
        organizer gets 2 x $45.84, platform 2 x $2.41, event
        completed. The per-ticket numbers are exact to the cent:
        $50 ticket, Stripe fee $1.75 on the $50 base, base $48.25."""
        deal, contributions = self._two_paid(
            app, client, sample_user, second_user, third_user, login_as)
        assert deal.status == 'active'
        assert len(contributions) == 2
        assert all(c.status == 'held' for c in contributions)
        assert all(c.stripe_payment_intent is not None
                   for c in contributions)
        assert len({c.stripe_payment_intent
                    for c in contributions}) == 2
        # A third attendee is refused at the cap.
        fourth = self._make_user('fourth@example.com', 'Fourth User')
        login_as(client, 'fourth@example.com')
        resp = client.post(f'/deals/{deal.id}/join')
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 2
        # Mark happened before the event date: refused.
        login_as(client, 'testuser@example.com')
        ok, _msg = mark_event_happened(deal, sample_user)
        assert ok is False
        assert db.session.get(Deal, deal.id).status == 'active'
        # The detail shows the attendees (first names only) and
        # the Mark event happened button for the organizer — once
        # the date has passed.
        deal.event_date = _past_booking_datetime()
        db.session.commit()
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'Mark event happened' in resp.data
        assert b'Second' in resp.data
        assert b'Third' in resp.data
        assert b'second@example.com' not in resp.data
        deal = self._mark_happened(client, deal)
        assert deal.seller_confirmed is True
        # The sweep does nothing before the deadline.
        assert auto_release_sweep() == []
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_ev_1', 'tr_ev_2'])
        assert deal.id in released
        payouts = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').order_by(
            DealPayout.created_at).all()
        assert len(payouts) == 2
        assert sum(p.amount for p in payouts) == Decimal('91.68')
        assert sum(p.platform_fee for p in payouts) == Decimal('4.82')
        for payout, contribution in zip(payouts, contributions):
            assert payout.recipient_id == sample_user.id
            assert payout.amount == Decimal('45.84')
            assert payout.platform_fee == Decimal('2.41')
            assert payout.gross_amount == Decimal('50')
            assert payout.contribution_id == contribution.id
            assert payout.status == 'processing'
        # Each transfer landing completes its payout; the event
        # completes only once the last one lands.
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_ev_1'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_ev_2'))
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'
        assert all(c.status == 'released' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())

    # -- disputes ----------------------------------------------------------

    def test_event_dispute_upheld_refunds_only_raiser(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """One attendee disputes in the window: their ticket is
        frozen while the other still releases after 48h. Upheld
        refunds exactly their ticket + fee ($51.50) and nobody
        else's."""
        deal, contributions = self._two_paid(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal.event_date = _past_booking_datetime()
        db.session.commit()
        deal = self._mark_happened(client, deal)
        # Second disputes their own ticket.
        dispute, error = open_dispute(
            deal, second_user,
            'The workshop never happened — the room was locked and nobody showed up.')
        assert error is None
        assert dispute is not None
        assert dispute.contribution_id == contributions[0].id
        # The deal itself does NOT go disputed — the other keeps
        # their clock.
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        # A second dispute on the same ticket is refused.
        dispute2, error2 = open_dispute(
            deal, second_user, 'Still nothing happened here either.')
        assert dispute2 is None
        assert error2 is not None
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_ev_2'])
        assert deal.id in released
        payouts = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').all()
        assert len(payouts) == 1
        assert payouts[0].contribution_id == contributions[1].id
        assert db.session.get(
            DealContribution, contributions[0].id).status == 'held'
        # Upheld: the raiser gets exactly $51.50 back.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.Refund.create',
                   return_value=SimpleNamespace(id='re_ev_1')) as refund, \
             _mock_transfer_list_empty():
            ok, _msg = resolve_dispute(
                dispute, sample_admin, 'upheld', 'No proof the event happened.')
        assert ok is True
        assert refund.called
        assert refund.call_args.kwargs['amount'] == 5150
        assert db.session.get(
            DealContribution, contributions[0].id).status == 'refunded'
        # The other still completes once their transfer lands.
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_ev_2'))
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'

    def test_event_dispute_dismissed_releases_with_rest(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """A dismissed dispute restores the ticket to the release
        path: it releases with the rest at the deadline."""
        deal, contributions = self._two_paid(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal.event_date = _past_booking_datetime()
        db.session.commit()
        deal = self._mark_happened(client, deal)
        dispute, error = open_dispute(
            deal, second_user,
            'The workshop never happened — the room was locked and nobody showed up.')
        assert error is None
        ok, _msg = resolve_dispute(dispute, sample_admin, 'dismissed')
        assert ok is True
        assert db.session.get(
            DealContribution, contributions[0].id).status == 'held'
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_ev_1', 'tr_ev_2'])
        assert deal.id in released
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 2
        for tid in ('tr_ev_1', 'tr_ev_2'):
            handle_transfer_event(
                'transfer.paid', SimpleNamespace(id=tid))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    # -- cancel ------------------------------------------------------------

    def test_event_cancel_before_happening_refunds_all(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """The organizer cancels before the event: both held
        tickets are refunded ($51.50 each) and the event ends
        cancelled."""
        deal, contributions = self._two_paid(
            app, client, sample_user, second_user, third_user, login_as)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            ok, _msg = cancel_deal(deal, sample_user)
        assert ok is True
        assert cancel.call_count == 2
        assert all(c.status == 'refunded' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'cancelled'
        assert deal.payment_status == 'refunded'
        # The route refuses a second cancel (already cancelled).
        login_as(client, 'testuser@example.com')
        resp = client.post(f'/deals/{deal.id}/cancel')
        assert resp.status_code == 302
        assert db.session.get(Deal, deal.id).status == 'cancelled'

    def test_event_cancel_refused_after_release(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """M4 for events: once a ticket is released and paid, the
        organizer cannot cancel — the cancel is refused, the event
        stays awaiting_confirmation, and the released tickets and
        their payouts are untouched."""
        deal, contributions = self._two_paid(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal.event_date = _past_booking_datetime()
        db.session.commit()
        deal = self._mark_happened(client, deal)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_ev_1', 'tr_ev_2'])
        assert deal.id in released
        assert all(c.status == 'released' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_ev_1'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        ok, msg = cancel_deal(db.session.get(Deal, deal.id), sample_user)
        assert ok is False
        assert 'paid out' in msg
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        assert all(c.status == 'released' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())
        assert DealPayout.query.filter_by(
            deal_id=deal.id,
            contribution_id=contributions[0].id).first().status == 'completed'
        # The route refuses it too.
        resp = client.post(f'/deals/{deal.id}/cancel')
        assert resp.status_code == 302
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'


class TestPhase6Collection:
    def _make_user(self, email, full_name):
        """A plain user (no profile needed to contribute)."""
        from werkzeug.security import generate_password_hash
        from models.user import User
        user = User(
            email=email, full_name=full_name,
            password_hash=generate_password_hash('Pass123!'),
            role='user', is_active=True, email_verified=True)
        db.session.add(user)
        db.session.commit()
        db.session.refresh(user)
        return user

    def _post_collection(self, client, target='200',
                         event_date='2030-06-15', category='electronics',
                         location='', reward=''):
        data = {
            'kind': 'collection', 'category': category,
            'title': 'New community garden fund',
            'description': 'Raising money for soil, seeds and tools for the new community garden.',
            'price': target, 'currency': 'CAD', 'attestation': 'y',
        }
        if event_date != '':
            data['event_date'] = event_date
        if location:
            data['location'] = location
        if reward:
            data['referral_reward'] = reward
        return client.post('/deals/post', data=data)

    def _collection_held(self, app, client, sample_user, login_as,
                         target='200', event_date='2030-06-15'):
        """A posted collection: held, unsecured, listed at once."""
        before = {d.id for d in Deal.query.all()}
        login_as(client, 'testuser@example.com')
        resp = self._post_collection(
            client, target=target, event_date=event_date)
        assert resp.status_code == 302, resp.data
        deal = next(
            d for d in Deal.query.all() if d.id not in before)
        assert deal.kind == 'collection'
        assert deal.status == 'held'
        assert deal.payment_status == 'unsecured'
        assert deal.payer_is_poster is False
        return deal

    def _deal_webhook(self, client, deal_id, pi='pi_col_test',
                      contribution_id=None, buyer_id=None):
        """Deliver a checkout.session.completed event for a deal
        Checkout session, optionally for one contribution."""
        metadata = {'deal_id': deal_id}
        if contribution_id:
            metadata['contribution_id'] = contribution_id
        if buyer_id:
            metadata['buyer_id'] = buyer_id
        event = {
            'id': f'evt_{uuid.uuid4().hex[:8]}',
            'type': 'checkout.session.completed',
            'data': {'object': {
                'id': f'cs_{uuid.uuid4().hex[:8]}',
                'payment_intent': pi,
                'metadata': metadata,
            }},
        }
        with patch('stripe.Webhook.construct_event', return_value=event):
            return client.post(
                '/bounties/stripe-webhook', data=b'{}',
                headers={'Stripe-Signature': 't=1,v1=fake'})

    def _contribute_and_fund(self, client, deal, email, login_as, pi,
                             amount):
        """One contributor joins with their chosen amount and funds
        it through the routes with a mocked Checkout + webhook.
        Returns the held DealContribution. Asserts the Checkout
        total is amount + 3% and the metadata names the
        contribution."""
        amount = Decimal(str(amount))
        login_as(client, email)
        resp = client.post(
            f'/deals/{deal.id}/join', data={'amount': str(amount)})
        assert resp.status_code == 302, resp.data
        assert '/contributions/' in resp.location
        contribution_id = resp.location.rsplit(
            '/contributions/', 1)[1].rsplit('/fund', 1)[0]
        contribution = db.session.get(
            DealContribution, contribution_id)
        assert contribution is not None
        assert contribution.status == 'pending'
        assert contribution.amount == amount
        session = SimpleNamespace(url='https://checkout.stripe.test/col')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = client.get(
                f'/deals/contributions/{contribution.id}/fund')
        assert resp.status_code == 302
        assert resp.location == 'https://checkout.stripe.test/col'
        kwargs = create.call_args.kwargs
        assert kwargs['payment_intent_data'] == {'capture_method': 'manual'}
        # amount + 3% fee charged at Checkout ($50 -> $51.50,
        # $120 -> $123.60).
        expected_cents = int((amount * Decimal('1.03')).quantize(
            Decimal('0.01')) * 100)
        assert kwargs['line_items'][0]['price_data']['unit_amount'] == \
            expected_cents
        assert kwargs['metadata']['deal_id'] == deal.id
        assert kwargs['metadata']['contribution_id'] == contribution.id
        assert contribution.id in kwargs['idempotency_key']
        assert contribution.transaction_fee == (
            amount * Decimal('0.03')).quantize(Decimal('0.01'))
        # The webhook lands: the contribution is held.
        resp = self._deal_webhook(
            client, deal.id, pi=pi, contribution_id=contribution.id,
            buyer_id=contribution.contributor_id)
        assert resp.status_code == 200
        contribution = db.session.get(DealContribution, contribution.id)
        assert contribution.status == 'held'
        assert contribution.stripe_payment_intent == pi
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'active'
        assert deal.payment_status == 'secured'
        return contribution

    def _two_contributors(self, app, client, sample_user, second_user,
                          third_user, login_as, target='200'):
        """A collection with two paid-in contributors ($50 +
        $120 = $170 raised). Returns (deal, [contribution x2])."""
        _set_stripe_keys()
        _connect_account(sample_user)  # the organizer is the payee
        deal = self._collection_held(
            app, client, sample_user, login_as, target=target)
        contributions = [
            self._contribute_and_fund(
                client, deal, 'second@example.com', login_as,
                'pi_col_1', '50'),
            self._contribute_and_fund(
                client, deal, 'third@example.com', login_as,
                'pi_col_2', '120'),
        ]
        return deal, contributions

    def _close(self, client, deal):
        """The organizer closes the collection via the route."""
        resp = client.post(f'/deals/{deal.id}/close-collection')
        assert resp.status_code == 302, resp.data
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'awaiting_confirmation'
        assert deal.auto_release_at is not None
        return deal

    def _sweep_release(self, transfer_ids):
        """Run the auto-release sweep with the deadline already
        past, capturing the mocked transfers in order."""
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers(*transfer_ids):
            released = auto_release_sweep()
        return released

    # -- floor + posting ------------------------------------------------

    def test_collection_target_floor_model(self, app, sample_user):
        """$20 is the collection target floor — $19 raises, $20
        passes, $0 and None raise (a $0 target is meaningless),
        and the kwarg-order bypass is closed (price before kind)."""
        from models.deal import MIN_COLLECTION_TARGET_CAD
        assert MIN_COLLECTION_TARGET_CAD == 20
        with pytest.raises(ValueError):
            Deal(kind='collection', poster_id=sample_user.id, price=19,
                 title='Cheap collection', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='collection', poster_id=sample_user.id,
                 price=Decimal('19.99'),
                 title='Cheap collection', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='collection', poster_id=sample_user.id, price=0,
                 title='Free collection', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(kind='collection', poster_id=sample_user.id, price=None,
                 title='Priceless collection', description='y' * 30)
        with pytest.raises(ValueError):
            Deal(price=19, kind='collection', poster_id=sample_user.id,
                 title='Cheap collection', description='y' * 30)
        ok = Deal(kind='collection', poster_id=sample_user.id, price=20,
                  title='Twenty dollar goal', description='y' * 30)
        db.session.add(ok)
        db.session.commit()

    def test_collection_target_floor_at_form(
            self, app, client, sample_user, login_as):
        """The form rejects a $19 target, a $0 target and a missing
        target; $20 posts."""
        login_as(client, 'testuser@example.com')
        for target in ('19', '0', ''):
            resp = self._post_collection(client, target=target)
            assert resp.status_code == 200
            assert Deal.query.count() == 0
            assert b'at least $20' in resp.data
        resp = self._post_collection(client, target='20')
        assert resp.status_code == 302
        assert Deal.query.count() == 1

    def test_collection_without_deadline_rejected(
            self, app, client, sample_user, login_as):
        """A collection without a deadline is refused at the form
        (and by the route's defense-in-depth check): no row is
        created."""
        login_as(client, 'testuser@example.com')
        resp = self._post_collection(client, event_date='')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        assert b'needs a deadline' in resp.data

    def test_collection_post_stores_fields_board_and_detail(
            self, app, client, sample_user, second_user, login_as):
        """Posting stores the target and the deadline; the
        collection lists at once on the board (kind filter finds
        it, target + $0 raised + deadline shown) and the detail
        shows the target, the $0 raised, 0% progress, the deadline
        and a Contribute button for a non-organizer — but no Close
        collection button with nobody paid in."""
        deal = self._collection_held(
            app, client, sample_user, login_as, target='200')
        assert deal.price == Decimal('200')
        assert deal.event_date is not None
        assert '2030-06-15' in str(deal.event_date)
        resp = client.get('/deals/?kind=collection')
        assert resp.status_code == 200
        assert b'New community garden fund' in resp.data
        assert b'CA$200.00' in resp.data
        assert b'Deadline' in resp.data
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Target' in resp.data
        assert b'CA$0.00' in resp.data
        assert b'0%' in resp.data
        assert b'Contribute' in resp.data
        assert b'Close collection' not in resp.data
        assert b'target does not need to be reached' in resp.data

    # -- contribution rules ----------------------------------------------

    def test_collection_contribution_rules(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """The organizer cannot contribute; one contribution per
        contributor (no top-ups); a contribution under $5 is
        refused at the join form and in the engine; take /
        mark-done / confirm refuse collections outright."""
        _set_stripe_keys()
        deal = self._collection_held(
            app, client, sample_user, login_as)
        # The organizer cannot contribute.
        login_as(client, 'testuser@example.com')
        resp = client.post(
            f'/deals/{deal.id}/join', data={'amount': '50'})
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 0
        # Under $5 refused at the join form.
        login_as(client, 'second@example.com')
        resp = client.post(
            f'/deals/{deal.id}/join', data={'amount': '4'})
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 0
        # Under $5 refused in the engine too.
        contribution, error = join_group_buy(
            deal, second_user, amount=Decimal('4'))
        assert contribution is None
        assert error is not None
        assert '$5' in error
        # A missing amount is refused in the engine.
        contribution, error = join_group_buy(deal, second_user)
        assert contribution is None
        assert error is not None
        # One contribution per contributor (no top-ups).
        self._contribute_and_fund(
            client, deal, 'second@example.com', login_as,
            'pi_col_1', '50')
        login_as(client, 'second@example.com')
        resp = client.post(
            f'/deals/{deal.id}/join', data={'amount': '25'})
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 1
        # A deactivated user is refused.
        fourth = self._make_user('fourth@example.com', 'Fourth User')
        fourth.is_active = False
        db.session.commit()
        login_as(client, 'fourth@example.com')
        resp = client.post(
            f'/deals/{deal.id}/join', data={'amount': '50'})
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 1
        # take / mark-done / confirm refuse collections outright.
        ok, _msg = take_deal(deal, second_user)
        assert ok is False
        ok, _msg = mark_done(deal, sample_user)
        assert ok is False
        ok, _msg = confirm_deal(deal, second_user)
        assert ok is False

    def test_collection_reward_rejected(
            self, app, client, sample_user, login_as):
        """No referral reward on collections: the form refuses it
        and fund_deal raises as the backstop (same pattern as
        sale)."""
        login_as(client, 'testuser@example.com')
        resp = self._post_collection(client, reward='10')
        assert resp.status_code == 200
        assert Deal.query.count() == 0
        _set_stripe_keys()
        deal = _make_deal(sample_user, kind='collection', price=200,
                          referral_reward=10)
        with pytest.raises(ValueError):
            fund_deal(deal, 'https://paid2match.work/ok',
                      'https://paid2match.work/cancel')

    def test_collection_contribution_after_deadline_refused(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """Once the deadline passes the sweep closes the
        collection — a late contribution is refused, and the
        engine refuses a join on an awaiting_confirmation deal."""
        deal, contributions = self._two_contributors(
            app, client, sample_user, second_user, third_user, login_as)
        assert deal.status == 'active'
        # Move the deadline to the past and sweep: the collection
        # closes (awaiting_confirmation).
        # NOTE: 2 days, not 1 — the deadline check is Montreal-date
        # based, and "yesterday" in UTC is still today in Montreal
        # after 19:00 EST, so 1 day back would not close it.
        deal.event_date = datetime.now() - timedelta(days=2)
        db.session.commit()
        assert auto_release_sweep() == []
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'awaiting_confirmation'
        # A late contributor is refused at the route.
        fourth = self._make_user('fourth@example.com', 'Fourth User')
        login_as(client, 'fourth@example.com')
        resp = client.post(
            f'/deals/{deal.id}/join', data={'amount': '50'})
        assert resp.status_code == 302
        assert DealContribution.query.filter_by(
            deal_id=deal.id).count() == 2
        # And in the engine.
        contribution, error = join_group_buy(
            deal, fourth, amount=Decimal('50'))
        assert contribution is None
        assert error is not None

    def test_collection_deadline_with_no_contributions_ends_cancelled(
            self, app, client, sample_user, login_as):
        """A collection with nothing held at its deadline ends
        cancelled by the sweep — it does not sit active past its
        deadline still accepting contributions."""
        _set_stripe_keys()
        deal = self._collection_held(
            app, client, sample_user, login_as)
        deal.event_date = datetime.now() - timedelta(days=2)
        db.session.commit()
        assert auto_release_sweep() == []
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'cancelled'

    # -- full lifecycle ---------------------------------------------------

    def test_collection_lifecycle_end_to_end(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """Target $200 -> 2 contributors ($50 + $120) -> total
        raised $170 shown, progress 85% -> deadline passes ->
        sweep moves to awaiting_confirmation -> 48h sweep releases
        both to the organizer ($50 -> $45.84/$2.41; $120 -> Stripe
        fee $3.78, base $116.22 -> $110.41/$5.81) -> collection
        completed. The target does NOT need to be reached."""
        deal, contributions = self._two_contributors(
            app, client, sample_user, second_user, third_user, login_as)
        assert deal.status == 'active'
        assert len(contributions) == 2
        assert all(c.status == 'held' for c in contributions)
        # The detail shows the raised total and the progress.
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert b'CA$170.00' in resp.data
        assert b'85%' in resp.data
        assert b'Close collection' in resp.data
        resp = client.get('/deals/?kind=collection')
        assert b'CA$170.00' in resp.data
        # The deadline passes: the sweep closes the collection
        # (awaiting_confirmation + 48h) but releases nothing yet.
        deal.event_date = datetime.now() - timedelta(days=2)
        db.session.commit()
        assert auto_release_sweep() == []
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'awaiting_confirmation'
        assert deal.auto_release_at is not None
        assert deal.seller_confirmed is True
        # The sweep does nothing before the 48h deadline.
        assert auto_release_sweep() == []
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_col_1', 'tr_col_2'])
        assert deal.id in released
        payouts = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').order_by(
            DealPayout.created_at).all()
        assert len(payouts) == 2
        assert sum(p.amount for p in payouts) == Decimal('156.25')
        assert sum(p.platform_fee for p in payouts) == Decimal('8.22')
        # $50 contribution: Stripe $1.75, base $48.25.
        assert payouts[0].amount == Decimal('45.84')
        assert payouts[0].platform_fee == Decimal('2.41')
        assert payouts[0].gross_amount == Decimal('50')
        assert payouts[0].contribution_id == contributions[0].id
        # $120 contribution: Stripe $3.78, base $116.22.
        assert payouts[1].amount == Decimal('110.41')
        assert payouts[1].platform_fee == Decimal('5.81')
        assert payouts[1].gross_amount == Decimal('120')
        assert payouts[1].contribution_id == contributions[1].id
        for payout in payouts:
            assert payout.recipient_id == sample_user.id
            assert payout.status == 'processing'
        # Each transfer landing completes its payout; the
        # collection completes only once the last one lands.
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_col_1'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_col_2'))
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'
        assert all(c.status == 'released' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())

    def test_collection_early_close(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """The organizer closes before the deadline: same release
        path — awaiting_confirmation + 48h, then the sweep
        releases both contributions to the cent."""
        deal, contributions = self._two_contributors(
            app, client, sample_user, second_user, third_user, login_as)
        # A contributor cannot close it.
        login_as(client, 'second@example.com')
        ok, _msg = close_collection(deal, second_user)
        assert ok is False
        assert db.session.get(Deal, deal.id).status == 'active'
        # The organizer closes it via the route.
        login_as(client, 'testuser@example.com')
        deal = self._close(client, deal)
        assert deal.seller_confirmed is True
        # The sweep does nothing before the 48h deadline.
        assert auto_release_sweep() == []
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_col_1', 'tr_col_2'])
        assert deal.id in released
        payouts = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').order_by(
            DealPayout.created_at).all()
        assert len(payouts) == 2
        assert sum(p.amount for p in payouts) == Decimal('156.25')
        assert sum(p.platform_fee for p in payouts) == Decimal('8.22')
        for tid in ('tr_col_1', 'tr_col_2'):
            handle_transfer_event(
                'transfer.paid', SimpleNamespace(id=tid))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    # -- disputes ----------------------------------------------------------

    def test_collection_dispute_upheld_refunds_only_raiser(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """One contributor disputes in the window: their
        contribution is frozen while the other still releases
        after 48h. Upheld refunds exactly their contribution +
        fee ($123.60 for the $120 contributor) and nobody else's."""
        deal, contributions = self._two_contributors(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal = self._close(client, deal)
        # Third ($120) disputes their own contribution.
        dispute, error = open_dispute(
            deal, third_user,
            'The garden never got built — the money went nowhere I can see.')
        assert error is None
        assert dispute is not None
        assert dispute.contribution_id == contributions[1].id
        # The deal itself does NOT go disputed — the other keeps
        # their clock.
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        # A second dispute on the same contribution is refused.
        dispute2, error2 = open_dispute(
            deal, third_user, 'Still nothing built here either.')
        assert dispute2 is None
        assert error2 is not None
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_col_1'])
        assert deal.id in released
        payouts = DealPayout.query.filter_by(
            deal_id=deal.id, kind='seller').all()
        assert len(payouts) == 1
        assert payouts[0].contribution_id == contributions[0].id
        assert db.session.get(
            DealContribution, contributions[1].id).status == 'held'
        # Upheld: the raiser gets exactly $123.60 back.
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.Refund.create',
                   return_value=SimpleNamespace(id='re_col_1')) as refund, \
             _mock_transfer_list_empty():
            ok, _msg = resolve_dispute(
                dispute, sample_admin, 'upheld', 'No proof the garden was built.')
        assert ok is True
        assert refund.called
        assert refund.call_args.kwargs['amount'] == 12360
        assert db.session.get(
            DealContribution, contributions[1].id).status == 'refunded'
        # The other still completes once their transfer lands.
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_col_1'))
        db.session.commit()
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'completed'
        assert deal.payment_status == 'released'

    def test_collection_dispute_dismissed_releases_with_rest(
            self, app, client, sample_user, second_user, third_user,
            sample_admin, login_as):
        """A dismissed dispute restores the contribution to the
        release path: it releases with the rest at the deadline."""
        deal, contributions = self._two_contributors(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal = self._close(client, deal)
        dispute, error = open_dispute(
            deal, third_user,
            'The garden never got built — the money went nowhere I can see.')
        assert error is None
        ok, _msg = resolve_dispute(dispute, sample_admin, 'dismissed')
        assert ok is True
        assert db.session.get(
            DealContribution, contributions[1].id).status == 'held'
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_col_1', 'tr_col_2'])
        assert deal.id in released
        assert DealPayout.query.filter_by(deal_id=deal.id).count() == 2
        for tid in ('tr_col_1', 'tr_col_2'):
            handle_transfer_event(
                'transfer.paid', SimpleNamespace(id=tid))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'completed'

    # -- cancel ------------------------------------------------------------

    def test_collection_cancel_refunds_all(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """The organizer cancels before closing: both held
        contributions are refunded ($51.50 + $123.60) and the
        collection ends cancelled."""
        deal, contributions = self._two_contributors(
            app, client, sample_user, second_user, third_user, login_as)
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('requires_capture')), \
             patch('stripe.PaymentIntent.cancel') as cancel:
            ok, _msg = cancel_deal(deal, sample_user)
        assert ok is True
        assert cancel.call_count == 2
        assert all(c.status == 'refunded' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())
        deal = db.session.get(Deal, deal.id)
        assert deal.status == 'cancelled'
        assert deal.payment_status == 'refunded'

    def test_collection_cancel_refused_after_release(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """M4 for collections: once a contribution is released and
        paid, the organizer cannot cancel — the cancel is refused,
        the collection stays awaiting_confirmation, and the
        released contributions and their payouts are untouched."""
        deal, contributions = self._two_contributors(
            app, client, sample_user, second_user, third_user, login_as)
        login_as(client, 'testuser@example.com')
        deal = self._close(client, deal)
        deal.auto_release_at = utc_now() - timedelta(hours=1)
        db.session.commit()
        released = self._sweep_release(['tr_col_1', 'tr_col_2'])
        assert deal.id in released
        assert all(c.status == 'released' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())
        handle_transfer_event(
            'transfer.paid', SimpleNamespace(id='tr_col_1'))
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        ok, msg = cancel_deal(db.session.get(Deal, deal.id), sample_user)
        assert ok is False
        assert 'paid out' in msg
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'
        assert all(c.status == 'released' for c in
                   DealContribution.query.filter_by(
                       deal_id=deal.id).all())
        assert DealPayout.query.filter_by(
            deal_id=deal.id,
            contribution_id=contributions[0].id).first().status == 'completed'
        # The route refuses it too.
        resp = client.post(f'/deals/{deal.id}/cancel')
        assert resp.status_code == 302
        assert db.session.get(Deal, deal.id).status == 'awaiting_confirmation'


# ---------------------------------------------------------------------------
# Phase 6 fix round (M1 i18n, S2 closed-window funding, S3 detail
# buttons, L1 refund dispute parity, L3 progress cap)
# ---------------------------------------------------------------------------

class TestPhase6FixRound:
    def _make_user(self, email, full_name):
        from werkzeug.security import generate_password_hash
        from models.user import User
        user = User(
            email=email, full_name=full_name,
            password_hash=generate_password_hash('Pass123!'),
            role='user', is_active=True, email_verified=True)
        db.session.add(user)
        db.session.commit()
        db.session.refresh(user)
        return user

    def _pooled_deal(self, poster, kind, price=50, **kwargs):
        """A held, unsecured pooled deal with a neutral (no-English-
        noun) title, so i18n leak checks are not fooled by the
        title itself."""
        title = {
            'group_buy': 'Achat groupé du samedi',
            'event': 'Atelier du samedi',
            'collection': 'Collecte du parc',
        }[kind]
        deal = _make_deal(
            poster, kind=kind, price=price, status='held',
            payment_status='unsecured', title=title, **kwargs)
        return deal

    def _secure(self, deal, user, pi, amount=None):
        """One participant joins and their share is held (engine
        level, no Checkout round-trip)."""
        contribution, error = join_group_buy(deal, user, amount=amount)
        assert contribution is not None, error
        db.session.commit()
        assert mark_contribution_secured(deal, contribution, pi) is True
        db.session.commit()
        return db.session.get(DealContribution, contribution.id)

    def _set_language(self, client, lang):
        """Switch the session language for the next request,
        clearing the cached locale first (same dance as the
        existing FR date test)."""
        with client.session_transaction() as sess:
            sess['language'] = lang
        from flask import g
        g.pop('_p2m_locale', None)
        if hasattr(g, '_flask_babel'):
            g._flask_babel.babel_locale = None

    # -- M1: per-kind complete strings, no English nouns --------

    def test_pooled_i18n_full_group_buy_join_refusal_fr_es(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """MUST-FIX M1: joining a full group buy in FR flashes
        'Cet achat groupé est complet.' — not 'Ce group buy est
        complet.' — and the same in ES. English is unchanged."""
        deal = self._pooled_deal(
            sample_user, 'group_buy', max_participants=1,
            pickup_location='Laval, QC')
        contribution, error = join_group_buy(deal, second_user)
        assert contribution is not None, error
        db.session.commit()
        login_as(client, 'third@example.com')
        self._set_language(client, 'fr')
        resp = client.post(f'/deals/{deal.id}/join', follow_redirects=True)
        assert resp.status_code == 200
        assert 'Cet achat groupé est complet.'.encode() in resp.data
        assert b'Ce group buy est complet' not in resp.data
        self._set_language(client, 'es')
        resp = client.post(f'/deals/{deal.id}/join', follow_redirects=True)
        assert resp.status_code == 200
        assert 'Esta compra grupal está completa.'.encode() in resp.data
        assert b'Este group buy' not in resp.data
        self._set_language(client, 'en')
        resp = client.post(f'/deals/{deal.id}/join', follow_redirects=True)
        assert resp.status_code == 200
        assert b'This group buy is full.' in resp.data

    def test_pooled_i18n_group_buy_matches_phase4(self, app):
        """MUST-FIX M1: the group-buy FR/ES copy is exactly what
        Phase 4 had (pinned here, word for word)."""
        from babel.messages.pofile import read_po

        def _catalog(lang):
            with open(f'translations/{lang}/LC_MESSAGES/messages.po',
                      'rb') as f:
                return {m.id: m.string for m in read_po(f)
                        if m.id and isinstance(m.id, str)}
        fr = _catalog('fr')
        es = _catalog('es')
        expected = {
            'This group buy is full.': (
                'Cet achat groupé est complet.',
                'Esta compra grupal está completa.'),
            'You already joined this group buy.': (
                'Vous avez déjà rejoint cet achat groupé.',
                'Ya te uniste a esta compra grupal.'),
            'This group buy is no longer open to join.': (
                'Cet achat groupé n’est plus ouvert aux inscriptions.',
                'Esta compra grupal ya no está abierta para unirse.'),
            "The organizer doesn't join their own group buy.": (
                'L’organisateur ne rejoint pas son propre achat groupé.',
                'El organizador no se une a su propia compra grupal.'),
            'Someone joined your group buy: "%(title)s"': (
                'Quelqu’un a rejoint votre achat groupé : « %(title)s »',
                'Alguien se unió a tu compra grupal: «%(title)s»'),
            '%(name)s joined your group buy.': (
                '%(name)s a rejoint votre achat groupé.',
                '%(name)s se unió a tu compra grupal.'),
            'Your group buy share was released: "%(title)s"': (
                'Votre part de l’achat groupé a été versée : « %(title)s »',
                'Tu parte de la compra grupal fue liberada: «%(title)s»'),
            'Your group buy share was refunded: "%(title)s"': (
                'Votre part de l’achat groupé a été remboursée : « %(title)s »',
                'Tu parte de la compra grupal fue reembolsada: «%(title)s»'),
            'Your share was refunded in full.': (
                'Votre part a été remboursée en totalité.',
                'Tu parte fue reembolsada en su totalidad.'),
            'Group buy cancelled: "%(title)s"': (
                'Achat groupé annulé : « %(title)s »',
                'Compra grupal cancelada: «%(title)s»'),
            'The group buy was cancelled — every held share was refunded.': (
                'L’achat groupé a été annulé — chaque part retenue a été remboursée.',
                'La compra grupal fue cancelada — cada parte retenida fue reembolsada.'),
            'This group buy can no longer be cancelled — some shares have already been paid out.': (
                'Cet achat groupé ne peut plus être annulé — certaines parts ont déjà été versées.',
                'Esta compra grupal ya no se puede cancelar — algunas partes ya se han pagado.'),
            '%(name)s opened a dispute on their share — that share is frozen until it is resolved.': (
                '%(name)s a ouvert un litige sur sa part — cette part est gelée jusqu’à sa résolution.',
                '%(name)s abrió una disputa sobre su parte — esa parte queda congelada hasta que se resuelva.'),
        }
        for msgid, (exp_fr, exp_es) in expected.items():
            assert fr.get(msgid) == exp_fr, f'fr {msgid!r}: {fr.get(msgid)!r}'
            assert es.get(msgid) == exp_es, f'es {msgid!r}: {es.get(msgid)!r}'

    def test_pooled_i18n_no_generalized_msgids_in_catalog(self, app):
        """MUST-FIX M1 (structural guard): no catalog entry
        interpolates an English kind/noun into a translated
        template any more."""
        from babel.messages.pofile import read_po
        for lang in ('fr', 'es'):
            with open(f'translations/{lang}/LC_MESSAGES/messages.po',
                      'rb') as f:
                cat = read_po(f)
            for m in cat:
                if not m.id or not isinstance(m.id, str):
                    continue
                assert '%(kind)s' not in m.id, f'{lang}: {m.id!r}'
                assert '%(noun)s' not in m.id, f'{lang}: {m.id!r}'
                assert '%(nouns)s' not in m.id, f'{lang}: {m.id!r}'
                assert '%(participant)s' not in m.id, f'{lang}: {m.id!r}'
                assert '%(kind_cap)s' not in m.id, f'{lang}: {m.id!r}'
                assert not m.fuzzy, f'{lang}: fuzzy {m.id!r}'

    def _set_engine_locale(self, lang):
        """Switch the locale for engine-level (no-request) calls:
        the app selector reads g._p2m_locale, but flask-babel
        caches the resolved locale on g._flask_babel — both must
        move or gettext keeps rendering the old language."""
        from flask import g
        g._p2m_locale = lang
        if hasattr(g, '_flask_babel'):
            g._flask_babel.babel_locale = None

    def _release_one(self, deal, organizer, lang):
        """Mark the deal ready (delivered / happened / closed) and
        release its one held share with mocked Stripe. Returns
        the contributor's deal_paid notification."""
        self._set_engine_locale(lang)
        if deal.kind == 'group_buy':
            ok, msg = mark_group_buy_delivered(deal, organizer)
        elif deal.kind == 'event':
            deal.event_date = _past_booking_datetime()
            deal.event_time = time(14, 30)
            db.session.commit()
            ok, msg = mark_event_happened(deal, organizer)
        else:
            ok, msg = close_collection(deal, organizer)
        assert ok is True, msg
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi()), \
             patch('stripe.PaymentIntent.capture'), \
             _mock_transfers('tr_p6fix_1'):
            ok, msg = release_group_buy_escrow(deal)
        assert ok is True, msg
        db.session.commit()
        return deal

    def test_pooled_i18n_release_notification_fr_es(
            self, app, sample_user, second_user):
        """MUST-FIX M1: a release notification renders per kind in
        FR and ES with no English noun leaking ('ticket',
        'share', 'group buy' must not appear)."""
        _set_stripe_keys()
        _connect_account(sample_user)
        expected = {
            ('group_buy', 'fr'): 'Votre part de l’achat groupé a été versée',
            ('event', 'fr'): 'Votre billet de l’événement a été versé',
            ('collection', 'fr'): 'Votre contribution à la collecte a été versée',
            ('group_buy', 'es'): 'Tu parte de la compra grupal fue liberada',
            ('event', 'es'): 'Tu entrada del evento fue liberada',
            ('collection', 'es'): 'Tu contribución a la colecta fue liberada',
        }
        for kind in ('group_buy', 'event', 'collection'):
            for lang in ('fr', 'es'):
                kwargs = {}
                if kind == 'event':
                    kwargs['event_date'] = _future_booking_datetime()
                    kwargs['event_time'] = time(18, 0)
                elif kind == 'collection':
                    kwargs['event_date'] = _future_booking_datetime()
                elif kind == 'group_buy':
                    kwargs['pickup_location'] = 'Laval, QC'
                deal = self._pooled_deal(sample_user, kind, **kwargs)
                contribution = self._secure(
                    deal, second_user, 'pi_p6fix_rel',
                    amount=Decimal('50') if kind == 'collection' else None)
                before = utc_now()
                self._release_one(deal, sample_user, lang)
                notes = Notification.query.filter_by(
                    recipient_id=second_user.id, type='deal_paid').filter(
                    Notification.created_at >= before).all()
                assert len(notes) == 1, f'{kind}/{lang}: {notes}'
                note = notes[0]
                assert expected[(kind, lang)] in note.title, note.title
                # Whole-word check: 'evento' legitimately contains
                # 'event' as a substring, so a plain substring test
                # would false-positive on correct Spanish. And
                # 'contribution' is spelled the same in French, so
                # it cannot be a leak detector there.
                _leaks = ('group buy', 'share', 'ticket', 'event',
                          'collection')
                if lang == 'es':
                    _leaks += ('contribution',)
                for leak in _leaks:
                    pattern = re.compile(r'\b' + re.escape(leak) + r'\b')
                    assert not pattern.search(note.title.lower()), (
                        f'{kind}/{lang} title leaks {leak!r}: {note.title!r}')
                    assert not pattern.search((note.body or '').lower()), (
                        f'{kind}/{lang} body leaks {leak!r}: {note.body!r}')
        from flask import g
        g.pop('_p2m_locale', None)

    def test_pooled_i18n_refund_notification_fr_es(
            self, app, sample_user, second_user, sample_admin):
        """MUST-FIX M1: a refund notification (upheld share
        dispute) renders per kind in FR and ES with no English
        noun leaking."""
        _set_stripe_keys()
        expected = {
            ('group_buy', 'fr'): 'Votre part de l’achat groupé a été remboursée',
            ('event', 'fr'): 'Votre billet de l’événement a été remboursé',
            ('collection', 'fr'): 'Votre contribution à la collecte a été remboursée',
            ('group_buy', 'es'): 'Tu parte de la compra grupal fue reembolsada',
            ('event', 'es'): 'Tu entrada del evento fue reembolsada',
            ('collection', 'es'): 'Tu contribución a la colecta fue reembolsada',
        }
        for kind in ('group_buy', 'event', 'collection'):
            for lang in ('fr', 'es'):
                kwargs = {}
                if kind == 'event':
                    kwargs['event_date'] = _future_booking_datetime()
                    kwargs['event_time'] = time(18, 0)
                elif kind == 'collection':
                    kwargs['event_date'] = _future_booking_datetime()
                elif kind == 'group_buy':
                    kwargs['pickup_location'] = 'Laval, QC'
                deal = self._pooled_deal(sample_user, kind, **kwargs)
                contribution = self._secure(
                    deal, second_user, 'pi_p6fix_ref',
                    amount=Decimal('50') if kind == 'collection' else None)
                self._set_engine_locale(lang)
                dispute, error = open_dispute(
                    deal, second_user,
                    'The deal never happened and nobody answered at all.')
                assert dispute is not None, error
                db.session.commit()
                before = utc_now()
                with patch('stripe.PaymentIntent.retrieve',
                           return_value=_mock_pi('succeeded')), \
                     patch('stripe.Refund.create',
                           return_value=SimpleNamespace(id='re_p6fix')), \
                     _mock_transfer_list_empty():
                    ok, _msg = resolve_dispute(
                        dispute, sample_admin, 'upheld', 'Refund them.')
                assert ok is True, _msg
                db.session.commit()
                notes = Notification.query.filter_by(
                    recipient_id=second_user.id,
                    type='deal_refunded').filter(
                    Notification.created_at >= before).all()
                assert len(notes) == 1, f'{kind}/{lang}: {notes}'
                note = notes[0]
                assert expected[(kind, lang)] in note.title, note.title
                _leaks = ('group buy', 'share', 'ticket', 'event',
                          'collection')
                if lang == 'es':
                    _leaks += ('contribution',)
                for leak in _leaks:
                    pattern = re.compile(r'\b' + re.escape(leak) + r'\b')
                    assert not pattern.search(note.title.lower()), (
                        f'{kind}/{lang} title leaks {leak!r}: {note.title!r}')
        from flask import g
        g.pop('_p2m_locale', None)

    # -- S2: no Checkout session after the window closed --------

    def test_fund_contribution_refused_after_event_date(
            self, app, client, sample_user, second_user, login_as):
        """SHOULD-FIX S2: a pending ticket on a past-date event
        cannot be funded — the route refuses (no Checkout session)
        and the engine backstop raises too."""
        _set_stripe_keys()
        deal = self._pooled_deal(
            sample_user, 'event', event_date=_future_booking_datetime(),
            event_time=time(18, 0))
        contribution, error = join_group_buy(deal, second_user)
        assert contribution is not None, error
        db.session.commit()
        deal.event_date = _past_booking_datetime()
        deal.event_time = time(14, 30)
        db.session.commit()
        assert contribution_window_closed(deal) is True
        login_as(client, 'second@example.com')
        session = SimpleNamespace(url='https://checkout.stripe.test/late')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = client.get(
                f'/deals/contributions/{contribution.id}/fund')
        assert resp.status_code == 302
        assert 'checkout.stripe.test' not in resp.location
        assert create.called is False
        assert db.session.get(
            DealContribution, contribution.id).status == 'pending'
        with pytest.raises(ValueError, match='payments are closed'):
            fund_group_buy_contribution(
                deal, contribution,
                'https://paid2match.work/ok', 'https://paid2match.work/x')

    def test_fund_contribution_refused_after_collection_deadline(
            self, app, client, sample_user, second_user, login_as):
        """SHOULD-FIX S2: same for a collection past its deadline
        (pre-sweep) — no Checkout session, engine refuses too."""
        _set_stripe_keys()
        deal = self._pooled_deal(
            sample_user, 'collection',
            event_date=_future_booking_datetime())
        contribution, error = join_group_buy(
            deal, second_user, amount=Decimal('50'))
        assert contribution is not None, error
        db.session.commit()
        # NOTE: 2 days back, not 1 — the collection deadline is
        # Montreal-date based; yesterday in UTC is still today in
        # Montreal after 19:00 EST.
        deal.event_date = _past_booking_datetime() - timedelta(days=1)
        db.session.commit()
        assert contribution_window_closed(deal) is True
        login_as(client, 'second@example.com')
        session = SimpleNamespace(url='https://checkout.stripe.test/late')
        with patch('stripe.checkout.Session.create',
                   return_value=session) as create:
            resp = client.get(
                f'/deals/contributions/{contribution.id}/fund')
        assert resp.status_code == 302
        assert 'checkout.stripe.test' not in resp.location
        assert create.called is False
        assert db.session.get(
            DealContribution, contribution.id).status == 'pending'
        with pytest.raises(ValueError, match='deadline has passed'):
            fund_group_buy_contribution(
                deal, contribution,
                'https://paid2match.work/ok', 'https://paid2match.work/x')

    # -- S3: Join / Contribute hidden after the window closed ---

    def test_detail_hides_join_after_event_date(
            self, app, client, sample_user, second_user, login_as):
        """SHOULD-FIX S3: an event past its date (still active,
        organizer hasn't marked it happened) shows no Join button
        — only the existing closed message."""
        deal = self._pooled_deal(
            sample_user, 'event', event_date=_future_booking_datetime(),
            event_time=time(18, 0))
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Join this event' in resp.data
        deal.event_date = _past_booking_datetime()
        deal.event_time = time(14, 30)
        db.session.commit()
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Join this event' not in resp.data
        assert b'This event has already happened' in resp.data

    def test_detail_hides_contribute_after_collection_deadline(
            self, app, client, sample_user, second_user, login_as):
        """SHOULD-FIX S3: a collection past its deadline (pre-sweep)
        shows no Contribute button — only the existing closed
        message."""
        deal = self._pooled_deal(
            sample_user, 'collection',
            event_date=_future_booking_datetime())
        login_as(client, 'second@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Contribute' in resp.data
        # NOTE: 2 days back, not 1 — the collection deadline is
        # Montreal-date based; yesterday in UTC is still today in
        # Montreal after 19:00 EST.
        deal.event_date = _past_booking_datetime() - timedelta(days=1)
        db.session.commit()
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'Contribute' not in resp.data
        assert b'This collection has closed' in resp.data

    # -- L1: refund_deal closes open share disputes -------------

    def test_refund_deal_closes_open_share_disputes(
            self, app, sample_user, second_user, third_user,
            sample_admin):
        """LOW L1: refund_deal on a pooled deal closes open share
        disputes as upheld (parity with cancel_deal) instead of
        stranding them on refunded shares."""
        _set_stripe_keys()
        deal = self._pooled_deal(
            sample_user, 'group_buy', pickup_location='Laval, QC')
        c1 = self._secure(deal, second_user, 'pi_p6fix_l1a')
        c2 = self._secure(deal, third_user, 'pi_p6fix_l1b')
        dispute, error = open_dispute(
            deal, second_user,
            'The delivery never arrived and nobody answered at all.')
        assert dispute is not None, error
        db.session.commit()
        with patch('stripe.PaymentIntent.retrieve',
                   return_value=_mock_pi('succeeded')), \
             patch('stripe.Refund.create',
                   return_value=SimpleNamespace(id='re_p6fix_l1')), \
             _mock_transfer_list_empty():
            ok, _msg = refund_deal(deal, actor_id=sample_admin.id)
        assert ok is True, _msg
        db.session.commit()
        assert db.session.get(Deal, deal.id).status == 'refunded'
        assert db.session.get(DealContribution, c1.id).status == 'refunded'
        assert db.session.get(DealContribution, c2.id).status == 'refunded'
        dispute = db.session.get(DealDispute, dispute.id)
        assert dispute.status == 'resolved'
        assert dispute.outcome == 'upheld'
        assert dispute.resolution == 'Refunded — the share was refunded.'
        # Resolving it again is a benign already-resolved, not an
        # error about a share that is not held.
        ok, msg = resolve_dispute(
            dispute, sample_admin, 'upheld', 'Again.')
        assert ok is False
        assert 'already resolved' in msg

    # -- L3: collection progress capped at 100% ------------------

    def test_collection_progress_pct_capped_over_target(
            self, app, client, sample_user, second_user, third_user,
            login_as):
        """LOW L3: a collection that over-raises ($170 on a $100
        target) shows 100%, not 170%."""
        deal = self._pooled_deal(
            sample_user, 'collection', price=100,
            event_date=_future_booking_datetime())
        self._secure(deal, second_user, 'pi_p6fix_l3a',
                     amount=Decimal('50'))
        self._secure(deal, third_user, 'pi_p6fix_l3b',
                     amount=Decimal('120'))
        login_as(client, 'testuser@example.com')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        assert b'(100%)' in resp.data
        assert b'170%' not in resp.data

    # -- P-E: per-kind Stripe-disabled flash in fund_contribution

    def test_fund_contribution_stripe_disabled_flash_per_kind(
            self, app, client, sample_user, second_user, login_as):
        """Phase 6 follow-up P-E: the Stripe-disabled flash in
        fund_contribution is per-kind — a ticket / contribution,
        not a generic "share" ("cette part" / "esta parte") for
        events and collections. Rendered in EN, FR and ES."""
        expected = {
            'group_buy': (
                'Payments are currently unavailable — this share '
                'cannot be secured right now.',
                'Les paiements sont indisponibles pour le moment — '
                'cette part ne peut pas être sécurisée.',
                'Los pagos no están disponibles ahora — esta parte '
                'no se puede asegurar.'),
            'event': (
                'Payments are currently unavailable — this ticket '
                'cannot be secured right now.',
                'Les paiements sont indisponibles pour le moment — '
                'ce billet ne peut pas être sécurisé.',
                'Los pagos no están disponibles ahora — este boleto '
                'no se puede asegurar.'),
            'collection': (
                'Payments are currently unavailable — this '
                'contribution cannot be secured right now.',
                'Les paiements sont indisponibles pour le moment — '
                'cette contribution ne peut pas être sécurisée.',
                'Los pagos no están disponibles ahora — esta '
                'contribución no se puede asegurar.'),
        }
        for kind, (en, fr, es) in expected.items():
            deal = self._pooled_deal(sample_user, kind)
            amount = Decimal('50') if kind == 'collection' else None
            contribution, error = join_group_buy(
                deal, second_user, amount=amount)
            assert contribution is not None, error
            db.session.commit()
            login_as(client, 'second@example.com')
            app.config['STRIPE_ENABLED'] = False
            try:
                self._set_language(client, 'en')
                resp = client.get(
                    f'/deals/contributions/{contribution.id}/fund',
                    follow_redirects=True)
                assert resp.status_code == 200
                assert en.encode() in resp.data
                self._set_language(client, 'fr')
                resp = client.get(
                    f'/deals/contributions/{contribution.id}/fund',
                    follow_redirects=True)
                assert resp.status_code == 200
                assert fr.encode() in resp.data
                self._set_language(client, 'es')
                resp = client.get(
                    f'/deals/contributions/{contribution.id}/fund',
                    follow_redirects=True)
                assert resp.status_code == 200
                assert es.encode() in resp.data
                if kind != 'group_buy':
                    # The event / collection flash must not fall
                    # back to the generic share noun.
                    assert b'cette part' not in resp.data
                    assert b'esta parte' not in resp.data
            finally:
                app.config['STRIPE_ENABLED'] = True
                self._set_language(client, 'en')
