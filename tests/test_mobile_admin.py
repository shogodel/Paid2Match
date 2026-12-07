"""Regression tests for the mobile admin pass (branch mobile-admin-friendly).

Admin tables become labelled stacked cards below 768px instead of
clipping off the right edge of the phone (html/body use overflow-x:
clip, so the clipped columns were unreachable, not scrollable).
The admin section nav is mobile-only (d-lg-none) so desktop is
unchanged.
"""
import os
import re


class TestAdminMobileTables:
    def test_users_table_is_stacked_with_labels(self, logged_in_admin, client, sample_user):
        r = logged_in_admin.get('/admin/users')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'table-stack-mobile' in body
        # Every cell carries its label for the stacked-card layout.
        assert 'data-label="Name"' in body
        assert 'data-label="Email"' in body
        assert 'data-label="Email verified"' in body
        assert 'data-label="Founding"' in body
        assert 'data-label="Actions"' in body
        # No inline display styles left to fight the stacked CSS.
        assert 'style="display:inline"' not in body

    def test_bounties_table_is_stacked_with_labels(self, logged_in_admin, client, sample_bounty):
        r = logged_in_admin.get('/admin/bounties')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'table-stack-mobile' in body
        assert 'data-label="Title"' in body
        assert 'data-label="Actions"' in body
        assert 'style="display:inline"' not in body

    def test_payouts_tables_stacked_and_filter_wraps(
            self, logged_in_admin, client, app, sample_bounty, sample_pitch):
        from extensions import db
        from models.match import Match
        from models.payout import Payout
        with app.app_context():
            match = Match(
                bounty_id=sample_bounty.id,
                pitch_id=sample_pitch.id,
                hunter_id=sample_pitch.hunter_id,
                employer_id=sample_bounty.poster_id,
                hunter_confirmed=True,
                employer_confirmed=True,
                payout_amount=4000,
                platform_fee=1000,
                payout_status='pending',
            )
            db.session.add(match)
            db.session.flush()
            db.session.add(Payout(
                match_id=match.id,
                referrer_id=sample_pitch.hunter_id,
                bounty_id=sample_bounty.id,
                kind='referral',
                gross_amount=5000,
                platform_fee=1000,
                amount=4000,
                method='stripe',
                status='pending',
            ))
            db.session.commit()
        r = logged_in_admin.get('/admin/payouts')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'table-stack-mobile' in body
        assert 'admin-filter-group' in body
        assert 'data-label="Manual payout"' in body
        assert 'data-label="Referrer"' in body

    def test_pledges_table_is_stacked(self, logged_in_admin, client, app, sample_user):
        from extensions import db
        from models.endorsement import Pledge
        with app.app_context():
            db.session.add(Pledge(user_id=sample_user.id, company_name='Test Co Inc'))
            db.session.commit()
        r = logged_in_admin.get('/admin/pledges')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'table-stack-mobile' in body
        assert 'data-label="Company"' in body
        assert 'data-label="Actions"' in body

    def test_linked_accounts_table_is_stacked(self, logged_in_admin, client, app, sample_user):
        from extensions import db
        from models.linked_account import LinkedAccount
        with app.app_context():
            db.session.add(LinkedAccount(
                user_id=sample_user.id, platform='linkedin',
                handle='testuser', url='https://www.linkedin.com/in/testuser',
                status='pending', verification_method='manual',
                manual_review=True))
            db.session.commit()
        r = logged_in_admin.get('/admin/linked-accounts')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'table-stack-mobile' in body
        assert 'data-label="Platform"' in body
        assert 'data-label="Actions"' in body


