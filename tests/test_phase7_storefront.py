"""Phase 7 storefront reframe (2026-12-08): "The safe checkout for
social media."

- Hero carries the approved headline + both sublines; the old
  hiring headline is gone from the hero (the old eyebrow slogan
  stays in the meta/og tags only).
- One services card per live kind (8), in storefront order, each
  linking to the board filtered to that kind.
- Nav (desktop dropdown, drawer), and footer list the same 8
  kinds + an "All deals" entry.
- Hiring sections stay on the page, below the new content.
- Profile shows an honest "My money" card: paid-out + on-the-way
  totals (referral + deal payouts), Connect status, plain-language
  "how money lands" — and NO wallet, balance, or cash-out button.
"""
from decimal import Decimal
import re

import pytest

from extensions import db
from models.connect_account import ConnectAccount
from models.deal import Deal
from models.deal_payout import DealPayout
from models.match import Match
from models.payout import Payout

KIND_ORDER = [
    'referral', 'gig', 'sale', 'deposit',
    'group_buy', 'event', 'collection', 'milestone',
]

TAGLINES = {
    'referral': 'Know someone for the job? Get paid for the introduction.',
    'gig': 'Hire help, pay only when the work is done.',
    'sale': 'Reserve it here, pay when you pick it up.',
    'deposit': 'Book it with a deposit, protected.',
    'group_buy': 'Buy together, pay safe.',
    'event': 'Sell tickets, get paid when the event happens.',
    'collection': 'Raise money together for something, everyone pays safe.',
    'milestone': 'Big job? Pay step by step, only when each step is done.',
}


def _make_deal(poster, kind='gig', price=100, **kwargs):
    deal = Deal(
        kind=kind,
        poster_id=poster.id,
        title=kwargs.pop('title', 'Fix my leaking tap'),
        description=kwargs.pop(
            'description', 'A plumber is needed to fix a leaking tap.'),
        category=kwargs.pop('category', 'home_services'),
        price=price,
        status=kwargs.pop('status', 'held'),
        payment_status=kwargs.pop('payment_status', 'secured'),
        **kwargs,
    )
    db.session.add(deal)
    db.session.commit()
    db.session.refresh(deal)
    return deal


class TestHero:
    def test_approved_hero_copy(self, client):
        html = client.get('/').data.decode()
        # Beast homepage 2026-12-21 supersedes the Phase 7 hero.
        assert 'THE SAFE CHECKOUT FOR SOCIAL MEDIA' in html
        assert 'YOU FOUND THEM ON FACEBOOK.' in html
        assert 'SEND THE MONEY BLIND' in html
        assert ('Found it on Facebook? Pay safe here. '
                'Offering it? Get paid here.') in html

    def test_old_hero_headline_gone(self, client):
        html = client.get('/').data.decode()
        assert 'Hiring is human. Keep it that way.' not in html
        assert 'Real people vouching for real people' not in html

    def test_old_slogan_survives_only_in_meta(self, client):
        """The eyebrow slogan leaves the hero but stays in the
        meta/og tags (base.html) — the page still carries it once
        for search/social, never as the hero."""
        html = client.get('/').data.decode()
        assert ('Get social, refer and get paid. '
                'Only on paid2match.work!') in html
        assert 'hero-eyebrow' not in html


class TestServicesRow:
    def test_eight_cards_in_storefront_order(self, client):
        html = client.get('/').data.decode()
        positions = []
        for kind in KIND_ORDER:
            href = f'/deals/?kind={kind}'
            assert href in html, f'missing kind link: {href}'
            positions.append(html.index(href))
        assert positions == sorted(positions), 'kind links out of order'

    def test_each_card_carries_its_tagline(self, client):
        html = client.get('/').data.decode()
        for kind, tagline in TAGLINES.items():
            assert tagline in html, f'missing tagline for {kind}'

    def test_hiring_sections_still_present_below(self, client):
        """Phase 8: the old hiring-only sections below the hero are
        gone; the reframe sections are in their place. (The
        referrals spotlight heading is gated on featured needs
        existing, so it is absent on this empty homepage too.)"""
        html = client.get('/').data.decode()
        hero_pos = html.index('YOU FOUND THEM ON FACEBOOK.')
        for section in ('How it works', 'How you get paid',
                        'We are a new way to socialize and pay or '
                        'get paid'):
            assert section in html, f'missing section: {section}'
            assert html.index(section) > hero_pos, (
                f'{section} renders above the hero')
        for gone in ('Top Helpers', 'Featured Referral Needs',
                     'The human-reviewed hiring pledge',
                     'Referrals — our signature'):
            assert gone not in html, f'section should be gone: {gone}'


class TestKindNavigation:
    def test_desktop_dropdown_lists_kinds(self, client):
        html = client.get('/').data.decode()
        assert 'All deals' in html
        for kind in KIND_ORDER:
            assert f'/deals/?kind={kind}' in html

    def test_drawer_lists_kinds_as_sublinks(self, client):
        html = client.get('/').data.decode()
        assert 'id="drawerDeals"' in html
        assert 'drawer-sublink' in html

    def test_footer_lists_kinds_and_both_ways_line(self, client):
        html = client.get('/').data.decode()
        for kind in KIND_ORDER:
            assert f'/deals/?kind={kind}' in html
        assert ('Found it on Facebook? Pay safe here. '
                'Offering it? Get paid here.') in html
        # Legal column untouched.
        assert 'Privacy Policy' in html
        assert 'Terms of Service' in html

    def test_board_kind_filter(self, app, client, sample_user):
        gig = _make_deal(sample_user, kind='gig',
                         title='Gig deal for filter test')
        referral = _make_deal(sample_user, kind='referral',
                              title='Referral deal for filter test')
        html = client.get('/deals/?kind=gig').data.decode()
        assert gig.title in html
        assert referral.title not in html
        html = client.get('/deals/?kind=referral').data.decode()
        assert referral.title in html
        assert gig.title not in html


