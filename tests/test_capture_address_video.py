"""Вспомогательная логика capture_address_video.py и детерминированный путь корзина → чекаут."""
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from psycopg2 import sql as pg_sql

import capture_address_video as cav


# --- Адрес, результаты, имена файлов ----------------------------------------

def test_missing_address_fields_reports_null_and_blank_values():
    row = {"postcode": "10115", "city": None, "street": "  ", "house_no": "12"}
    assert cav.missing_address_fields(row) == ["city", "street"]


def test_missing_address_fields_lists_every_field_for_empty_row():
    row = {"postcode": None, "city": "", "street": " ", "house_no": None}
    assert cav.missing_address_fields(row) == list(cav.ADDRESS_FIELDS)


def test_merge_address_fills_only_missing_and_never_overwrites():
    row = {"postcode": "10115", "city": "", "street": "Main Street", "house_no": None}
    parts = {
        "postcode": "99999",
        "city": "Berlin",
        "street": "Andere Straße",
        "house_no": " 12 ",
    }
    assert cav.merge_address(row, parts) == {
        "postcode": "10115",
        "city": "Berlin",
        "street": "Main Street",
        "house_no": "12",
    }


def test_merge_address_without_parts_keeps_row_values():
    row = {"postcode": "10115", "city": "Berlin", "street": None, "house_no": ""}
    assert cav.merge_address(row, {}) == {
        "postcode": "10115",
        "city": "Berlin",
        "street": None,
        "house_no": None,
    }


def test_result_record_has_exactly_the_required_keys():
    record = cav.result_record("ACME GmbH")
    assert list(record) == [
        "company_name",
        "status",
        "video_path",
        "video_url",
        "address_source",
        "country",
        "city_autofilled",
        "street_suggested",
        "error",
    ]
    assert record["company_name"] == "ACME GmbH"
    assert record["status"] == "error"
    assert record["address_source"] == "DB"
    assert record["city_autofilled"] is False
    assert record["street_suggested"] is False


def test_safe_video_name_strips_path_characters():
    assert cav.safe_video_name('A/B:C*GmbH?') == "address_A_B_C_GmbH.webm"
    assert cav.safe_video_name("") == "address_video.webm"


def test_extension_id_from_service_worker_url():
    assert cav.extension_id_from_url("chrome-extension://abcdef/service-worker.js") == "abcdef"
    assert cav.extension_id_from_url("https://example.com/service-worker.js") is None


# --- SQL выборки компаний ----------------------------------------------------

def test_build_companies_query_uses_the_task_sql():
    sql, params = cav.build_companies_query()
    compact = " ".join(sql.split())
    assert "FROM companies c" in compact
    assert "LEFT JOIN videos v ON v.company_name = c.company_name" in compact
    assert "WHERE v.company_name IS NULL" in compact
    assert compact.endswith("ORDER BY c.id")
    assert params == []


def test_build_companies_query_adds_company_and_limit():
    sql, params = cav.build_companies_query(company="ACME GmbH", limit=5)
    compact = " ".join(sql.split())
    assert "c.company_name = %s" in compact
    assert compact.endswith("ORDER BY c.id LIMIT %s")
    assert params == ["ACME GmbH", 5]


# --- Impressum-фолбэк (§3) ---------------------------------------------------

def _sql_text(query):
    """Текст psycopg2.sql.Composed без подключения к БД (для проверок в тестах)."""
    if isinstance(query, pg_sql.Composed):
        text = "".join(_sql_text(part) for part in query.seq)
    elif isinstance(query, pg_sql.Identifier):
        text = ".".join('"%s"' % item.replace('"', '""') for item in query.strings)
    elif isinstance(query, pg_sql.SQL):
        text = query.string
    else:
        text = str(query)
    return text


class _FakeCursor:
    def __init__(self, calls):
        self.calls = calls

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params):
        self.calls.append((" ".join(_sql_text(query).split()), list(params)))


class _FakeConnection:
    def __init__(self):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return _FakeCursor(self.calls)


