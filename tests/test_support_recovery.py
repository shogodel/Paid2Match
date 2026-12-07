"""Tests for the help page and the admin account-recovery tool."""
from extensions import db
from models.user import User
from models.audit_log import AuditLog


class TestHelpPage:
    def test_help_page_loads(self, client):
        r = client.get('/help')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'support@paid2match.work' in body
        # Jinja escapes the apostrophe in the rendered HTML.
        assert 'Can&#39;t sign in?' in body

    def test_help_page_states_stripe_handles_all_money(self, client):
        r = client.get('/help')
        assert r.status_code == 200
        assert 'All money is handled by Stripe' in r.data.decode()

    def test_help_page_is_public(self, client):
        # No login needed — a locked-out user must be able to read it.
        r = client.get('/help')
        assert r.status_code == 200

    def test_login_page_links_to_help(self, client):
        r = client.get('/auth/login')
        assert r.status_code == 200
        assert '/help' in r.data.decode()

    def test_footer_links_to_help(self, client):
        r = client.get('/')
        assert r.status_code == 200
        assert '/help' in r.data.decode()

    def test_settings_shows_backup_nudge(self, logged_in_user, client):
        r = logged_in_user.get('/auth/settings')
        assert r.status_code == 200
        assert 'backup' in r.data.decode().lower()


class TestAdminChangeEmail:
    def test_change_email_happy_path(
            self, logged_in_admin, client, app, sample_user, sample_admin):
        old_email = sample_user.email
        r = logged_in_admin.post(
            f'/admin/users/{sample_user.id}/change-email',
            data={'new_email': 'recovered@example.com'},
            follow_redirects=False)
        assert r.status_code == 302
        with app.app_context():
            user = db.session.get(User, sample_user.id)
            assert user.email == 'recovered@example.com'
            # New address is unverified until the next OAuth sign-in.
            assert user.email_verified is False
            assert user.email_verified_at is None
            log = AuditLog.query.filter_by(
                action='change_user_email',
                target_id=sample_user.id).first()
            assert log is not None
            assert log.admin_id == sample_admin.id
            assert old_email in log.details
            assert 'recovered@example.com' in log.details

    def test_change_email_duplicate_rejected(
            self, logged_in_admin, client, app, sample_user, second_user):
        r = logged_in_admin.post(
            f'/admin/users/{sample_user.id}/change-email',
            data={'new_email': 'second@example.com'},
            follow_redirects=False)
        assert r.status_code == 302
        with app.app_context():
            assert db.session.get(User, sample_user.id).email == \
                sample_user.email
            assert AuditLog.query.filter_by(
                action='change_user_email').count() == 0

    def test_change_email_duplicate_case_insensitive_rejected(
            self, logged_in_admin, client, app, sample_user):
        # Another user's row holds a mixed-case email; '=' is
        # case-sensitive, so a plain filter_by would miss the clash
        # and create two accounts for the same address.
        from werkzeug.security import generate_password_hash
        with app.app_context():
            other = User(
                email='MixedCase@Example.com',
                full_name='Mixed Case',
                password_hash=generate_password_hash('x'),
                role='user', is_active=True, email_verified=True,
            )
            db.session.add(other)
            db.session.commit()
        r = logged_in_admin.post(
            f'/admin/users/{sample_user.id}/change-email',
            data={'new_email': 'mixedcase@example.com'},
            follow_redirects=False)
        assert r.status_code == 302
        with app.app_context():
            assert db.session.get(User, sample_user.id).email == \
                sample_user.email
            assert AuditLog.query.filter_by(
                action='change_user_email').count() == 0

    def test_change_email_same_address_different_case_is_noop(
            self, logged_in_admin, client, app):
        # The user's own email in a different case is the same
        # address — not a change (and not a re-verification reset).
        from werkzeug.security import generate_password_hash
        with app.app_context():
            user = User(
                email='MixedCase@Example.com',
                full_name='Mixed Case',
                password_hash=generate_password_hash('x'),
                role='user', is_active=True, email_verified=True,
            )
            db.session.add(user)
            db.session.commit()
            user_id = user.id
        r = logged_in_admin.post(
            f'/admin/users/{user_id}/change-email',
            data={'new_email': 'mixedcase@example.com'},
            follow_redirects=True)
        assert r.status_code == 200
        assert b'already the user' in r.data
        with app.app_context():
            user = db.session.get(User, user_id)
            assert user.email == 'MixedCase@Example.com'
            assert user.email_verified is True
            assert AuditLog.query.filter_by(
                action='change_user_email').count() == 0

    def test_change_email_invalid_rejected(
            self, logged_in_admin, client, app, sample_user):
        r = logged_in_admin.post(
            f'/admin/users/{sample_user.id}/change-email',
            data={'new_email': 'not-an-email'},
            follow_redirects=False)
        assert r.status_code == 302
        with app.app_context():
            assert db.session.get(User, sample_user.id).email == \
                sample_user.email
            assert AuditLog.query.filter_by(
                action='change_user_email').count() == 0

    def test_change_email_same_address_is_noop(
            self, logged_in_admin, client, app, sample_user):
        r = logged_in_admin.post(
            f'/admin/users/{sample_user.id}/change-email',
            data={'new_email': sample_user.email},
            follow_redirects=False)
        assert r.status_code == 302
        with app.app_context():
            assert AuditLog.query.filter_by(
                action='change_user_email').count() == 0

    def test_change_email_non_admin_forbidden(
            self, logged_in_user, client, app, sample_user):
        r = logged_in_user.post(
            f'/admin/users/{sample_user.id}/change-email',
            data={'new_email': 'hacker@example.com'},
            follow_redirects=False)
        assert r.status_code == 302
        assert '/needs' in r.headers['Location']
        with app.app_context():
            assert db.session.get(User, sample_user.id).email == \
                sample_user.email

    def test_change_email_requires_login(self, client, app, sample_user):
        r = client.post(
            f'/admin/users/{sample_user.id}/change-email',
            data={'new_email': 'anon@example.com'},
            follow_redirects=False)
        assert r.status_code == 302
        assert '/auth/login' in r.headers['Location']
        with app.app_context():
            assert db.session.get(User, sample_user.id).email == \
                sample_user.email