class TestProfileMoney:
    def test_money_card_empty_state(self, logged_in_user, sample_user):
        """No payouts, no Connect account: $0 totals, Not set up,
        setup CTA, the no-wallet explainer — and no cash-out."""
        html = logged_in_user.get('/profile/').data.decode()
        assert 'My money' in html
        assert 'There is no wallet on Paid2Match' in html
        assert 'Set up payouts' in html
        assert 'Not set up' in html
        assert 'See all my payouts' in html
        assert '/payments/payouts' in html
        assert 'Cash out' not in html
        assert 'Withdraw' not in html

    def test_money_card_totals_include_deal_payouts(
            self, app, logged_in_user, sample_user):
        deal = _make_deal(sample_user, kind='gig')
        paid = DealPayout(
            deal_id=deal.id, recipient_id=sample_user.id, kind='seller',
            gross_amount=Decimal('100'), platform_fee=Decimal('5'),
            amount=Decimal('91.96'), status='completed')
        pending = DealPayout(
            deal_id=deal.id, recipient_id=sample_user.id, kind='referral',
            gross_amount=Decimal('50'), platform_fee=Decimal('2.50'),
            amount=Decimal('45'), status='pending')
        db.session.add_all([paid, pending])
        db.session.commit()
        html = logged_in_user.get('/profile/').data.decode()
        assert '91.96' in html
        assert '45.00' in html

    def test_money_card_totals_include_referral_payout(
            self, app, logged_in_hunter, sample_user, sample_hunter,
            sample_bounty):
        match = Match(
            bounty_id=sample_bounty.id, hunter_id=sample_hunter.id,
            employer_id=sample_user.id)
        db.session.add(match)
        db.session.commit()
        payout = Payout(
            match_id=match.id, referrer_id=sample_hunter.id,
            bounty_id=sample_bounty.id, kind='referral',
            gross_amount=Decimal('1000'), platform_fee=Decimal('200'),
            amount=Decimal('560'), currency='cad', method='stripe',
            status='completed')
        db.session.add(payout)
        db.session.commit()
        html = logged_in_hunter.get('/profile/').data.decode()
        assert '560.00' in html

    def test_money_card_connect_ready(self, app, logged_in_user,
                                      sample_user):
        db.session.add(ConnectAccount(
            user_id=sample_user.id,
            stripe_account_id='acct_phase7_test',
            onboarding_status='complete',
            charges_enabled=True,
            payouts_enabled=True,
            details_submitted=True,
        ))
        db.session.commit()
        html = logged_in_user.get('/profile/').data.decode()
        assert 'Ready' in html
        assert 'Payout setup: ready' in html
        assert '/payments/connect' in html


def _meta_content(html, attr):
    """Content of the <meta property|name="attr" content="..."> tag."""
    m = re.search(rf'<meta (?:property|name)="{attr}" content="([^"]*)"',
                  html)
    assert m, f'missing meta tag: {attr}'
    return m.group(1)


class TestMetaDescriptions:
    def test_og_and_twitter_descriptions_translate(self, app, client):
        """SHOULD-1 (Phase 7 audit fix-round): the og/twitter
        descriptions wrap the both-ways line in _(), so a FR
        homepage carries the translated line in both tags — and
        the EN page still carries the English line in both.
        SEO update: the homepage og/twitter descriptions mirror
        the meta description, so both carry the positioning line
        first, then the both-ways line, translated."""
        fr_line = ("Trouvé sur Facebook ? N&#39;envoyez pas "
                   "d&#39;argent à l&#39;aveugle. Paid2Match est le "
                   "paiement sécurisé pour les recommandations, "
                   "services, biens et transactions de groupe sur "
                   "les réseaux sociaux — l&#39;argent ne bouge que "
                   "lorsque les deux parties confirment.")
        en_line = ('Found it on Facebook? Do not send money blind. '
                   'Paid2Match is the safe checkout for social '
                   'media referrals, gigs, goods and group deals '
                   '— money moves only when both sides confirm.')
        with client.session_transaction() as sess:
            sess['language'] = 'fr'
        from flask import g
        g.pop('_p2m_locale', None)
        if hasattr(g, '_flask_babel'):
            g._flask_babel.babel_locale = None
        html = client.get('/').data.decode()
        assert _meta_content(html, 'og:description') == fr_line
        assert _meta_content(html, 'twitter:description') == fr_line
        with client.session_transaction() as sess:
            sess['language'] = 'en'
        g.pop('_p2m_locale', None)
        if hasattr(g, '_flask_babel'):
            g._flask_babel.babel_locale = None
        html = client.get('/').data.decode()
        assert _meta_content(html, 'og:description') == en_line
        assert _meta_content(html, 'twitter:description') == en_line