def _empty_row():
    return {
        "id": 4,
        "company_name": "samenfest",
        "web": "samenfest.de",
        "postcode": None,
        "city": None,
        "street": None,
        "house_no": None,
    }


def test_ensure_address_fills_missing_fields_from_impressum(monkeypatch):
    monkeypatch.setattr(
        cav.enrich_companies,
        "process_company",
        lambda row, key: {
            "raw_json": {
                "postal_address": {
                    "postcode": "79111",
                    "city": "Freiburg",
                    "street": "Erica-Sinauer-Straße",
                    "house_no": "10",
                }
            }
        },
    )
    conn = _FakeConnection()
    address, source = cav.ensure_address(conn, _empty_row(), "key")
    assert address == {
        "postcode": "79111",
        "city": "Freiburg",
        "street": "Erica-Sinauer-Straße",
        "house_no": "10",
    }
    assert source == "Impressum"

    update_sql, update_params = conn.calls[0]
    assert (
        '"postcode" = CASE WHEN "postcode" IS NULL OR BTRIM("postcode") = \'\' '
        'THEN %s ELSE "postcode" END'
    ) in update_sql
    assert "79111" in update_params and "Freiburg" in update_params


def test_update_address_uses_identifiers_and_parameters():
    conn = _FakeConnection()
    cav.update_address(
        conn, 7, {"postcode": "10115", "city": "Berlin"}, status=cav.STATUS_OK
    )

    update_sql, update_params = conn.calls[0]
    assert '"postcode" = CASE WHEN "postcode" IS NULL' in update_sql
    assert 'BTRIM("postcode")' in update_sql
    assert '"city" = CASE WHEN "city" IS NULL' in update_sql
    assert "status = %s" in update_sql
    assert "WHERE id = %s" in update_sql
    # Значения передаются только параметрами, а не текстом SQL.
    assert "10115" not in update_sql
    assert "Berlin" not in update_sql
    assert update_params == ["10115", "Berlin", cav.STATUS_OK, 7]


def test_ensure_address_marks_incomplete_when_impressum_has_no_address(monkeypatch):
    monkeypatch.setattr(
        cav.enrich_companies,
        "process_company",
        lambda row, key: {"status": 1, "raw_json": None},
    )
    conn = _FakeConnection()
    address, source = cav.ensure_address(conn, _empty_row(), "key")
    assert address is None
    assert source == "Impressum"
    assert any(
        "status = %s" in sql and params == [cav.STATUS_ADDRESS_INCOMPLETE, 4]
        for sql, params in conn.calls
    )


def test_ensure_address_retries_after_parsing_failure(monkeypatch):
    calls = {"count": 0}

    def process(row, key):
        calls["count"] += 1
        if calls["count"] == 1:
            return {"status": cav.enrich_companies.Status.PARSING_FAILED, "raw_json": None}
        return {
            "raw_json": {
                "postal_address": {
                    "postcode": "08344",
                    "city": "Grünhain-Beierfeld",
                    "street": "August-Bebel-Straße",
                    "house_no": "99",
                }
            }
        }

    monkeypatch.setattr(cav.enrich_companies, "process_company", process)
    address, source = cav.ensure_address(_FakeConnection(), _empty_row(), "key")
    assert calls["count"] == 2
    assert address["postcode"] == "08344"
    assert source == "Impressum"


