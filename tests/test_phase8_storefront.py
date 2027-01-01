"""Phase 8 — storefront finish: audit fixes, homepage reframe,
zero-stat hiding, palette, how-it-works, group-admin clarity.

Commit 1 (audit fixes): /login redirect, /about page, sign-in
copy (Google/GitHub only), "escrow" removed from all
user-facing copy, terms fee math rewritten to the live model.
"""
import pytest


def _make_secured_bounty(app, sample_user):
    from models.bounty import Bounty
    from extensions import db
    with app.app_context():
        bounty = Bounty(
            poster_id=sample_user.id,
            title='Phase8 Secured Need XYZ',
            description='A detailed description for this test bounty, long enough to pass any validation.',
            bounty_type='recruitment',
            bounty_direction='seeking_opportunity',
            reward_amount=5000,
            status='open',
            payment_status='secured',
            location='Montreal',
        )
        db.session.add(bounty)
        db.session.commit()
        db.session.refresh(bounty)
        return bounty


class TestPhase8LoginAndAbout:
    def test_login_redirects_to_auth_login(self, client):
        r = client.get('/login', follow_redirects=False)
        assert r.status_code == 302
        assert r.headers['Location'].endswith('/auth/login')

    def test_about_page_renders(self, client):
        r = client.get('/about')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'A new way to socialize' in body
        assert 'Find it' in body
        assert 'Pay safe' in body
        assert 'Payments are powered by Stripe Connect' in body
        # 2026-12-31: explicit disclaimer is required copy; only
        # 'not an escrow' may appear, never an escrow claim.
        assert 'software, not an escrow service' in body.lower()
        assert body.lower().count('escrow') == body.lower().count('not an escrow')


class TestPhase8SignInCopy:
    def test_help_signin_copy(self, client):
        r = client.get('/help')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Google or GitHub' in body
        assert 'Facebook, or LinkedIn' not in body

    def test_terms_signin_copy(self, client):
        r = client.get('/terms')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Google, GitHub, Facebook, or LinkedIn' not in body
        assert 'Google or GitHub' in body

    def test_privacy_signin_copy(self, client):
        r = client.get('/privacy')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Google, GitHub, Facebook, or LinkedIn' not in body

    def test_cookie_policy_signin_copy(self, client):
        r = client.get('/cookie-policy')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Continue with Facebook' not in body


class TestPhase8NoEscrowCopy:
    def test_no_escrow_in_legal_and_help(self, client):
        for path in ['/help', '/terms', '/privacy', '/cookie-policy']:
            r = client.get(path)
            assert r.status_code == 200
            body = r.data.decode().lower()
            assert body.count('escrow') == body.count('not an escrow'), path

    def test_bounty_detail_og_no_escrow(self, client, app, sample_user):
        bounty = _make_secured_bounty(app, sample_user)
        r = client.get(f'/needs/{bounty.url_slug}')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'escrow' not in body.lower()
        assert 'Reward held by Stripe' in body

    def test_feed_composer_no_escrow(self, logged_in_user):
        r = logged_in_user.get('/social/feed')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'escrow a bounty' not in body.lower()
        assert 'secure a bounty' in body.lower()


class TestPhase8HomepageReframe:
    """Phase 8 commit 2: homepage is fully new — the explainer
    is in, the zero-stat sections are hidden while empty, the
    hiring pledge band is gone (one line in the referrals
    spotlight instead)."""

    def test_homepage_empty_hides_zero_sections(self, client):
        r = client.get('/')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'How it works' in body
        assert 'PEER-TO-PEER SOCIAL PAYMENTS' in body
        assert 'All payments secured with Stripe Connect' in body
        assert 'Four steps. No blind payments.' in body
        assert 'Pay someone safe' in body
        assert 'Get paid safe' in body
        assert 'Top Helpers' not in body
        assert 'No helpers yet' not in body
        assert 'Referrals — our signature' not in body
        assert 'No referral needs yet' not in body
        assert 'The human-reviewed hiring pledge' not in body
        assert 'Post a Referral Need' not in body

    def test_homepage_with_content_shows_sections(
            self, client, app, sample_user):
        from models.profile import Profile
        from extensions import db
        _make_secured_bounty(app, sample_user)
        with app.app_context():
            profile = Profile.query.filter_by(
                user_id=sample_user.id).first()
            profile.helped_count = 2
            profile.karma = 40
            db.session.commit()
        r = client.get('/')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Top Helpers' in body
        assert 'Referrals — our signature' in body
        assert 'Phase8 Secured Need XYZ' in body
        assert 'See who pledged' in body


class TestPhase8Palette:
    """Phase 8 commit 3: profile + posting pages use the full
    palette — one accent color per card/section, not
    terracotta everywhere."""

    def test_profile_cards_have_accents(self, logged_in_user):
        r = logged_in_user.get('/profile/')
        assert r.status_code == 200
        body = r.data.decode()
        for cls in ['card-accent-gold', 'card-accent-teal',
                    'card-accent-olive', 'card-accent-plum',
                    'card-accent-honey', 'card-accent-rose',
                    'card-accent-green']:
            assert cls in body, cls

    def test_post_need_headers_are_colored(self, logged_in_user):
        r = logged_in_user.get('/needs/post')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'card-header-navy' in body
        assert 'card-header-olive' in body
        assert 'card-header-gold' in body
        assert 'alert-brand' in body

    def test_post_deal_uses_brand_alerts(self, logged_in_user):
        r = logged_in_user.get('/deals/post')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'alert-brand' in body
        assert 'card-accent-teal' in body
        assert 'alert-info' not in body

    def test_palette_css_defines_new_classes(self, client):
        r = client.get('/static/css/main.css')
        assert r.status_code == 200
        css = r.data.decode()
        for cls in ['.card-header-navy', '.card-header-gold',
                    '.card-accent-gold', '.card-accent-teal',
                    '.alert-brand']:
            assert cls in css, cls


