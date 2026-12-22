"""SEO tests — robots.txt and the dynamic sitemap.xml.

The sitemap must list exactly what a stranger can actually see:
public static pages, seeded spaces, open publicly-visible needs
(the board's own filter), public handle profiles, and public posts.
Login-gated areas, private profiles, expired needs, unsecured paid
needs, and posts linked to them must never appear.
"""
from datetime import datetime, timedelta, timezone
import json
import re

from werkzeug.security import generate_password_hash

from extensions import db
from models.bounty import Bounty
from models.deal import Deal
from models.post import Post
from models.profile import Profile
from models.space import seed_spaces
from models.user import User


def _make_user(email, full_name, privacy_level=0, with_profile=True):
    """Create a user (handle auto-generated from full_name) with an
    optional profile at the given privacy level."""
    user = User(
        email=email,
        full_name=full_name,
        password_hash=generate_password_hash('TestPass123!'),
        role='user',
        is_active=True,
        email_verified=True,
    )
    db.session.add(user)
    db.session.flush()
    if with_profile:
        profile = Profile(
            user_id=user.id,
            profile_type='independent',
            display_name=full_name,
            privacy_level=privacy_level,
        )
        db.session.add(profile)
    db.session.commit()
    db.session.refresh(user)
    return user


def _make_bounty(poster_id, title, reward_amount=None,
                 payment_status='unsecured', deadline=None,
                 status='open', is_free=False):
    bounty = Bounty(
        poster_id=poster_id,
        title=title,
        description='A test bounty for the sitemap.',
        bounty_type='recruitment',
        bounty_direction='seeking_opportunity',
        reward_amount=reward_amount,
        payment_status=payment_status,
        deadline=deadline,
        status=status,
        is_free=is_free,
        location='Laval, QC',
    )
    db.session.add(bounty)
    db.session.commit()
    db.session.refresh(bounty)
    return bounty


def _make_post(author_id, body='A public test post.', bounty_id=None,
               is_hidden=False):
    post = Post(
        author_id=author_id,
        post_type='update',
        body=body,
        bounty_id=bounty_id,
        is_hidden=is_hidden,
    )
    db.session.add(post)
    db.session.commit()
    db.session.refresh(post)
    return post


def _make_deal(poster, kind='gig', price=100, status='held',
               payment_status='secured', **kwargs):
    """Mirror of the helper in test_deals.py (kept local so this
    file stays self-contained)."""
    deal = Deal(
        kind=kind,
        poster_id=poster.id,
        title=kwargs.pop('title', 'Fix my leaking tap'),
        description=kwargs.pop(
            'description', 'A plumber is needed to fix a leaking tap.'),
        category=kwargs.pop('category', 'home_services'),
        price=price,
        status=status,
        payment_status=payment_status,
        stripe_payment_intent=(
            'pi_deal_test' if payment_status == 'secured' else None),
        **kwargs,
    )
    db.session.add(deal)
    db.session.commit()
    db.session.refresh(deal)
    return deal


def _meta_content(html, name):
    """Content of <meta name="<name>" ...>, or None."""
    m = re.search(r'<meta name="%s" content="([^"]*)"' % name, html)
    return m.group(1) if m else None


def _canonical(html):
    m = re.search(r'<link rel="canonical" href="([^"]*)"', html)
    return m.group(1) if m else None