def test_process_company_marks_address_incomplete_on_scenario_error(monkeypatch, tmp_path):
    class _FakeScreencast:
        def __init__(self):
            self.stopped = False

        def show_actions(self, **kwargs):
            pass

        def start(self, **kwargs):
            pass

        def stop(self):
            self.stopped = True

    class _FakePage:
        def __init__(self):
            self.screencast = _FakeScreencast()
            self.closed = False

        def close(self):
            self.closed = True

    class _FakeContext:
        def __init__(self):
            self.page = _FakePage()

        def new_page(self):
            return self.page

    class _Args:
        video_dir = str(tmp_path)
        width = 1280
        height = 720
        server = "http://127.0.0.1:8000"
        suggestion_selectors = None

    address = {"postcode": "10115", "city": "Berlin", "street": "Main Street", "house_no": "12"}
    monkeypatch.setattr(cav, "ensure_address", lambda conn, row, key: (address, "DB"))
    monkeypatch.setattr(cav.impressum, "normalize_url", lambda web: "https://shop.example")
    monkeypatch.setattr(cav, "open_product_to_checkout", lambda page, url: None)
    monkeypatch.setattr(cav.address_entry, "wait_for_address_form", lambda page, timeout_ms=0: {})

    def fail_scenario(*args, **kwargs):
        raise cav.address_entry.AddressScenarioError("street not offered")

    monkeypatch.setattr(cav.address_entry, "run_address_scenario", fail_scenario)
    uploaded = []
    monkeypatch.setattr(
        cav.video_client, "UploadVideo", lambda *args, **kwargs: uploaded.append(args) or "url"
    )
    updates = []
    monkeypatch.setattr(
        cav, "update_address", lambda conn, row_id, values, status=None: updates.append(status)
    )

    context = _FakeContext()
    record = cav.process_company(
        context,
        object(),
        {"id": 1, "company_name": "samenfest", "web": "samenfest.de"},
        _Args(),
        "key",
    )

    assert record["status"] == "address_incomplete"
    assert "street not offered" in record["error"]
    assert updates == [cav.STATUS_ADDRESS_INCOMPLETE]
    assert uploaded == []
    assert context.page.screencast.stopped is True
    assert context.page.closed is True


def test_ensure_address_keeps_existing_values_without_impressum(monkeypatch):
    def fail_process(row, key):
        raise AssertionError("Impressum extraction must not run for a complete address")

    monkeypatch.setattr(cav.enrich_companies, "process_company", fail_process)
    row = {
        "id": 1,
        "company_name": "ACME GmbH",
        "postcode": "10115",
        "city": "Berlin",
        "street": "Main Street",
        "house_no": "12",
    }
    address, source = cav.ensure_address(_FakeConnection(), row, "key")
    assert source == "DB"
    assert address == {
        "postcode": "10115",
        "city": "Berlin",
        "street": "Main Street",
        "house_no": "12",
    }


# --- Платформа, Cloudflare и переход к товару -------------------------------

class _FakePlatformPage:
    def __init__(self, platform):
        self.platform = platform

    def evaluate(self, script):
        return self.platform


def test_detect_platform_reads_js_result():
    assert cav.detect_platform(_FakePlatformPage("shopware")) == "shopware"
    assert cav.detect_platform(_FakePlatformPage("Magento")) == "magento"
    assert cav.detect_platform(_FakePlatformPage(None)) == "unknown"


class _FakeTitlePage:
    def __init__(self, title):
        self._title = title

    def title(self):
        return self._title


def test_is_cloudflare_detects_challenge_title():
    assert cav.is_cloudflare(_FakeTitlePage("Just a moment..."))
    assert cav.is_cloudflare(_FakeTitlePage("Attention Required! | Cloudflare"))
    assert not cav.is_cloudflare(_FakeTitlePage("Samenfest"))


def test_known_overlay_selectors_are_covered():
    assert "[data-testid='uc-accept-all-button']" in cav.COOKIE_BUTTON_SELECTORS
    assert "Bestätigen" in cav.AGE_TEXTS


# --- CLI ---------------------------------------------------------------------

def test_parse_args_reads_qwfv_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("QWFV_SERVER", "http://example:9000")
    monkeypatch.setenv("QWFV_WIDTH", "1440")
    monkeypatch.setenv("QWFV_HEIGHT", "900")
    monkeypatch.setenv("QWFV_VIDEO_DIR", "my-videos")
    args = cav.parse_args(["--env-file", str(tmp_path / "missing.env")])
    assert args.server == "http://example:9000"
    assert args.width == 1440
    assert args.height == 900
    assert args.video_dir == "my-videos"


