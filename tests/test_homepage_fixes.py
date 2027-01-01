"""Homepage fixes 2026-12-10 — the 3 items left after Phase 8.

1. 320px service-card titles: "Collections" / "Milestones" split
   mid-word ("Collection / s") at 320px. Fixed in CSS, not in the
   template: #services .card-title drops to 1rem at <=360px so the
   longest label fits on one line. The render check (Playwright,
   320px) is the visual proof; these tests pin the rule in place.
2. Missing fee line: the homepage now says what it costs. The
   prepared line ("keeps 5%, 3% only on group buys/events/
   collections") was WRONG — see the fee evidence in the test
   comments: non-group referral needs keep 20% (utils/payments.py
   DEFAULT_PLATFORM_FEE_PERCENT = 20, terms.html:24), and the
   poster of a paid referral need also pays the 3% transaction fee
   (blueprints/bounties/routes.py, config TRANSACTION_FEE_PERCENT
   = 3.0). The shipped line states the true kind-scoped model.
3. Wrong hold wording: "Stripe holds the money. It is not charged
   yet." is now "Stripe holds the money on your card at checkout.
   It only moves when both sides confirm." — in the How It Works
   partial, which the homepage, /about, /deals/post, group spaces
   and /help all share.
   Follow-up 2026-12-10 (same branch): the standalone copies on
   /help (2) and the deal pages (detail + post) are now fixed too,
   same corrected meaning — see TestRemainingHoldWording. Only
   legal/terms.html:24 ("held by Stripe, not charged") still says
   it; legal page, left alone deliberately.
"""
import os

from extensions import db
from models.deal import Deal


def _make_deal(poster, kind='gig', price=100, status='held',
               payment_status='secured', **kwargs):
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


FEE_LINE_EN = (
    "Paid2Match keeps 5 percent on deals and group "
    "hires, 20 percent on other referrals. A 3 percent fee applies "
    "on paid needs, group buys, events and collections."
)
# NOTE: Jinja autoescapes the apostrophe in "s'appliquent" as
# &#39; in the rendered HTML, so the FR constant uses the escaped
# form — the .po msgstr itself has the plain apostrophe.
FEE_LINE_FR = (
    "Paid2Match garde 5 pour cent sur les "
    "transactions et les embauches de groupe, 20 pour cent sur les "
    "autres recommandations. Des frais de 3 pour cent s’appliquent "
    "aux besoins payants, aux achats groupés, aux événements et "
    "aux collectes."
)
HOLD_NEW_EN = (
    "Your card is authorized through Stripe Connect at checkout "
    "and captured only when both sides confirm."
)
HOLD_NEW_FR = (
    "Votre carte est autorisée via Stripe Connect au paiement "
    "et capturée seulement quand les deux parties confirment."
)
# The wrong fee claim the audit draft carried — must never ship.
WRONG_FEE_CLAIM = "3 percent fee applies only on group buys"


def _home(client):
    resp = client.get('/')
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


class TestHomepageFeeLine:
    def test_fee_line_present_english(self, client):
        body = _home(client)
        assert FEE_LINE_EN in body

    def test_fee_line_present_french(self, client):
        client.get('/set-language/fr')
        body = _home(client)
        assert FEE_LINE_FR in body
        assert FEE_LINE_EN not in body

    def test_wrong_fee_claim_not_shipped(self, client):
        body = _home(client)
        assert WRONG_FEE_CLAIM not in body
        # The blanket "keeps 5%" claim is also wrong on its own:
        # non-group referral needs keep 20%.
        assert "Paid2Match keeps 5%." not in body

    def test_fee_line_in_help_still_consistent(self, client):
        # Help carries the fuller explanation; the homepage line must
        # not contradict it: 5 percent on deals, 20 percent on
        # other referral needs, 3 percent on group buys/events/
        # collections, milestone 3 percent is a hold that returns.
        body = client.get('/help').get_data(as_text=True)
        assert "keeps 5 percent of what is left" in body
        assert "3 percent transaction fee" in body


class TestHomepageHoldWording:
    def test_new_hold_wording_english(self, client):
        body = _home(client)
        assert HOLD_NEW_EN in body

    def test_new_hold_wording_french(self, client):
        client.get('/set-language/fr')
        body = _home(client)
        assert HOLD_NEW_FR in body

    def test_old_hold_wording_gone_from_homepage(self, client):
        body = _home(client)
        assert "It is not charged yet" not in body

    def test_no_escrow_claim_on_homepage(self, client):
        body = _home(client)
        assert "Software, not escrow." in body


class TestServiceCardTitles320px:
    def test_all_eight_labels_render(self, client):
        body = _home(client)
        for label in ("Referrals", "Gigs", "Goods", "Deposits",
                      "Group buys", "Events", "Collections",
                      "Milestones"):
            assert label in body

    def test_narrow_title_rule_in_css(self, app):
        css_path = os.path.join(app.static_folder, 'css', 'main.css')
        with open(css_path, encoding='utf-8') as fh:
            css = fh.read()
        assert "@media (max-width: 360px)" in css
        assert "#services .card-title" in css
        assert "font-size: 1rem" in css

    def test_service_worker_cache_bumped(self, client):
        resp = client.get('/sw.js')
        assert resp.status_code == 200
        assert 'p2m-v22' in resp.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Follow-up 2026-12-10: the remaining standalone "not charged yet"