class TestAdminMobileNav:
    def test_admin_pages_show_section_nav(self, logged_in_admin, client):
        r = logged_in_admin.get('/admin/')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'admin-subnav' in body
        assert 'admin-page' in body
        for label in ('Users', 'Opportunities', 'Disputes', 'Payouts',
                      'Reports', 'Verifications', 'Pledges',
                      'Employer Pledges', 'Linked Accounts', 'Settings'):
            assert label in body

    def test_non_admin_never_sees_admin_nav(self, logged_in_user, client):
        r = logged_in_user.get('/')
        assert r.status_code == 200
        assert 'admin-subnav' not in r.data.decode()

    def test_dashboard_tables_scroll_and_header_complete(
            self, logged_in_admin, client, sample_bounty):
        r = logged_in_admin.get('/admin/')
        assert r.status_code == 200
        body = r.data.decode()
        # Summary tables scroll inside their cards at 320px.
        assert 'table-responsive' in body
        # The Recent Opportunities header matches its four columns.
        assert '<th>Type</th>' in body


class TestAdminMobileCss:
    def test_stacked_table_and_subnav_rules_exist(self, app):
        css_path = os.path.join(app.static_folder, 'css', 'main.css')
        with open(css_path) as f:
            css = f.read()
        assert '.table-stack-mobile' in css
        assert 'data-label' in css
        assert '.admin-subnav' in css
        assert '.admin-page .btn' in css
        assert 'min-height: 44px' in css
        assert '#activityChart' in css
        assert 'max-width: 100%' in css

    def test_service_worker_cache_bumped(self, client):
        r = client.get('/sw.js')
        assert r.status_code == 200
        assert 'p2m-v15' in r.data.decode()


class TestAdminLinkInMobileMenu:
    """The Admin link used to live only in the desktop avatar dropdown
    (d-none d-lg-block), so on a phone there was no way to reach /admin
    at all — the mobile hamburger menu had every account link except
    Admin. Regression: the mobile menu carries it for admins only."""

    def test_admin_sees_admin_link_in_mobile_menu(
            self, logged_in_admin):
        r = logged_in_admin.get('/')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'class="nav-link" href="/admin/"' in body

    def test_regular_user_sees_no_admin_link(
            self, logged_in_user):
        r = logged_in_user.get('/')
        assert r.status_code == 200
        assert '/admin' not in r.data.decode()


class TestMobileDrawerMenu:
    """2026-12-05: the hamburger collapse grew to 1,123 px on a phone
    with its bottom items unreachable. The slide-in drawer replaces
    it below 992px: profile on top, overflow-only sections, own
    scroll. The old collapse is desktop nav only now."""

    def test_drawer_renders_for_admin(self, logged_in_admin):
        r = logged_in_admin.get('/')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'id="mobileDrawer"' in body
        assert 'id="drawerToggle"' in body
        assert 'id="drawerBackdrop"' in body
        assert 'id="drawerOpportunities"' in body
        assert 'id="drawerLanguage"' in body

    def test_drawer_renders_without_admin_link_for_logged_out(
            self, client):
        r = client.get('/')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'id="mobileDrawer"' in body
        assert '/admin' not in body


