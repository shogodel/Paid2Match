"""Front-door tests: draft-first posting, picture-first setup, open gates.

Move 1 — a logged-out visitor can open /needs/post, fill it in, and on
submit is sent to sign in; the draft survives the OAuth round-trip in the
signed-cookie session and the form comes back pre-filled.
Move 2 — profile setup is picture first, then display name, then type;
everything else sits behind one "Add more (optional)" collapse.
Move 3 — logged-out visitors can READ the feed, spaces, needs board,
need pages, public profiles and post pages; every write action still
redirects to sign-in, and private profiles stay hidden.
"""
from werkzeug.security import generate_password_hash

from extensions import db
from models.bounty import Bounty
from models.post import Post
from models.profile import Profile
from models.space import Space
from models.user import User

FREE_NEED = {
    'title': 'A Brand New Free Bounty For Testing Purposes',
    'description': 'This is a detailed description for a free bounty that should pass all validations and be created successfully as an open bounty.',
    'bounty_type': 'recruitment',
    'bounty_direction': 'seeking_opportunity',
    'reward_amount': '0',
    'is_free': '1',
}


def _bounty_count(app):
    with app.app_context():
        return Bounty.query.count()


def _fresh_user(app, email='newbie@example.com'):
    """A user with no profile yet — the setup flow's real audience."""
    with app.app_context():
        user = User(
            email=email,
            full_name='New Person',
            password_hash=generate_password_hash('NewPass123!'),
            role='user',
            is_active=True,
            email_verified=True,
        )
        db.session.add(user)
        db.session.commit()
        db.session.refresh(user)
        return user


def _make_space(app, owner, slug='test-space'):
    with app.app_context():
        space = Space(
            slug=slug, name='Test Space', description='A space to read.',
            icon='layers', owner_id=owner.id, is_paid=False,
        )
        db.session.add(space)
        db.session.commit()
        db.session.refresh(space)
        return space


class TestDraftFirstPosting:
    def test_anonymous_get_post_form_renders(self, client, app):
        r = client.get('/needs/post')
        assert r.status_code == 200
        html = r.data.decode()
        assert 'Sign in to publish' in html
        assert 'name="title"' in html
        assert _bounty_count(app) == 0

    def test_how_it_works_sidebar_is_theme_aware(self, client):
        # The "How it works" sidebar used a hardcoded bg-light card, which
        # rendered light-on-light (unreadable) in dark mode. .card alone
        # uses the theme-aware --p2m-surface background.
        r = client.get('/needs/post')
        assert r.status_code == 200
        html = r.data.decode()
        assert 'How it works' in html
        assert 'card bg-light' not in html

    def test_anonymous_post_valid_draft_redirects_to_login(self, client, app):
        r = client.post('/needs/post', data=FREE_NEED, follow_redirects=False)
        assert r.status_code == 302
        assert '/auth/login' in r.location
        # next=/needs/post?draft=1 arrives URL-encoded inside the param.
        assert 'draft%3D1' in r.location
        assert _bounty_count(app) == 0
        with client.session_transaction() as sess:
            draft = sess.get('need_draft')
        assert draft is not None
        assert draft['title'] == FREE_NEED['title']
        assert draft['is_free'] is True

    def test_anonymous_post_invalid_draft_renders_errors(self, client, app):
        bad = dict(FREE_NEED, title='x')
        r = client.post('/needs/post', data=bad, follow_redirects=False)
        assert r.status_code == 200
        assert _bounty_count(app) == 0
        with client.session_transaction() as sess:
            assert 'need_draft' not in sess

    def test_draft_round_trip(self, client, app, sample_user, login_as):
        client.post('/needs/post', data=FREE_NEED, follow_redirects=False)
        login_as(client, sample_user.email)
        r = client.get('/needs/post?draft=1')
        assert r.status_code == 200
        html = r.data.decode()
        assert FREE_NEED['title'] in html
        assert 'You are signed in' in html
        with client.session_transaction() as sess:
            assert 'need_draft' not in sess
        r = client.post('/needs/post', data=FREE_NEED, follow_redirects=False)
        assert r.status_code == 302
        assert '/needs/' in r.location
        with app.app_context():
            bounty = Bounty.query.filter_by(
                title=FREE_NEED['title']).first()
        assert bounty is not None
        assert bounty.poster_id == sample_user.id

    def test_draft_without_signin_creates_nothing(self, client, app):
        # The draft sits in the session only — no row, no Stripe call.
        client.post('/needs/post', data=FREE_NEED, follow_redirects=False)
        assert _bounty_count(app) == 0


