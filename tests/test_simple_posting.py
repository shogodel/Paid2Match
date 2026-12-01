"""Dead-simple posting tests (2026-11-30).

The feed composer no longer asks the user to pick a post type up
front: a plain post is always a Discussion (post_type "update"),
the photo button lives in the composer, and the referral-need flow
(title / Free-vs-Paid / bounty / location) only appears behind the
"Referral need" toggle. The full New post page stays for editing
posts and as a "More options" overflow.
"""
import io

from extensions import db
from models.bounty import Bounty
from models.post import Post

JSON_HEADERS = {
    'X-Requested-With': 'XMLHttpRequest',
    'Accept': 'application/json',
}


class TestSimpleComposer:
    def test_simple_post_body_only_saves_as_discussion(
            self, app, client, logged_in_user):
        """A body-only composer post needs no type choice: it saves
        as a Discussion (update), with no bounty and no photo."""
        r = client.post(
            '/social/posts/new',
            data={'post_type': 'update', 'body': 'Just sharing a win.'},
            headers=JSON_HEADERS)
        assert r.status_code == 200
        assert r.json['ok'] is True
        assert 'Just sharing a win.' in r.json['html']
        with app.app_context():
            post = db.session.get(Post, r.json['post_id'])
            assert post is not None
            assert post.post_type == 'update'
            assert post.bounty_id is None
            assert post.photo_url is None

    def test_composer_ajax_photo_upload_serves(
            self, app, client, logged_in_user, tmp_path):
        """The composer's photo button sends the photo with the AJAX
        submit: the photo is saved and served, and the returned card
        shows it."""
        app.config['POST_UPLOAD_FOLDER'] = str(tmp_path / 'posts')
        r = client.post(
            '/social/posts/new',
            data={
                'post_type': 'update',
                'body': 'A photo from the composer.',
                'photo': (io.BytesIO(b'fake-png-bytes'), 'pic.png'),
            },
            headers=JSON_HEADERS)
        assert r.status_code == 200
        assert r.json['ok'] is True
        assert 'post-photo' in r.json['html']
        with app.app_context():
            post = db.session.get(Post, r.json['post_id'])
            assert post.photo_url is not None
            assert post.photo_url.startswith('/uploads/posts/')
            photo_url = post.photo_url
        get = client.get(photo_url)
        assert get.status_code == 200
        assert get.data == b'fake-png-bytes'

    def test_feed_composer_has_no_type_chips(self, client, logged_in_user):
        """The rendered composer shows the text box, the photo button
        and the referral-need toggle — no five-chip type picker, and
        no 'Visible to the whole network' label."""
        html = client.get('/social/feed').data.decode()
        assert 'id="composer-photo"' in html
        assert 'id="composer-need-btn"' in html
        assert 'id="composer-simple-btn"' in html
        assert 'More options' in html
        assert 'data-post-type' not in html
        assert 'Visible to the whole network' not in html

    def test_full_new_post_page_still_renders(
            self, client, logged_in_user):
        """The standalone page stays as the 'More options' overflow:
        it still renders with all its fields."""
        r = client.get('/social/posts/new')
        assert r.status_code == 200
        assert 'New post' in r.data.decode()
        assert 'name="title"' in r.data.decode()

    def test_edit_post_page_still_renders(
            self, client, logged_in_user, sample_post):
        """Editing still uses the full page: it renders with the
        post's body, and saving updates the body."""
        r = client.get(f'/social/posts/{sample_post.id}/edit')
        assert r.status_code == 200
        assert 'Hello network' in r.data.decode()
        r = client.post(
            f'/social/posts/{sample_post.id}/edit',
            data={'post_type': 'update', 'body': 'Edited from the test.'},
            follow_redirects=True)
        assert r.status_code == 200
        assert db.session.get(Post, sample_post.id).body == 'Edited from the test.'