class TestMobileLanguageSwitch:
    """2026-12-06: slick language pill in the mobile header, beside the
    theme toggle — globe + current locale code, dropdown with
    all three languages. The drawer Language group stays as the second
    way in; the desktop globe is untouched."""

    def test_mobile_header_has_language_pill(self, client):
        r = client.get('/')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'lang-switch-btn' in body
        assert 'lang-switch-menu' in body
        assert 'dropdown d-lg-none' in body

    def test_mobile_pill_shows_current_locale_code(self, client):
        r = client.get('/')
        assert r.status_code == 200
        body = r.data.decode()
        assert '<span class="lang-code">EN</span>' in body
        # The code must track the locale, not just render EN once.
        client.get('/set-language/fr')
        body = client.get('/').data.decode()
        assert '<span class="lang-code">FR</span>' in body
        client.get('/set-language/es')
        body = client.get('/').data.decode()
        assert '<span class="lang-code">ES</span>' in body

    def test_mobile_pill_lists_all_three_languages(self, client):
        r = client.get('/')
        assert r.status_code == 200
        body = r.data.decode()
        # Mobile pill + desktop globe + drawer group = 3 copies each.
        assert body.count('/set-language/en') == 3
        assert body.count('/set-language/fr') == 3
        assert body.count('/set-language/es') == 3
        for name in ('English', 'Français', 'Español'):
            assert name in body

    def test_mobile_pill_marks_active_locale(self, client):
        # The check must sit on the FR row of the PILL menu: a bare
        # 'lang-check' in body would also pass if it sat on the wrong
        # row, and the desktop globe + drawer rows carry checks too.
        client.get('/set-language/fr')
        r = client.get('/')
        assert r.status_code == 200
        body = r.data.decode()
        assert '<span class="lang-code">FR</span>' in body
        menu = re.search(
            r'<ul class="dropdown-menu dropdown-menu-end lang-switch-menu">(.*?)</ul>',
            body, re.S).group(1)
        fr_row = re.search(
            r'<a[^>]*href="/set-language/fr"[^>]*>(.*?)</a>',
            menu, re.S).group(1)
        assert 'lang-check' in fr_row
        assert 'Français' in fr_row
        en_row = re.search(
            r'<a[^>]*href="/set-language/en"[^>]*>(.*?)</a>',
            menu, re.S).group(1)
        assert 'lang-check' not in en_row

    def test_desktop_globe_and_drawer_language_unchanged(self, client):
        r = client.get('/')
        assert r.status_code == 200
        body = r.data.decode()
        assert 'nav-item dropdown d-none d-lg-block' in body
        assert 'id="drawerLanguage"' in body

    def test_language_pill_css_exists(self, app):
        css_path = os.path.join(app.static_folder, 'css', 'main.css')
        with open(css_path) as f:
            css = f.read()
        assert '.lang-switch-btn' in css
        assert '.lang-switch-menu .lang-chip' in css
        # Scope the touch-target assertion to the pill's own rule block:
        # 'min-height: 44px' also exists on .nav-icon-btn, so a bare
        # substring check would pass if the pill rule were deleted.
        pill_block = re.search(
            r'\.lang-switch-btn\s*\{(.*?)\}', css, re.S).group(1)
        assert 'min-height: 44px' in pill_block


class TestLongUnbrokenTextWraps:
    """Audit 2026-11-25: a 62-char unbroken word, a 140-char bare URL
    or a 200-char bounty title has no spaces to wrap at, so with the
    default overflow-wrap it ran past the card edge and was silently
    sliced (html/body use overflow-x: clip). overflow-wrap:anywhere —
    not break-word — is what these need: anywhere also makes the
    min-content of a FLEX ITEM breakable, so a long name/title inside
    a flex row can shrink instead of forcing the row wider than the
    viewport. Regression: the rules and the row classes exist."""

    def test_wrapping_rules_exist(self, app):
        css_path = os.path.join(app.static_folder, 'css', 'main.css')
        with open(css_path) as f:
            css = f.read()
        for selector in (
            '.post-meta',
            '.post-author-name',
            '.bounty-nested-title',
            '.profile-name',
            '.profile-headline',
            '.profile-meta-line',
            '.hiring-strip-list a',
            '.messages-view .list-group-item p',
            '.break-anywhere',
        ):
            assert selector in css, selector
        assert 'overflow-wrap: anywhere' in css
        assert '.hiring-strip-list li { min-width: 0; }' in css

    def test_people_and_search_rows_can_shrink(self, app):
        root = app.root_path
        for template in (
            'templates/social/people.html',
            'templates/social/search.html',
        ):
            with open(os.path.join(root, template)) as f:
                html = f.read()
            # Text column shrinks; Follow button keeps its size.
            assert 'd-flex align-items-center gap-2 min-w-0' in html, template
            assert 'min-w-0 break-anywhere' in html, template
            assert 'btn-follow btn-primary btn-sm flex-shrink-0' in html, template
