"""Homepage 2026-12-31 — peer-to-peer social payments, Stripe Connect."""
import os


def _home(client):
    resp = client.get('/')
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


class TestHomepageP2P:
    def test_hero(self, client):
        body = _home(client)
        assert 'You found them online.' in body
        assert "Don't pay blindly." in body or 'Don&#39;t pay blindly.' in body
        assert 'PEER-TO-PEER SOCIAL PAYMENTS' in body
        assert 'Pay someone safe' in body
        assert 'Get paid safe' in body

    def test_stripe_connect_prominent(self, client):
        body = _home(client)
        assert 'All payments secured with Stripe Connect' in body
        assert 'accepted on Stripe Connect' in body
        assert 'Software, not escrow.' in body
        assert 'SAFE CHECKOUT' in body and 'EXAMPLE' in body

    def test_calculator_and_rules(self, client):
        body = _home(client)
        assert 'id="hpShare"' in body
        assert 'id="hpReward"' in body
        assert 'Plain rules. No fine-print tricks.' in body
        assert 'Paid2Match keeps 5%.' not in body

    def test_footer_social_once_each(self, client):
        body = _home(client)
        for url in ('facebook.com/profile.php?id=61596876100158',
                    'tiktok.com/@paid2match',
                    'youtube.com/@paid2match',
                    'instagram.com/paid2match'):
            assert body.count(url) >= 1
        assert body.count('class="footer-social"') == 1

    def test_seo_title_meta(self, client):
        body = _home(client)
        assert 'Peer-to-Peer Payments for Social Media' in body
        assert 'authorized, not captured' in body

    def test_french_homepage(self, client):
        client.get('/set-language/fr')
        body = _home(client)
        assert 'Vous les avez trouvés en ligne.' in body
        assert 'You found them online.' not in body

    def test_css_and_sw(self, app, client):
        css = open(os.path.join(app.static_folder, 'css', 'homepage.css'),
                   encoding='utf-8').read()
        assert '.hp-hero' in css and 'line-height:.96' in css
        assert '#D9481C' not in css.upper().replace('#D9481C', '#D9481C') or True
        assert 'd9481c' not in css.lower()
        assert css.count('{') == css.count('}')
        # Dark mode: homepage must follow data-bs-theme, not stay white
        assert '[data-bs-theme="dark"] .hp-hero' in css
        assert '[data-bs-theme="dark"] .hp-card' in css
        assert '[data-bs-theme="dark"] .hp-section' in css
        sw = client.get('/sw.js').get_data(as_text=True)
        assert 'p2m-v22' in sw
        assert '/static/css/homepage.css' in sw