class TestPictureFirstSetup:
    def test_setup_get_picture_first(self, client, app, login_as):
        user = _fresh_user(app)
        login_as(client, user.email)
        r = client.get('/profile/setup')
        assert r.status_code == 200
        html = r.data.decode()
        i_photo = html.index('1. Add your photo')
        i_name = html.index('2. Your display name')
        i_type = html.index('3. What are you?')
        assert i_photo < i_name < i_type
        assert 'Add more (optional)' in html
        for field in ('profile_type', 'display_name', 'handle', 'headline',
                      'bio', 'location', 'company_name', 'skills', 'website',
                      'linkedin_url', 'github_url', 'twitter_handle',
                      'instagram_url', 'facebook_url', 'tiktok_url',
                      'youtube_url', 'remote_ok', 'relocation_assistance',
                      'avatar'):
            assert f'name="{field}"' in html, f'missing field {field}'

    def test_setup_post_minimal_creates_profile(self, client, app, login_as):
        user = _fresh_user(app)
        login_as(client, user.email)
        r = client.post('/profile/setup', data={
            'profile_type': 'independent',
            'display_name': 'New Person',
        }, follow_redirects=False)
        assert r.status_code == 302
        assert '/needs/' in r.location
        with app.app_context():
            profile = Profile.query.filter_by(user_id=user.id).first()
        assert profile is not None
        assert profile.display_name == 'New Person'
        assert profile.profile_type == 'independent'
        assert not profile.headline
        assert not profile.bio
        assert not profile.location
        assert not profile.skills
        assert not profile.website
        assert profile.avatar_url is None

    def test_setup_still_requires_login(self, client):
        r = client.get('/profile/setup')
        assert r.status_code == 302
        assert '/auth/login' in r.location


class TestOpenGates:
    def test_anonymous_feed_reads(self, client, sample_post):
        r = client.get('/social/feed')
        assert r.status_code == 200
        html = r.data.decode()
        assert sample_post.body in html
        assert 'composer-card' not in html
        assert 'new-posts-pill' not in html
        assert 'Sign in to post, refer and get paid.' in html

    def test_anonymous_spaces_and_space_page(self, client, app, sample_user):
        space = _make_space(app, sample_user)
        r = client.get('/social/spaces')
        assert r.status_code == 200
        assert 'Test Space' in r.data.decode()
        r = client.get(f'/social/spaces/{space.slug}')
        assert r.status_code == 200
        assert 'Test Space' in r.data.decode()

    def test_anonymous_people_and_search(self, client, sample_user):
        r = client.get('/social/people')
        assert r.status_code == 200
        assert 'Test User' in r.data.decode()
        r = client.get('/social/search?q=Test')
        assert r.status_code == 200

    def test_anonymous_needs_board_and_detail(self, client, sample_bounty):
        r = client.get('/needs/')
        assert r.status_code == 200
        assert sample_bounty.title in r.data.decode()
        r = client.get(f'/needs/{sample_bounty.url_slug}')
        assert r.status_code == 200
        assert sample_bounty.title in r.data.decode()

    def test_anonymous_post_page(self, client, sample_post):
        r = client.get(f'/social/posts/{sample_post.id}')
        assert r.status_code == 200
        assert sample_post.body in r.data.decode()

    def test_anonymous_public_profile(self, client, sample_user):
        assert sample_user.handle
        r = client.get(f'/profile/{sample_user.handle}')
        assert r.status_code == 200
        assert 'Test User' in r.data.decode()

    def test_anonymous_private_profile_redirects(self, client, app,
                                                sample_user):
        with app.app_context():
            profile = Profile.query.filter_by(
                user_id=sample_user.id).first()
            profile.privacy_level = 2
            db.session.commit()
        r = client.get(f'/profile/{sample_user.handle}',
                       follow_redirects=False)
        assert r.status_code == 302
        assert r.location.endswith('/')

    def test_anonymous_write_actions_redirect_to_login(self, client,
                                                      sample_post):
        for url in (f'/social/posts/{sample_post.id}/like',
                    f'/social/posts/{sample_post.id}/comment',
                    '/social/posts/new'):
            r = client.post(url, data={}, follow_redirects=False)
            assert r.status_code == 302, url
            assert '/auth/login' in r.location, url

    def test_anonymous_homepage_nav_and_tab_bar(self, client):
        r = client.get('/')
        assert r.status_code == 200
        html = r.data.decode()
        assert 'Needs' in html
        assert '/needs/' in html
        assert 'bottom-tabbar' in html
        assert 'Login' in html
        assert 'tab-post' not in html
