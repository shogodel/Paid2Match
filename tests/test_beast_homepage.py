"""Beast homepage 2026-12-21 — screaming, no fake proof."""
import os


def _home(client):
    resp = client.get('/')
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


class TestBeastHomepage:
    def test_hero_screams(self, client):
        body = _home(client)
        assert 'YOU FOUND THEM ON FACEBOOK.' in body
        assert 'SEND THE MONEY BLIND' in body
        assert 'POST A PAID NEED' in body
        assert 'I RUN A GROUP' in body

    def test_examples_labelled_not_proof(self, client):
        body = _home(client)
        assert body.count('beast-card-tag') >= 3
        assert 'not our users, not our numbers' in body
        assert 'BUT WAIT' in body

    def test_calculator_and_rules(self, client):
        body = _home(client)
        assert 'id="beastShare"' in body
        assert 'id="beastReward"' in body
        assert 'WHO GETS PAID? YOU SET THE SPLIT.' in body
        assert 'THE RULES. PLAIN.' in body
        # Fee truth stays kind-scoped, never blanket 5%.
        assert 'Paid2Match keeps 5%.' not in body
        assert 'escrow' not in body.lower()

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
        assert 'Safe Checkout for Facebook Referrals' in body
        assert 'Do not send money blind' in body

    def test_french_beast(self, client):
        client.get('/set-language/fr')
        body = _home(client)
        assert 'VOUS LES AVEZ TROUVÉS SUR FACEBOOK.' in body
        assert 'YOU FOUND THEM ON FACEBOOK.' not in body

    def test_css_and_sw(self, app, client):
        css = open(os.path.join(app.static_folder, 'css', 'main.css'),
                   encoding='utf-8').read()
        assert '.beast-hero' in css and '.beast-sticky-cta' in css
        assert css.count('{') == css.count('}')
        assert 'p2m-v18' in client.get('/sw.js').get_data(as_text=True)
