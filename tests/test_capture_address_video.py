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


class _FakeLink:
    def __init__(self, href):
        self.href = href

    def get_attribute(self, name):
        return self.href

    def click(self, timeout=None):
        raise AssertionError("click must not be used when href is available")


class _FakeNavPage:
    def __init__(self):
        self.url = "https://shop.example/catalog"
        self.goto_url = None

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_url = url


def test_open_product_link_navigates_by_href():
    page = _FakeNavPage()
    assert cav._open_product_link(page, _FakeLink("/product.html"), 1000) is True
    assert page.goto_url == "https://shop.example/product.html"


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