class TestReferralNeedFlowUnchanged:
    def test_need_paid_requires_title(self, client, logged_in_user):
        r = client.post(
            '/social/posts/new',
            data={
                'post_type': 'need_paid',
                'body': 'Hiring, bounty attached.',
                'reward_amount': '500',
            },
            headers=JSON_HEADERS)
        assert r.status_code == 400
        assert r.json['ok'] is False
        assert 'title' in r.json['errors']

    def test_need_paid_rejects_short_title(self, client, logged_in_user):
        r = client.post(
            '/social/posts/new',
            data={
                'post_type': 'need_paid',
                'title': 'Too short',
                'body': 'Hiring, bounty attached.',
                'reward_amount': '500',
            },
            headers=JSON_HEADERS)
        assert r.status_code == 400
        assert 'title' in r.json['errors']

    def test_need_paid_enforces_50_floor(self, client, logged_in_user):
        r = client.post(
            '/social/posts/new',
            data={
                'post_type': 'need_paid',
                'title': 'Need a senior engineer',
                'body': 'Hiring, bounty attached.',
                'reward_amount': '10',
            },
            headers=JSON_HEADERS)
        assert r.status_code == 400
        assert 'reward_amount' in r.json['errors']

    def test_need_paid_at_floor_redirects_to_payment(
            self, app, client, logged_in_user):
        r = client.post(
            '/social/posts/new',
            data={
                'post_type': 'need_paid',
                'title': 'Need a senior engineer',
                'body': 'Hiring, bounty attached.',
                'reward_amount': '50',
                'location': 'Montreal',
            },
            headers=JSON_HEADERS)
        assert r.status_code == 200
        assert r.json['ok'] is True
        assert 'secure-payment' in r.json['redirect']
        with app.app_context():
            bounty = Bounty.query.filter_by(
                title='Need a senior engineer').first()
            assert bounty is not None
            assert float(bounty.reward_amount) == 50
            post = Post.query.filter_by(bounty_id=bounty.id).first()
            assert post is not None
            assert post.post_type == 'need_paid'

    def test_need_free_still_works(self, app, client, logged_in_user):
        r = client.post(
            '/social/posts/new',
            data={
                'post_type': 'need_free',
                'title': 'Need a Python mentor',
                'body': 'Looking for a senior Python mentor.',
                'location': 'Remote',
            },
            headers=JSON_HEADERS)
        assert r.status_code == 200
        assert r.json['ok'] is True
        with app.app_context():
            post = db.session.get(Post, r.json['post_id'])
            assert post.post_type == 'need_free'
            assert post.bounty_id is not None


class TestComposerErrorMessages:
    def test_validation_error_names_the_problem(
            self, client, logged_in_user):
        """An AJAX validation failure returns the real reason, so the
        composer toast says it instead of a generic 'Request failed'."""
        r = client.post(
            '/social/posts/new',
            data={
                'post_type': 'need_paid',
                'title': 'Too short',
                'body': 'Hiring, bounty attached.',
                'reward_amount': '500',
            },
            headers=JSON_HEADERS)
        assert r.status_code == 400
        assert r.json['ok'] is False
        assert 'title' in r.json['error'].lower()

    def test_composer_photo_webp_accepted(
            self, app, client, logged_in_user, tmp_path):
        """WEBP photos are accepted now, like PNG/JPG/GIF."""
        app.config['POST_UPLOAD_FOLDER'] = str(tmp_path / 'posts')
        r = client.post(
            '/social/posts/new',
            data={
                'post_type': 'update',
                'body': 'A webp photo from the composer.',
                'photo': (io.BytesIO(b'fake-webp-bytes'), 'pic.webp'),
            },
            headers=JSON_HEADERS)
        assert r.status_code == 200
        assert r.json['ok'] is True
        with app.app_context():
            post = db.session.get(Post, r.json['post_id'])
            assert post.photo_url is not None
            assert post.photo_url.endswith('.webp')

    def test_composer_photo_bad_format_rejected(
            self, app, client, logged_in_user):
        """An unsupported photo format is rejected with a clear error
        instead of silently dropping the photo."""
        r = client.post(
            '/social/posts/new',
            data={
                'post_type': 'update',
                'body': 'A heic photo from the composer.',
                'photo': (io.BytesIO(b'fake-heic-bytes'), 'pic.heic'),
            },
            headers=JSON_HEADERS)
        assert r.status_code == 400
        assert r.json['ok'] is False
        assert 'PNG' in r.json['error']
        with app.app_context():
            assert Post.query.filter_by(
                body='A heic photo from the composer.').first() is None