def test_parse_args_flags_override_defaults(tmp_path):
    args = cav.parse_args(
        [
            "--env-file",
            str(tmp_path / "missing.env"),
            "--company",
            "ACME GmbH",
            "--limit",
            "3",
            "--extension-dir",
            "ext",
            "--profile-dir",
            "profile",
            "--server",
            "http://127.0.0.1:9999",
            "--video-dir",
            "vids",
            "--width",
            "800",
            "--height",
            "600",
            "--stop-on-first",
            "--output",
            "out.json",
        ]
    )
    assert args.company == "ACME GmbH"
    assert args.limit == 3
    assert args.extension_dir == "ext"
    assert args.profile_dir == "profile"
    assert args.server == "http://127.0.0.1:9999"
    assert args.video_dir == "vids"
    assert (args.width, args.height) == (800, 600)
    assert args.stop_on_first is True
    assert args.output == "out.json"


# --- Корзина → форма адреса на локальном «магазине» -------------------------

FAKE_PAGES = {
    "/": '<!doctype html><a class="product-item-link" href="/product.html">Test product</a>',
    "/product.html": """<!doctype html>
<form id="product_addtocart_form">
  <button id="product-addtocart-button" type="button">In den Warenkorb</button>
</form>
<script>
document.getElementById('product-addtocart-button').addEventListener('click', () => {
  localStorage.setItem('mage-cache-storage', JSON.stringify({
    cart: {summary_count: 1, items: [{item_id: 1}], subtotalAmount: 10}
  }));
  location.href = '/cart.html';
});
</script>""",
    "/cart.html": """<!doctype html>
<a class="showcart" href="/checkout.html">Warenkorb</a>
<button data-role="proceed-to-checkout" onclick="location.href='/checkout.html'">Zur Kasse</button>""",
    "/checkout.html": """<!doctype html>
<form id="shipping">
  <select name="country_id"><option value="DE">Deutschland</option></select>
  <input name="postcode"><input name="city"><input name="street[0]">
</form>""",
    "/checkout/": """<!doctype html>
<form id="shipping">
  <select name="country_id"><option value="DE">Deutschland</option></select>
  <input name="postcode"><input name="city"><input name="street[0]">
</form>""",
    # aquaterra24.de: кнопка «в корзину» в листинге у товара с обязательной
    # опцией не кладёт его в корзину, а уводит на карточку (?options=cart).
    "/listing-options.html": """<!doctype html>
<div class="product-item-info">
  <a class="product-item-link" href="/configurable.html">Nekton</a>
  <button class="action tocart" onclick="location.href='/configurable.html?options=cart'">In den Warenkorb</button>
</div>""",
    "/configurable.html": """<!doctype html>
<form id="product_addtocart_form">
  <select id="attribute149" class="super-attribute-select" name="super_attribute[149]">
    <option value="">Option auswählen...</option>
    <option value="1">35gr</option>
    <option value="2">75gr</option>
  </select>
  <button id="product-addtocart-button" type="button">In den Warenkorb</button>
</form>
<script>
document.getElementById('product-addtocart-button').addEventListener('click', () => {
  if (!document.getElementById('attribute149').value) return;  // «Pflichtfeld»
  %(add_to_cart)s
});
</script>""",
    # autolockde.de: кнопка скрыта, пока не выбрана опция.
    "/wizard.html": """<!doctype html>
<form id="product_addtocart_form">
  <select name="super_attribute[157]"
          onchange="document.getElementById('product-addtocart-button').style.display = this.value ? '' : 'none'">
    <option value="">Wählen Sie eine Option...</option>
    <option value="1">1 Schloss</option>
  </select>
  <button id="product-addtocart-button" type="button" style="display:none">In den Warenkorb</button>
</form>
<script>
document.getElementById('product-addtocart-button').addEventListener('click', () => { %(add_to_cart)s });
</script>""",
    # avantisport.de: размер выбирается swatch-кнопками Luma, а не <select>.
    "/swatch.html": """<!doctype html>
<div class="product-info-main">
  <form id="product_addtocart_form">
    <div class="swatch-attribute size">
      <span class="swatch-attribute-label">Größe</span>
      <div class="swatch-option text disabled" role="option">XS</div>
      <div class="swatch-option text" role="option">S</div>
      <div class="swatch-option text" role="option">M</div>
    </div>
    <button id="product-addtocart-button" type="button">Im Einkaufskorb</button>
  </form>
</div>
<script>
document.querySelectorAll('.swatch-option:not(.disabled)').forEach(option => option.addEventListener('click', () => {
  document.querySelectorAll('.swatch-option').forEach(other => other.classList.remove('selected'));
  option.classList.add('selected');
}));
document.getElementById('product-addtocart-button').addEventListener('click', () => {
  if (!document.querySelector('.swatch-option.selected')) return;
  %(add_to_cart)s
});
</script>""",
    # atlanta-bikes.de: товар продаётся только у дилера — кнопки покупки нет.
    "/listing-dealer.html": """<!doctype html>
<div class="product-item-info"><a class="product-item-link" href="/dealer-only.html">Atlanta Chic</a></div>
<div class="product-item-info"><a class="product-item-link" href="/product.html">Test product</a></div>""",
    "/listing-dealers-only.html": """<!doctype html>
<div class="product-item-info"><a class="product-item-link" href="/dealer-only.html">Atlanta Chic</a></div>
<div class="product-item-info"><a class="product-item-link" href="/dealer-only-2.html">Atlanta Hit</a></div>""",
    "/dealer-only.html": """<!doctype html>
<form id="product_addtocart_form">
  <select name="super_attribute[174]"><option value="">Wählen...</option><option value="1">45 cm</option></select>
</form>
<a class="action primary" href="/haendler.html">Händler-Übersicht</a>""",
    "/dealer-only-2.html": """<!doctype html>
<form id="product_addtocart_form"></form>
<a class="action primary" href="/haendler.html">Händler-Übersicht</a>""",
    # auto-eder.de: скрытые плитки, первая ведёт на чужой сайт.
    "/listing-external.html": """<!doctype html>
<div class="product-item-info" style="display:none">
  <a href="https://example.invalid/gebraucht-ford-tourneo">Ford Tourneo</a>
  <a href="/product.html">Test product</a>
</div>""",
    # avantisport.de: на главной товаров нет, поиск «a» отвечает ошибкой,
    # товары есть в категории из главного меню.
    "/no-products.html": """<!doctype html>
<nav class="navigation"><ul>
  <li><a class="level-top" href="/">Start</a></li>
  <li><a class="level-top" href="/customer/account/login/">Einloggen</a></li>
  <li><a class="level-top" href="/category.html">Herren</a></li>
</ul></nav>
<form action="/catalogsearch/result/"><input id="search" name="q"></form>""",
    # artflash.de: в меню только страницы без товаров.
    "/menu-without-products.html": """<!doctype html>
<nav class="navigation"><a class="level-top" href="/about.html">Über uns</a></nav>""",
    "/about.html": "<!doctype html><p>Über uns</p>",
    "/category.html": """<!doctype html>
<ol class="product-items"><li class="product-item"><div class="product-item-info">
  <a class="product-item-link" href="/product.html">Shirt</a>
</div></li></ol>""",
    # Корзина без мини-корзины: «Zur Kasse» ведёт на чекаут, где баннер
    # согласия появляется уже после загрузки (как Amasty на autozubehoer-klemm.de).
    "/cart-banner.html": """<!doctype html>
<button data-role="proceed-to-checkout" onclick="location.href='/checkout-banner.html'">Zur Kasse</button>""",
    "/checkout-banner.html": """<!doctype html>
<form id="shipping">
  <select name="country_id"><option value="DE">Deutschland</option></select>
  <input name="postcode"><input name="city"><input name="street[0]">
</form>
<script>
setTimeout(() => {
  const banner = document.createElement('aside');
  banner.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.6)';
  banner.innerHTML = '<div style="background:#fff;width:320px;margin:120px auto">' +
    '<button id="accept">Cookies akzeptieren</button></div>';
  document.body.appendChild(banner);
  document.getElementById('accept').onclick = () => { window.__accepted = true; banner.remove(); };
}, 500);
</script>""",
}
# Добавление в корзину на фейковой карточке — как у Magento: корзина
# в mage-cache-storage и переход на страницу корзины.
_ADD_TO_CART_JS = """localStorage.setItem('mage-cache-storage', JSON.stringify({
    cart: {summary_count: 1, items: [{item_id: 1}], subtotalAmount: 10}
  }));
  location.href = '/cart.html';"""