# copies — deal detail + deal post (shared msgid) and /help (2).
# ---------------------------------------------------------------------------

DEAL_HOLD_NEW_EN = (
    "Stripe authorizes the card at checkout through Stripe Connect — "
    "the payment is not captured until both sides confirm. If anything "
    "goes wrong, open a dispute before confirming: capture stays frozen "
    "while an admin reviews. Card authorizations typically last about 7 days and can expire sooner depending on the card. If one expires, the funds are released and the payment must be authorized again. Paid2Match is software, not an "
    "escrow service."
)
DEAL_HOLD_NEW_FR = (
    "Stripe autorise la carte au moment du paiement via Stripe Connect "
    "— le paiement n&#39;est capturé que lorsque les deux parties "
    "confirment. En cas de problème, ouvrez un litige avant de "
    "confirmer : la capture reste gelée pendant qu&#39;un "
    "administrateur examine le dossier. Les autorisations de carte durent habituellement environ 7 jours et peuvent expirer plus tôt selon la carte. Si l&#39;une expire, les fonds sont libérés et le paiement doit être autorisé de nouveau. "
    "Paid2Match est un logiciel, pas un service d&#39;entiercement."
)
DEAL_HOLD_NEW_ES = (
    "Stripe autoriza la tarjeta al pagar mediante Stripe Connect: el "
    "pago no se captura hasta que ambas partes confirman. Si algo sale "
    "mal, abre una disputa antes de confirmar: la captura queda "
    "congelada mientras un administrador la revisa. Las autorizaciones de tarjeta suelen durar unos 7 días y pueden vencer antes según la tarjeta. Si una vence, los fondos se liberan y el pago debe autorizarse de nuevo. "
    "Paid2Match es software, no un servicio de depósito en garantía."
)
HELP_HOLDS_NEW_EN = (
    "Stripe authorizes your card at checkout through Stripe Connect. "
    "The payment is not captured until both sides confirm."
)
HELP_HOLDS_NEW_FR = (
    "Stripe autorise votre carte au moment du paiement via Stripe "
    "Connect. Le paiement n&#39;est capturé que lorsque les deux "
    "parties confirment."
)
HELP_HOLDS_NEW_ES = (
    "Stripe autoriza tu tarjeta al pagar mediante Stripe Connect. El "
    "pago no se captura hasta que ambas partes confirman."
)
HELP_DEALS_NEW_EN = (
    "The buyer authorizes the price on their card at checkout through "
    "Stripe Connect — the payment is not captured until both sides "
    "confirm, then the seller is paid"
)
HELP_DEALS_NEW_FR = (
    "L&#39;acheteur autorise le prix sur sa carte au moment du "
    "paiement via Stripe Connect — le paiement n&#39;est capturé que "
    "lorsque les deux parties confirment, puis le vendeur est payé"
)
HELP_DEALS_NEW_ES = (
    "El comprador autoriza el precio en su tarjeta al pagar mediante "
    "Stripe Connect: el pago no se captura hasta que ambas partes "
    "confirman, luego se paga al vendedor"
)


class TestRemainingHoldWording:
    def test_deal_detail_new_wording(self, app, client, sample_user):
        deal = _make_deal(sample_user)
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert DEAL_HOLD_NEW_EN in body
        assert "not charged yet" not in body.lower()

    def test_deal_post_new_wording(self, client):
        resp = client.get('/deals/post')
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert DEAL_HOLD_NEW_EN in body
        assert "not charged yet" not in body.lower()

    def test_help_new_wording_english(self, client):
        body = client.get('/help').get_data(as_text=True)
        assert HELP_HOLDS_NEW_EN in body
        assert HELP_DEALS_NEW_EN in body
        assert "not charged yet" not in body.lower()

    def test_help_new_wording_french(self, client):
        client.get('/set-language/fr')
        body = client.get('/help').get_data(as_text=True)
        assert HELP_HOLDS_NEW_FR in body
        assert HELP_DEALS_NEW_FR in body
        assert "not charged yet" not in body.lower()

    def test_help_new_wording_spanish(self, client):
        client.get('/set-language/es')
        body = client.get('/help').get_data(as_text=True)
        assert HELP_HOLDS_NEW_ES in body
        assert HELP_DEALS_NEW_ES in body
        assert "not charged yet" not in body.lower()

    def test_deal_detail_new_wording_french(
            self, app, client, sample_user):
        deal = _make_deal(sample_user)
        client.get('/set-language/fr')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert DEAL_HOLD_NEW_FR in body
        assert "not charged yet" not in body.lower()

    def test_deal_detail_new_wording_spanish(
            self, app, client, sample_user):
        deal = _make_deal(sample_user)
        client.get('/set-language/es')
        resp = client.get(f'/deals/{deal.url_slug}')
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert DEAL_HOLD_NEW_ES in body
        assert "not charged yet" not in body.lower()

    def test_homepage_still_clean(self, client):
        body = _home(client)
        assert "not charged yet" not in body.lower()
        assert HOLD_NEW_EN in body