def _json_ld(html):
    m = re.search(
        r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    assert m, 'no JSON-LD block in page head'
    return json.loads(m.group(1))


def _sitemap(client):
    resp = client.get('/sitemap.xml')
    assert resp.status_code == 200
    assert resp.content_type.startswith('application/xml')
    return resp.get_data(as_text=True)


class TestRobotsTxt:
    def test_robots_txt_served(self, client):
        resp = client.get('/robots.txt')
        assert resp.status_code == 200
        assert resp.content_type.startswith('text/plain')
        body = resp.get_data(as_text=True)
        assert 'Sitemap: https://paid2match.work/sitemap.xml' in body
        for disallowed in (
            '/admin/', '/auth/', '/messages/', '/payments/',
            '/profile/linked', '/profile/setup', '/profile/edit',
            '/social/notifications',
            '/social/analytics', '/referrals/', '/stakes/',
            '/video-vouches/', '/needs/post', '/deals/post',
            '/social/posts/new', '/wins/new/', '/intros/new',
            '/digest/unsubscribe', '/offline',
        ):
            assert f'Disallow: {disallowed}' in body


class TestSitemapStaticUrls:
    def test_static_urls_and_seeded_spaces(self, client, app):
        with app.app_context():
            seed_spaces()
            db.session.commit()
        body = _sitemap(client)
        assert '<loc>https://paid2match.work/</loc>' in body
        for path in (
            '/needs/', '/wins/', '/pledge/', '/intros/',
            '/social/spaces', '/social/people',
            '/social/spaces/tech', '/social/spaces/trades',
            '/social/spaces/montreal',
        ):
            assert f'https://paid2match.work{path}' in body

    def test_no_private_or_legacy_urls(self, client, app):
        with app.app_context():
            seed_spaces()
            db.session.commit()
            user = _make_user('pub@example.com', 'Public Person')
        body = _sitemap(client)
        for forbidden in ('/admin/', '/auth/', '/messages/', '/bounties/'):
            assert forbidden not in body
        # Handles are listed; UUIDs never are.
        assert f'/profile/{user.handle}' in body
        assert f'/profile/{user.id}' not in body


class TestSitemapNeeds:
    def test_lists_open_secured_need(self, client, app):
        with app.app_context():
            user = _make_user('poster@example.com', 'Poster Person')
            bounty = _make_bounty(
                user.id, 'Need a plumber in Laval',
                reward_amount=500, payment_status='secured',
            )
            slug = bounty.url_slug
        body = _sitemap(client)
        assert f'https://paid2match.work/needs/{slug}' in body

    def test_lists_open_free_need(self, client, app):
        with app.app_context():
            user = _make_user('free@example.com', 'Free Poster')
            bounty = _make_bounty(
                user.id, 'Community help wanted in Laval',
                reward_amount=None, is_free=True,
            )
            slug = bounty.url_slug
        body = _sitemap(client)
        assert f'https://paid2match.work/needs/{slug}' in body

    def test_excludes_expired_need(self, client, app):
        with app.app_context():
            user = _make_user('old@example.com', 'Old Poster')
            bounty = _make_bounty(
                user.id, 'Expired need nobody should see',
                reward_amount=500, payment_status='secured',
                deadline=datetime.now(timezone.utc) - timedelta(days=1),
            )
            slug = bounty.url_slug
        body = _sitemap(client)
        assert f'/needs/{slug}' not in body

    def test_excludes_unsecured_paid_need(self, client, app):
        with app.app_context():
            user = _make_user('unsec@example.com', 'Unsecured Poster')
            bounty = _make_bounty(
                user.id, 'Unsecured paid need in Laval',
                reward_amount=500, payment_status='unsecured',
            )
            slug = bounty.url_slug
        body = _sitemap(client)
        assert f'/needs/{slug}' not in body


class TestSitemapProfiles:
    def test_lists_public_handle_profile(self, client, app):
        with app.app_context():
            user = _make_user('handle@example.com', 'Handle Person')
        body = _sitemap(client)
        assert f'https://paid2match.work/profile/{user.handle}' in body

    def test_excludes_private_profile(self, client, app):
        with app.app_context():
            user = _make_user(
                'private@example.com', 'Private Person',
                privacy_level=2,
            )
        body = _sitemap(client)
        assert f'/profile/{user.handle}' not in body

    def test_excludes_user_without_profile(self, client, app):
        with app.app_context():
            user = _make_user(
                'noprofile@example.com', 'No Profile',
                with_profile=False,
            )
        body = _sitemap(client)
        assert f'/profile/{user.handle}' not in body


class TestSitemapPosts:
    def test_lists_public_post(self, client, app):
        with app.app_context():
            user = _make_user('author@example.com', 'Author Person')
            post = _make_post(user.id)
            post_id = post.id
        body = _sitemap(client)
        assert f'https://paid2match.work/social/posts/{post_id}' in body

    def test_excludes_hidden_post(self, client, app):
        with app.app_context():
            user = _make_user('hidden@example.com', 'Hidden Author')
            post = _make_post(user.id, is_hidden=True)
            post_id = post.id
        body = _sitemap(client)
        assert f'/social/posts/{post_id}' not in body

    def test_excludes_post_linked_to_unsecured_bounty(self, client, app):
        with app.app_context():
            user = _make_user('linked@example.com', 'Linked Author')
            bounty = _make_bounty(
                user.id, 'Unsecured paid need for a post',
                reward_amount=500, payment_status='unsecured',
            )
            post = _make_post(user.id, bounty_id=bounty.id)
            post_id = post.id
        body = _sitemap(client)
        assert f'/social/posts/{post_id}' not in body

    def test_lists_post_linked_to_secured_bounty(self, client, app):
        with app.app_context():
            user = _make_user('seclink@example.com', 'Secured Author')
            bounty = _make_bounty(
                user.id, 'Secured need for a post',
                reward_amount=500, payment_status='secured',
            )
            post = _make_post(user.id, bounty_id=bounty.id)
            post_id = post.id
        body = _sitemap(client)
        assert f'https://paid2match.work/social/posts/{post_id}' in body


class TestMetaTags:
    """Per-page head tags: title, meta description, canonical,
    JSON-LD and og:locale (SEO update 2026-12-09)."""

    def test_homepage_title_description_canonical(self, client):
        resp = client.get('/')
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert ('<title>Paid2Match — Safe Checkout for Facebook '
                'Referrals &amp; Deals</title>') in body
        desc = _meta_content(body, 'description')
        assert desc and 'Do not send money blind' in desc
        assert _canonical(body) == 'http://localhost/'
        assert _meta_content(body, 'robots') == 'index, follow'

    def test_canonical_strips_query_string(self, client):
        body = client.get('/?utm_source=facebook&kind=gig')
        assert body.status_code == 200
        assert _canonical(body.get_data(as_text=True)) == 'http://localhost/'

    def test_need_detail_meta_description(self, client, app):
        with app.app_context():
            user = _make_user('needmeta@example.com', 'Need Meta')
            bounty = _make_bounty(
                user.id, 'Need a plumber in Laval',
                reward_amount=500, payment_status='secured',
            )
            slug = bounty.url_slug
        body = client.get(f'/needs/{slug}').get_data(as_text=True)
        desc = _meta_content(body, 'description')
        assert desc and 'Reward held by Stripe' in desc
        assert _canonical(body) == f'http://localhost/needs/{slug}'

    def test_deal_detail_meta_description(self, client, app):
        with app.app_context():
            user = _make_user('dealmeta@example.com', 'Deal Meta')
            deal = _make_deal(user, title='Fix my leaking tap')
            slug = deal.url_slug
        body = client.get(f'/deals/{slug}').get_data(as_text=True)
        desc = _meta_content(body, 'description')
        assert desc and 'Fix my leaking tap' in desc
        assert desc and 'Protected deal on Paid2Match' in desc
        assert _canonical(body) == f'http://localhost/deals/{slug}'

    def test_space_meta_description(self, client, app):
        with app.app_context():
            seed_spaces()
            db.session.commit()
        body = client.get('/social/spaces/tech').get_data(as_text=True)
        desc = _meta_content(body, 'description')
        assert desc and 'Developers, designers, and IT folks' in desc

    def test_profile_meta_description_from_bio(self, client, app):
        with app.app_context():
            user = _make_user('biometa@example.com', 'Bio Person')
            profile = Profile.query.filter_by(user_id=user.id).first()
            profile.bio = 'Plumber in Laval with twenty years of experience.'
            db.session.commit()
            handle = user.handle
        body = client.get(f'/profile/{handle}').get_data(as_text=True)
        desc = _meta_content(body, 'description')
        assert desc and 'Plumber in Laval' in desc

    def test_json_ld_organization_and_website(self, client):
        data = _json_ld(client.get('/').get_data(as_text=True))
        graph = {item.get('@type'): item for item in data['@graph']}
        org = graph['Organization']
        assert org['name'] == 'Paid2Match'
        assert org['url'] == 'https://paid2match.work'
        assert 'https://www.youtube.com/@paid2match' in org['sameAs']
        assert 'https://www.instagram.com/paid2match/' in org['sameAs']
        assert 'https://www.facebook.com/groups/2023599171655032/' \
            in org['sameAs']
        assert graph['WebSite']['url'] == 'https://paid2match.work'

    def test_og_locale(self, client):
        body = client.get('/').get_data(as_text=True)
        assert '<meta property="og:locale" content="en_US">' in body
        assert '<meta property="og:locale:alternate" content="fr_CA">' in body
        assert '<meta property="og:locale:alternate" content="es_ES">' in body


class TestRobotsMeta:
    """The meta robots tag: private pages noindex, public index."""

    def test_login_page_noindex(self, client):
        resp = client.get('/auth/login')
        assert resp.status_code == 200
        assert _meta_content(
            resp.get_data(as_text=True), 'robots') == 'noindex, nofollow'

    def test_admin_page_noindex(self, client, logged_in_admin):
        resp = client.get('/admin/')
        assert resp.status_code == 200
        assert _meta_content(
            resp.get_data(as_text=True), 'robots') == 'noindex, nofollow'

    def test_messages_noindex(self, client, logged_in_user):
        resp = client.get('/messages/')
        assert resp.status_code == 200
        assert _meta_content(
            resp.get_data(as_text=True), 'robots') == 'noindex, nofollow'

    def test_404_noindex(self, client):
        resp = client.get('/no-such-page-anywhere')
        assert resp.status_code == 404
        assert _meta_content(
            resp.get_data(as_text=True), 'robots') == 'noindex, nofollow'

    def test_private_profile_redirects_not_indexable(self, client, app):
        with app.app_context():
            user = _make_user(
                'privmeta@example.com', 'Private Meta', privacy_level=2)
            handle = user.handle
        resp = client.get(f'/profile/{handle}')
        # Strangers never see the page at all — they are bounced
        # to the homepage, so there is no indexable content here.
        assert resp.status_code == 302


class TestSitemapSeoUpdate:
    """Sitemap additions from the SEO update: new static URLs,
    public deals, and lastmod on dated entries."""

    def test_new_static_urls(self, client):
        body = _sitemap(client)
        for path in ('/about', '/help', '/deals/', '/terms',
                     '/privacy', '/cookie-policy'):
            assert f'https://paid2match.work{path}' in body

    def test_lists_public_deal(self, client, app):
        with app.app_context():
            user = _make_user('sitemapdeal@example.com', 'Sitemap Deal')
            deal = _make_deal(user)
            slug = deal.url_slug
        body = _sitemap(client)
        assert f'https://paid2match.work/deals/{slug}' in body

    def test_excludes_unsecured_deal(self, client, app):
        with app.app_context():
            user = _make_user('unsecdeal@example.com', 'Unsecured Deal')
            deal = _make_deal(user, payment_status='unsecured')
            slug = deal.url_slug
        body = _sitemap(client)
        assert f'/deals/{slug}' not in body

    def test_lastmod_on_dated_entries(self, client, app):
        with app.app_context():
            user = _make_user('lastmod@example.com', 'Lastmod Person')
            bounty = _make_bounty(
                user.id, 'Lastmod need here',
                reward_amount=500, payment_status='secured',
            )
            slug = bounty.url_slug
        body = _sitemap(client)
        assert re.search(
            r'<loc>https://paid2match\.work/needs/' + re.escape(slug) +
            r'</loc><changefreq>weekly</changefreq><priority>0\.8</priority>'
            r'<lastmod>20\d\d-\d\d-\d\d</lastmod>', body)