def _make_group(app, admin, code='phase8test', referrer_share_pct=80):
    from models.group import Group
    from extensions import db
    with app.app_context():
        group = Group(
            name='Phase8 Test Group',
            facebook_url='https://www.facebook.com/groups/phase8-test',
            admin_id=admin.id,
            code=code,
            referrer_share_pct=referrer_share_pct,
        )
        db.session.add(group)
        db.session.commit()
        db.session.refresh(group)
        return group


class TestPhase8HelpAndAdminClarity:
    """Phase 8 commit 4: help explains the whole model, the
    post-a-deal page shows the explainer, and a group admin
    sees their power in one glance."""

    def test_help_explains_whole_model(self, client):
        r = client.get('/help')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'How Paid2Match works' in body
        assert 'How you get paid' in body
        assert 'IF YOU RUN A GROUP' in body
        assert 'Your group, your rules' in body
        assert 'gigs, goods for sale' in body
        assert 'milestone jobs' in body
        # Audit fix: the 3% fee is NOT charged on every kind — only
        # pooled kinds pay it as a fee; milestone steps hold an
        # extra 3% that comes back. The old blanket sentence must
        # never come back.
        assert ('On group buys, paid events and collections, the '
                'buyer also pays a 3 percent transaction fee.') in body
        assert ('On milestone jobs, each step is authorized with an '
                'extra 3 percent that is released once the step is '
                'confirmed.') in body
        assert 'The buyer pays the price, plus 3 percent.' not in body
        assert '3 days for gigs and milestone steps' in body
        assert 'founding referrer' in body
        # Re-audit LOW: no "always keeps 5%" anywhere on this page
        # (false for founding referrers, who give the platform 0%).
        assert 'always keeps' not in body

    def test_settings_signin_names_google_github_only(
            self, logged_in_user):
        # Audit fix: the settings page must not promise
        # Facebook/LinkedIn sign-in (switched off).
        r = logged_in_user.get('/auth/settings')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Signed in with Google or GitHub?' in body
        assert 'Facebook or LinkedIn' not in body

    def test_post_deal_shows_explainer(self, logged_in_user):
        r = logged_in_user.get('/deals/post')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'How a deal works' in body
        assert 'Find it' in body

    def test_group_space_shows_admin_card(
            self, logged_in_user, app, sample_user):
        group = _make_group(app, sample_user)
        r = logged_in_user.get(f'/join/{group.code}/space')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'How this group works' in body
        assert 'You run this group' in body
        assert 'You set the split' in body
        assert 'You settle disputes' in body
        assert 'Platform keeps 5%' in body

    def test_group_settings_shows_split_bar(
            self, logged_in_user, app, sample_user):
        group = _make_group(app, sample_user)
        r = logged_in_user.get(f'/join/{group.code}/settings')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Split: referrer 80%' in body
        assert 'You also settle disputes' in body
        # The bar widths are the test, not just the label: a
        # wrong-widths bug must fail here.
        assert 'width: 80%;' in body
        assert 'width: 15%;' in body
        assert 'width: 5%;' in body
        # Re-audit LOW: no "always keeps 5%" on this page either.
        assert 'always keeps' not in body

    def test_group_settings_split_bar_non_default(
            self, logged_in_user, app, sample_user):
        # Same bar at a non-default split: 60/35/5 sums to 100.
        group = _make_group(app, sample_user, code='phase8b',
                            referrer_share_pct=60)
        r = logged_in_user.get(f'/join/{group.code}/settings')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Split: referrer 60%' in body
        assert 'width: 60%;' in body
        assert 'width: 35%;' in body
        assert 'width: 5%;' in body

    def test_group_bounty_detail_no_always_keeps(
            self, client, app, sample_user, second_user, login_as):
        # Third "always keeps" fragment lives on the group bounty
        # detail page (shared msgid with post-a-need + refer form).
        # It only renders for a logged-in viewer who is not the
        # poster, so log in as the second user.
        from models.bounty import Bounty
        from extensions import db
        group = _make_group(app, sample_user)
        with app.app_context():
            bounty = Bounty(
                poster_id=sample_user.id,
                title='Group Bounty For Always-Keeps Check',
                description='A group need created to check the split '
                            'line renders without "always". Detailed '
                            'enough to pass validation.',
                bounty_type='recruitment',
                bounty_direction='seeking_opportunity',
                reward_amount=100,
                status='open',
                payment_status='secured',
                location='Remote',
                success_criteria='Candidate accepts offer.',
                group_id=group.id,
                referrer_share_pct=80,
            )
            db.session.add(bounty)
            db.session.commit()
            db.session.refresh(bounty)
            slug = bounty.url_slug
        login_as(client, 'second@example.com')
        r = client.get(f'/needs/{slug}')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Paid2Match keeps' in body
        assert 'always keeps' not in body