FAKE_PAGES = {
    path: body.replace("%(add_to_cart)s", _ADD_TO_CART_JS) for path, body in FAKE_PAGES.items()
}


class _ShopHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - имя задано http.server
        body = FAKE_PAGES.get(self.path.split("?", 1)[0])
        if body is None:
            self.send_error(404)
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def shop_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ShopHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    try:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            yield browser
            browser.close()
    except Exception as exc:  # noqa: BLE001 - окружение без браузера
        pytest.skip(f"Chromium is not available: {exc}")


def test_open_product_to_checkout_reaches_address_form(browser, shop_url):
    page = browser.new_page()
    try:
        cav.open_product_to_checkout(page, shop_url)
        assert page.locator('input[name="postcode"]').is_visible()
        assert page.locator('input[name="city"]').is_visible()
        assert page.locator('input[name="street[0]"]').is_visible()
        assert page.locator('select[name="country_id"]').is_visible()
    finally:
        page.close()


# --- Баннеры согласия на cookie и клик сквозь оверлей ------------------------
# Разметка повторяет то, что встретилось на тестовых магазинах: баннер
# появляется через 1.5–2.5 с после загрузки, кнопки называются по-разному,
# перед баннером в DOM сотни скрытых элементов с «cookie» в классе.

@pytest.fixture
def blank_page(browser):
    page = browser.new_page()
    try:
        yield page
    finally:
        page.close()


