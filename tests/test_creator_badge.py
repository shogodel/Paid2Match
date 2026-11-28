"""Creator badge (2026-11-28): the platform founder's account — the
single admin — shows 'Creator' instead of a trust level, on post
cards, the public profile, and the own-profile view. A regular user
still shows their trust level ('Newcomer')."""
from extensions import db
from models.post import Post
from models.profile import Profile


def _profile_for(app, user, display_name):
    with app.app_context():
        profile = Profile(
            user_id=user.id, profile_type='independent',
            display_name=display_name, headline='Founder',
            location='Laval, QC',
        )
        db.session.add(profile)
        db.session.commit()
        return profile


def _post(app, author_id, body):
    with app.app_context():
        post = Post(author_id=author_id, post_type='update', body=body)
        db.session.add(post)
        db.session.commit()
        db.session.refresh(post)
        return post


class TestCreatorBadge:
    def test_admin_post_card_shows_creator(self, client, app, sample_admin):
        _profile_for(app, sample_admin, 'Admin User')
        post = _post(app, sample_admin.id, 'Hello from the founder')
        r = client.get(f'/social/posts/{post.id}')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Creator</span>' in body
        assert 'Newcomer</span>' not in body

    def test_regular_user_post_card_still_shows_newcomer(
            self, client, app, sample_user):
        post = _post(app, sample_user.id, 'Hello from a regular user')
        r = client.get(f'/social/posts/{post.id}')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Newcomer</span>' in body
        assert 'Creator</span>' not in body

    def test_admin_public_profile_shows_creator(
            self, client, app, sample_admin):
        _profile_for(app, sample_admin, 'Admin User')
        r = client.get(f'/profile/{sample_admin.id}', follow_redirects=True)
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Creator of Paid2Match' in body
        assert 'Trust: Newcomer' not in body

    def test_regular_public_profile_still_shows_newcomer(
            self, client, app, sample_user):
        r = client.get(f'/profile/{sample_user.id}', follow_redirects=True)
        assert r.status_code == 200
        body = r.data.decode()
        assert 'Trust: Newcomer' in body
        assert 'Creator' not in body

    def test_is_creator_only_for_admins(self, sample_user, sample_admin):
        assert sample_admin.is_creator is True
        assert sample_user.is_creator is False
