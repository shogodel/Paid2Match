"""Uploaded pictures must be served: avatars + post photos.

Regression tests for the 2026-11-30 avatar bug: profile pictures
were saved under <repo>/uploads/avatars (inside the container
image, not the persistent volume) and NOTHING served /uploads/ at
all — no Flask route, no nginx location — so every uploaded
picture 404d on the profile page even though the file and the
stored URL were fine. Post photos had the identical gap.
"""
import io
import os

from extensions import db
from models.post import Post
from models.profile import Profile


class TestAvatarUploadServing:
    def test_avatar_upload_is_served(
        self, client, app, sample_user, logged_in_user, tmp_path
    ):
        app.config['AVATAR_UPLOAD_FOLDER'] = str(tmp_path / 'avatars')
        resp = logged_in_user.post('/profile/edit', data={
            'profile_type': 'independent',
            'display_name': 'Test User',
            'avatar': (io.BytesIO(b'fake-jpeg-bytes'), 'photo.jpg'),
        })
        assert resp.status_code in (200, 302)
        with app.app_context():
            profile = Profile.query.filter_by(
                user_id=sample_user.id
            ).first()
            assert profile.avatar_url is not None
            assert profile.avatar_url.startswith('/uploads/avatars/')
            avatar_url = profile.avatar_url
        assert os.path.isfile(
            os.path.join(str(tmp_path / 'avatars'),
                         os.path.basename(avatar_url))
        )
        get = client.get(avatar_url)
        assert get.status_code == 200
        assert get.data == b'fake-jpeg-bytes'

    def test_avatar_rejects_unsupported_extension(
        self, client, app, sample_user, logged_in_user, tmp_path
    ):
        app.config['AVATAR_UPLOAD_FOLDER'] = str(tmp_path / 'avatars')
        resp = logged_in_user.post('/profile/edit', data={
            'profile_type': 'independent',
            'display_name': 'Test User',
            'avatar': (io.BytesIO(b'not-an-image'), 'photo.exe'),
        })
        assert resp.status_code in (200, 302)
        with app.app_context():
            profile = Profile.query.filter_by(
                user_id=sample_user.id
            ).first()
            assert profile.avatar_url is None


class TestPostPhotoServing:
    def test_post_photo_is_served(
        self, client, app, sample_user, logged_in_user, tmp_path
    ):
        app.config['POST_UPLOAD_FOLDER'] = str(tmp_path / 'posts')
        resp = logged_in_user.post('/social/posts/new', data={
            'post_type': 'update',
            'body': 'A post with a photo',
            'photo': (io.BytesIO(b'fake-png-bytes'), 'pic.png'),
        })
        assert resp.status_code == 302
        with app.app_context():
            post = Post.query.filter_by(
                author_id=sample_user.id
            ).first()
            assert post is not None
            assert post.photo_url is not None
            assert post.photo_url.startswith('/uploads/posts/')
            photo_url = post.photo_url
        get = client.get(photo_url)
        assert get.status_code == 200
        assert get.data == b'fake-png-bytes'


class TestUploadServingGuards:
    def test_other_upload_kinds_404(self, client):
        assert client.get('/uploads/video-vouches/x.mp4').status_code == 404
        assert client.get('/uploads/avatars/missing.jpg').status_code == 404
        assert client.get('/uploads/posts/missing.png').status_code == 404

    def test_traversal_404(self, client):
        assert client.get('/uploads/../config.py').status_code == 404
        assert client.get('/uploads/avatars/../../config.py').status_code == 404
        assert client.get('/uploads/%2e%2e/config.py').status_code == 404

    def test_upload_folders_live_under_instance(self, app):
        assert app.config['AVATAR_UPLOAD_FOLDER'].endswith(
            os.path.join('instance', 'uploads', 'avatars')
        )
        assert app.config['POST_UPLOAD_FOLDER'].endswith(
            os.path.join('instance', 'uploads', 'posts')
        )