def _banner(buttons_html, extra=""):
    """Фиксированный баннер внизу экрана; кнопки пишут свой id в window.__clicks."""
    return """<!doctype html><body><p>Shop</p>%s
<div id="banner" style="position:fixed;left:0;right:0;bottom:0;height:140px;background:#eee">
  <p>Wir verwenden Cookies.</p>%s
</div>
<script>
window.__clicks = [];
document.querySelectorAll('#banner [data-id]').forEach(el => el.addEventListener('click', e => {
  e.preventDefault();
  window.__clicks.push(el.dataset.id);
}));
</script></body>""" % (extra, buttons_html)


def test_dismiss_overlays_waits_for_banner_that_appears_after_load(blank_page):
    blank_page.set_content("""<!doctype html><body><p>Shop</p><script>
setTimeout(() => {
  const banner = document.createElement('div');
  banner.style.cssText = 'position:fixed;left:0;right:0;bottom:0;height:120px;background:#eee';
  banner.innerHTML = '<p>Wir verwenden Cookies</p><button id="accept">Alle akzeptieren</button>';
  document.body.appendChild(banner);
  document.getElementById('accept').onclick = () => { window.__accepted = true; banner.remove(); };
}, 1200);
</script></body>""")
    cav.dismiss_overlays(blank_page)
    assert blank_page.evaluate("window.__accepted === true")


@pytest.mark.parametrize(
    "label",
    [
        "Alle Cookies akzeptieren",
        "Cookies akzeptieren",
        "Alle zulassen",
        "Accept all cookies",
        "Akzeptieren und schließen",
    ],
)
def test_dismiss_overlays_accepts_common_wordings(blank_page, label):
    blank_page.set_content(_banner('<button data-id="accept">%s</button>' % label))
    cav.dismiss_overlays(blank_page)
    assert blank_page.evaluate("window.__clicks") == ["accept"]


def test_dismiss_overlays_reaches_link_button_behind_many_hidden_cookie_elements(blank_page):
    hidden = '<div class="cookie-details" style="display:none"></div>' * 8
    blank_page.set_content(
        _banner('<a href="#" data-id="accept">Alle akzeptieren</a>', extra=hidden)
    )
    cav.dismiss_overlays(blank_page)
    assert blank_page.evaluate("window.__clicks") == ["accept"]


def test_dismiss_overlays_never_rejects_or_opens_settings(blank_page):
    blank_page.set_content(
        _banner(
            '<button data-id="reject">Alle ablehnen</button>'
            '<button data-id="settings">Einstellungen</button>'
            '<button data-id="selection">Auswahl akzeptieren</button>'
            '<button data-id="accept">Alle akzeptieren</button>'
        )
    )
    cav.dismiss_overlays(blank_page)
    assert blank_page.evaluate("window.__clicks") == ["accept"]


def test_dismiss_overlays_closes_amasty_gdpr_modal(blank_page):
    # Amasty GDPR Cookie: у кнопки «разрешить» бывает текст «Einstellungen
    # speichern» (atlanta-bikes.de) — поэтому распознаём её по классу -allow.
    # Перед видимым окном — скрытый шаблон окна настроек с такой же кнопкой.
    blank_page.set_content("""<!doctype html><body>
<aside class="amgdprcookie-settings-template" style="display:none">
  <button class="amgdprcookie-button -allow -save" data-id="hidden-allow">Speichern</button>
</aside>
<aside class="modal-popup amgdprcookie-modal-container _show"
       style="position:fixed;inset:0;background:#fff">
  <button class="amgdprcookie-button -allow -save" data-id="allow">Einstellungen speichern</button>
  <button class="amgdprcookie-button -settings" data-id="settings">Sondereinstellungen</button>
  <button class="amgdprcookie-button -decline" data-id="decline">Cookies ablehnen</button>
</aside>
<script>
window.__clicks = [];
document.querySelectorAll('aside button').forEach(el => el.addEventListener('click', () => {
  window.__clicks.push(el.dataset.id);
  if (el.dataset.id === 'allow') document.querySelector('aside').style.display = 'none';
}));
</script></body>""")
    cav.dismiss_overlays(blank_page)
    assert blank_page.evaluate("window.__clicks") == ["allow"]


def test_dismiss_overlays_reaches_banner_in_open_shadow_root(blank_page):
    blank_page.set_content("""<!doctype html><body><div id="cmp-root"></div><script>
const root = document.getElementById('cmp-root').attachShadow({mode: 'open'});
root.innerHTML = '<div style="position:fixed;left:0;right:0;bottom:0;height:120px;background:#eee">' +
  '<button id="accept">Alle akzeptieren</button></div>';
root.getElementById('accept').onclick = () => { window.__accepted = true; };
</script></body>""")
    cav.dismiss_overlays(blank_page)
    assert blank_page.evaluate("window.__accepted === true")


def test_dismiss_overlays_ignores_accept_button_outside_a_banner(blank_page):
    # Обычная кнопка в содержимом страницы (например, условия в форме) — не баннер.
    blank_page.set_content("""<!doctype html><body><form>
  <p>Allgemeine Geschäftsbedingungen</p>
  <button type="button" onclick="window.__clicks.push('terms')">Akzeptieren</button>
</form><script>window.__clicks = [];</script></body>""")
    cav.dismiss_overlays(blank_page)
    assert blank_page.evaluate("window.__clicks") == []


BLOCKED_BUTTON = """<!doctype html><body>
<button id="target" style="margin:200px" onclick="window.__trusted = event.isTrusted">In den Warenkorb</button>
%s
</body>"""


def test_click_or_js_closes_blocking_banner_and_clicks_for_real(blank_page, monkeypatch):
    monkeypatch.setattr(cav, "CLICK_TIMEOUT_MS", 1000, raising=False)
    blank_page.set_content(BLOCKED_BUTTON % """
<div class="cookie-layer" style="position:fixed;inset:0;background:rgba(0,0,0,.5)">
  <div style="background:#fff;width:300px;margin:60px auto">
    <button onclick="this.closest('.cookie-layer').remove()">Alle Cookies akzeptieren</button>
  </div>
</div>""")
    assert cav._click_or_js(blank_page.locator("#target")) is True
    # isTrusted === true только у настоящего клика мышью, а не у el.click().
    assert blank_page.evaluate("window.__trusted") is True


def test_click_or_js_falls_back_to_dom_click_when_overlay_cannot_be_closed(blank_page, monkeypatch):
    monkeypatch.setattr(cav, "CLICK_TIMEOUT_MS", 500, raising=False)
    monkeypatch.setattr(cav, "OVERLAY_WAIT_MS", 300, raising=False)
    blank_page.set_content(
        BLOCKED_BUTTON % '<div style="position:fixed;inset:0;background:rgba(0,0,0,.5)"></div>'
    )
    assert cav._click_or_js(blank_page.locator("#target")) is True
    assert blank_page.evaluate("window.__trusted") is False


def test_go_to_checkout_closes_banner_shown_on_checkout_page(browser, shop_url):
    page = browser.new_page()
    try:
        page.goto(shop_url + "/cart-banner.html")
        cav.go_to_checkout(page)
        assert page.evaluate("window.__accepted === true")
    finally:
        page.close()


# --- Товар в корзину: как в задании 4 ---------------------------------------
# «Со страницы товара нажмите Add to Cart; из листинга/с главной сначала
# откройте товар; выберите обязательные опции (размер, цвет, …)».

@pytest.fixture
def fast_flow(monkeypatch):
    """Короткие ожидания: на локальных страницах баннеров и медленной загрузки нет."""
    for name, value in (
        ("FIRST_OVERLAY_WAIT_MS", 200),
        ("OVERLAY_WAIT_MS", 200),
        ("PRODUCT_LINK_TIMEOUT_MS", 1000),
        ("ADD_TO_CART_TIMEOUT_MS", 1000),
    ):
        monkeypatch.setattr(cav, name, value, raising=False)


def _reaches_address_form(browser, url):
    page = browser.new_page()
    try:
        cav.open_product_to_checkout(page, url)
        return page.locator('input[name="postcode"]').is_visible()
    finally:
        page.close()


def test_listing_opens_product_page_and_selects_required_option(browser, shop_url, fast_flow):
    assert _reaches_address_form(browser, shop_url + "/listing-options.html")


def test_option_is_selected_before_waiting_for_hidden_add_to_cart_button(browser, shop_url, fast_flow):
    assert _reaches_address_form(browser, shop_url + "/wizard.html")


def test_swatch_option_is_selected(browser, shop_url, fast_flow):
    assert _reaches_address_form(browser, shop_url + "/swatch.html")


def test_next_product_is_tried_when_first_cannot_be_bought(browser, shop_url, fast_flow):
    assert _reaches_address_form(browser, shop_url + "/listing-dealer.html")


def test_product_links_to_other_sites_are_never_opened(browser, shop_url, fast_flow):
    page = browser.new_page()
    requested = []
    page.on("request", lambda request: requested.append(request.url))
    try:
        cav.open_product_to_checkout(page, shop_url + "/listing-external.html")
        assert page.locator('input[name="postcode"]').is_visible()
    finally:
        page.close()
    assert not [url for url in requested if "example.invalid" in url]


def test_category_from_main_menu_is_used_when_start_page_has_no_products(browser, shop_url, fast_flow):
    assert _reaches_address_form(browser, shop_url + "/no-products.html")


def test_error_names_every_product_that_could_not_be_added(browser, shop_url, fast_flow):
    page = browser.new_page()
    try:
        with pytest.raises(cav.CheckoutFlowError) as error:
            cav.open_product_to_checkout(page, shop_url + "/listing-dealers-only.html")
    finally:
        page.close()
    assert "/dealer-only.html" in str(error.value)
    assert "/dealer-only-2.html" in str(error.value)


def test_error_without_product_links_names_the_start_page(browser, shop_url, fast_flow):
    page = browser.new_page()
    try:
        with pytest.raises(cav.CheckoutFlowError) as error:
            cav.open_product_to_checkout(page, shop_url + "/menu-without-products.html")
    finally:
        page.close()
    assert "/menu-without-products.html" in str(error.value)
