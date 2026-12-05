"""Запись ввода почтового адреса на оформлении заказа Magento
с расширением QWFV (автодополнение и автозаполнение).

Инструмент идёт по таблице companies, для каждой компании без видео:
  1) при необходимости дополняет адрес через Impressum (задание 3);
  2) кладёт товар в корзину и доходит до формы адреса (задание 4);
  3) включает запись, когда форма видна;
  4) вводит страну, индекс, город и улицу по сценарию address_entry;
  5) останавливает запись, загружает видео и обновляет базу.

Запуск (сначала распакуйте расширение, см. README):
    python capture_address_video.py [--company "ACME GmbH"] [--limit N]
"""
import argparse
import json
import logging
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright
from psycopg2 import sql

import address_entry
import enrich_companies
import impressum
import magento_cart_agent as task4
import video_client
from qscript import _safe_filename

log = logging.getLogger("address_video")

ADDRESS_FIELDS = ("postcode", "city", "street", "house_no")

STATUS_OK = int(enrich_companies.Status.OK)
STATUS_ADDRESS_INCOMPLETE = int(enrich_companies.Status.ADDRESS_INCOMPLETE)
STATUS_ERROR = int(enrich_companies.Status.ERROR)
STATUS_NO_WEBSITE = int(enrich_companies.Status.NO_WEBSITE)

DEFAULT_SERVER = "http://127.0.0.1:8000"
DEFAULT_EXTENSION_DIR = os.path.join("extensions", "qwfv-integration-chrome-extension-1.0.0")
DEFAULT_PROFILE_DIR = ".chrome-profile"
DEFAULT_VIDEO_DIR = "video"
DEFAULT_OUTPUT = "address_results.json"
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720

PAGE_TIMEOUT_MS = 60_000
PRODUCT_LINK_TIMEOUT_MS = 15_000
CART_CONFIRM_TIMEOUT_MS = 20_000
CART_POLL_MS = 500
CHECKOUT_TIMEOUT_MS = 90_000
EXTENSION_WORKER_TIMEOUT_MS = 15_000
SUGGESTION_SELECTOR_DELAY_MS = 600

COMPANIES_SQL = """
SELECT c.*
FROM companies c
LEFT JOIN videos v ON v.company_name = c.company_name
WHERE v.company_name IS NULL
"""

# Кнопки добавления в корзину Magento и типовых тем.
ADD_TO_CART_SELECTORS = (
    "#product-addtocart-button",
    "button.tocart",
    "button.action.tocart",
    "button[name='add']",
    "input[name='add']",
)
PRODUCT_LINK_SELECTORS = (
    "a.product-item-link",
    ".product-item-info a.product-item-photo",
    "ol.product-items a.product-item-link",
    "a[href*='/catalog/product/view/']",
    ".product-item-info a",
    ".products-grid a[href]",
)
SEARCH_INPUT_SELECTORS = (
    "input#search",
    "input[name='q']",
    "input[type='search']",
)
CART_TOGGLE_SELECTORS = (
    "a.showcart",
    "[data-block='minicart'] a.action.showcart",
    "a[href*='/checkout/cart']",
)
PROCEED_SELECTORS = (
    "button[data-role='proceed-to-checkout']",
    "a[data-role='proceed-to-checkout']",
    "button:has-text('Zur Kasse')",
    "a:has-text('Zur Kasse')",
    "button:has-text('Proceed to Checkout')",
    "a:has-text('Proceed to Checkout')",
)
COOKIE_BUTTON_SELECTORS = (
    "#btn-cookie-allow",
    "#onetrust-accept-btn-handler",
    "[data-testid='uc-accept-all-button']",
    "#usercentrics-root [data-testid='uc-accept-all-button']",
    "button#btn-cookie-allow",
    ".cc-btn.cc-allow",
    ".cc-allow",
)
COOKIE_CONTAINERS = (
    "[class*='cookie' i]",
    "[id*='cookie' i]",
    "[class*='consent' i]",
    "[id*='consent' i]",
    "[role='dialog']",
    "dialog",
)
COOKIE_TEXTS = (
    "Alle akzeptieren",
    "Alles akzeptieren",
    "Akzeptieren",
    "Zustimmen",
    "Einverstanden",
    "Ich stimme zu",
    "Accept all",
    "Accept All",
    "I agree",
)
AGE_CONTAINERS = (
    "[id*='age-verification' i]",
    "[class*='age-verification' i]",
    "[id*='ageverification' i]",
    "[class*='ageverification' i]",
    "[id*='age-gate' i]",
    "[class*='age-gate' i]",
)
AGE_TEXTS = (
    "Bestätigen",
    "Ja, ich bin 18",
    "Ich bin 18",
    "Ich bin über 18",
    "Ich bin mindestens 18",
    "Einverstanden",
    "Ja",
    "Weiter",
)

PLATFORM_JS = """() => {
    const html = document.documentElement ? document.documentElement.outerHTML.toLowerCase() : '';
    let magento = false;
    let shopify = false;
    try {
        magento = localStorage.getItem('mage-cache-storage') != null;
        shopify = Object.keys(localStorage).some(key => key.startsWith('shopify:'));
    } catch (error) {}
    if (magento || html.includes('data-mage-init') || html.includes('mage/cookies')) return 'magento';
    if (shopify || html.includes('cdn.shopify.com')) return 'shopify';
    if (html.includes('shopware')) return 'shopware';
    if (html.includes('woocommerce') || html.includes('/wp-content/')) return 'woocommerce';
    return 'unknown';
}"""
CLOUDFLARE_TITLES = ("just a moment", "attention required")


class CheckoutFlowError(RuntimeError):
    """Не удалось пройти путь сайт → товар → корзина → форма адреса."""


# --- Адрес и результаты -----------------------------------------------------

def empty(value) -> bool:
    return value is None or not str(value).strip()


def missing_address_fields(row) -> list:
    """Какие из четырёх столбцов адреса пусты (NULL или пробелы)."""
    return [field for field in ADDRESS_FIELDS if empty(row.get(field))]


def merge_address(row, parts) -> dict:
    """Итоговый адрес: непустые значения строки не перезаписываются частями Impressum."""
    parts = parts if isinstance(parts, dict) else {}
    merged = {}
    for field in ADDRESS_FIELDS:
        value = row.get(field)
        if empty(value):
            value = parts.get(field)
        merged[field] = None if empty(value) else str(value).strip()
    return merged


def result_record(
    company_name,
    status="error",
    video_path=None,
    video_url=None,
    address_source="DB",
    country="",
    city_autofilled=False,
    street_suggested=False,
    error=None,
) -> dict:
    return {
        "company_name": company_name,
        "status": status,
        "video_path": video_path,
        "video_url": video_url,
        "address_source": address_source,
        "country": country,
        "city_autofilled": city_autofilled,
        "street_suggested": street_suggested,
        "error": error,
    }


def safe_video_name(company_name) -> str:
    return "address_%s.webm" % (_safe_filename(company_name).rstrip(" ._") or "video")


def extension_id_from_url(url):
    """chrome-extension://<id>/... → <id>; иначе None."""
    prefix = "chrome-extension://"
    if not url or not url.startswith(prefix):
        return None
    parts = url.split("/")
    return parts[2] if len(parts) > 2 and parts[2] else None


def build_companies_query(company=None, limit=None):
    sql = COMPANIES_SQL
    params = []
    if company:
        sql += " AND c.company_name = %s"
        params.append(company)
    sql += " ORDER BY c.id"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    return sql, params


# --- База данных ------------------------------------------------------------

def select_companies(conn, company=None, limit=None):
    sql, params = build_companies_query(company=company, limit=limit)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def update_address(conn, row_id, values, status=None):
    """Пишет только пустые столбцы адреса; непустые значения не трогает.

    Имена колонок передаются через psycopg2.sql.Identifier, значения — только
    %s-параметрами: ни одна строка из данных в текст SQL не подставляется.
    """
    sets = []
    params = []
    values = values if isinstance(values, dict) else {}
    for column in ADDRESS_FIELDS:
        value = values.get(column)
        if empty(value):
            continue
        identifier = sql.Identifier(column)
        sets.append(
            sql.SQL("{} = CASE WHEN {} IS NULL OR BTRIM({}) = '' THEN %s ELSE {} END").format(
                identifier, identifier, identifier, identifier
            )
        )
        params.append(str(value).strip())
    if status is not None:
        sets.append(sql.SQL("status = %s"))
        params.append(int(status))
    sets.append(sql.SQL("updated_at = NOW()"))
    params.append(row_id)
    query = sql.SQL("UPDATE companies SET {} WHERE id = %s").format(
        sql.SQL(", ").join(sets)
    )
    with conn, conn.cursor() as cur:
        cur.execute(query, params)


def set_status(conn, row_id, status):
    with conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s",
            (int(status), row_id),
        )


def _impressum_address_parts(row, api_key):
    """Нested postal_address из Task 3; при пустом JSON — одна повторная попытка."""
    result = enrich_companies.process_company(row, api_key)
    raw = result.get("raw_json")
    if isinstance(raw, dict) and isinstance(raw.get("postal_address"), dict):
        return raw["postal_address"]
    if result.get("status") == enrich_companies.Status.PARSING_FAILED:
        log.info("%r: empty Impressum JSON, retrying once", row.get("company_name"))
        result = enrich_companies.process_company(row, api_key)
        raw = result.get("raw_json")
        if isinstance(raw, dict) and isinstance(raw.get("postal_address"), dict):
            return raw["postal_address"]
    return {}


def ensure_address(conn, row, api_key):
    """дополнить пустые поля адреса через Impressum.

    Возвращает (адрес или None, источник "DB"/"Impressum"). Если после
    извлечения адрес всё ещё неполный — статус 3 и None.
    """
    missing = missing_address_fields(row)
    if not missing:
        return merge_address(row, {}), "DB"

    parts = {}
    if api_key:
        try:
            parts = _impressum_address_parts(row, api_key)
        except Exception as exc:  # noqa: BLE001 - сеть/robots/DeepSeek: адрес просто не дополнится
            log.warning("%r: Impressum extraction failed: %s", row.get("company_name"), exc)
    else:
        log.warning(
            "%r: DEEPSEEK_API_KEY is not set, Impressum fallback skipped",
            row.get("company_name"),
        )

    # Частично найденные значения сохраняем, неполный адрес — статус 3.
    update_address(conn, row["id"], parts)
    merged = merge_address(row, parts)
    if any(empty(merged[field]) for field in ADDRESS_FIELDS):
        set_status(conn, row["id"], STATUS_ADDRESS_INCOMPLETE)
        return None, "Impressum"
    return merged, "Impressum"


# --- Браузер: оверлеи, корзина, оформление ---------------------------------

def _click_if_visible(page, locator) -> bool:
    try:
        if locator.count() and locator.first.is_visible():
            locator.first.click(timeout=1000)
            page.wait_for_timeout(300)
            return True
    except PlaywrightError:
        pass
    return False


def dismiss_overlays(page) -> None:
    """Закрывает cookie-баннеры, согласия и age-gate (задание 4)."""
    clicked_cookie = False

    # Usercentrics и подобные виджеты: кнопка в открытом shadow DOM.
    for selector in COOKIE_BUTTON_SELECTORS:
        if _click_if_visible(page, page.locator(selector)):
            clicked_cookie = True
            break

    if not clicked_cookie:
        for container_selector in COOKIE_CONTAINERS:
            try:
                containers = page.locator(container_selector)
                count = min(containers.count(), 5)
            except PlaywrightError:
                continue
            for index in range(count):
                container = containers.nth(index)
                try:
                    if not container.is_visible():
                        continue
                except PlaywrightError:
                    continue
                for text in COOKIE_TEXTS:
                    pattern = re.compile(r"^\s*%s\s*$" % re.escape(text), re.IGNORECASE)
                    for role in ("button", "link"):
                        if _click_if_visible(page, container.get_by_role(role, name=pattern)):
                            clicked_cookie = True
                            break
                    if clicked_cookie:
                        break
                if clicked_cookie:
                    break
            if clicked_cookie:
                break

    if not clicked_cookie:
        for text in COOKIE_TEXTS:
            pattern = re.compile(r"^\s*%s\s*$" % re.escape(text), re.IGNORECASE)
            if _click_if_visible(page, page.get_by_role("button", name=pattern)):
                clicked_cookie = True
                break

    # Age-gate (алкоголь и т.п.): кликаем только внутри окна подтверждения возраста.
    for selector in AGE_CONTAINERS:
        try:
            containers = page.locator(selector)
            count = min(containers.count(), 5)
        except PlaywrightError:
            continue
        for index in range(count):
            container = containers.nth(index)
            try:
                if not container.is_visible():
                    continue
            except PlaywrightError:
                continue
            for text in AGE_TEXTS:
                pattern = re.compile(r"^\s*%s\s*$" % re.escape(text), re.IGNORECASE)
                if _click_if_visible(page, container.get_by_role("button", name=pattern)):
                    page.wait_for_timeout(300)
                    return


def detect_platform(page) -> str:
    """magento / shopify / shopware / woocommerce / unknown по DOM и localStorage."""
    try:
        return str(page.evaluate(PLATFORM_JS) or "unknown").strip().lower()
    except PlaywrightError:
        return "unknown"


def is_cloudflare(page) -> bool:
    try:
        title = page.title().lower()
    except PlaywrightError:
        return False
    return any(marker in title for marker in CLOUDFLARE_TITLES)


def _click_or_js(locator) -> bool:
    """Клик, а при перехвате оверлеем — программный click через DOM."""
    try:
        locator.click(timeout=5000)
        return True
    except PlaywrightError:
        try:
            locator.evaluate("el => el.click()")
            return True
        except PlaywrightError:
            return False


def _wait_domcontentloaded(page, timeout_ms) -> None:
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        pass


def _form_visible(page) -> bool:
    return address_entry.find_visible(page, address_entry.POSTCODE_SELECTORS) is not None


def find_any(page, selectors):
    """Первый элемент по селектору без требования видимости.

    На главной Magento товарные плитки бывают скрыты (карусель, ленивая
    загрузка), но href у них настоящий — перейти по нему достаточно.
    """
    for selector in selectors:
        try:
            candidates = page.locator(selector)
            if candidates.count():
                return candidates.first
        except PlaywrightError:
            continue
    return None


def _search_for_product(page, page_timeout_ms) -> bool:
    search = address_entry.find_visible(page, SEARCH_INPUT_SELECTORS)
    if search is None:
        return False
    try:
        # fill не требует клика мышью, поэтому баннер не перехватывает действие.
        search.fill("a", timeout=5000)
        page.keyboard.press("Enter")
        _wait_domcontentloaded(page, page_timeout_ms)
        dismiss_overlays(page)
        return True
    except PlaywrightError:
        return False


def _open_product_link(page, link, page_timeout_ms) -> bool:
    """Переход по href надёжнее клика: плитка товара бывает вне viewport."""
    href = (link.get_attribute("href") or "").strip()
    if href and not href.lower().startswith(("javascript:", "#", "mailto:", "tel:")):
        page.goto(urljoin(page.url, href), wait_until="domcontentloaded", timeout=page_timeout_ms)
        return True
    try:
        link.click(timeout=5000)
        _wait_domcontentloaded(page, page_timeout_ms)
        return True
    except PlaywrightError:
        return False


def _select_required_options(page) -> None:
    """По возможности выбирает обязательные опции товара (размер, цвет, ...)."""
    forms = page.locator("form#product_addtocart_form, form[action*='checkout/cart/add']")
    try:
        if not forms.count():
            return
        form = forms.first
        for select in form.locator("select").all():
            try:
                if not select.is_visible() or (select.input_value() or "").strip():
                    continue
                for option in select.locator("option").all():
                    value = (option.get_attribute("value") or "").strip()
                    if value:
                        select.select_option(value=value)
                        break
            except PlaywrightError:
                continue

        seen_names = set()
        radios = form.locator("input[type='radio']")
        for index in range(min(radios.count(), 50)):
            radio = radios.nth(index)
            if not radio.is_visible():
                continue
            name = radio.get_attribute("name") or ""
            if name in seen_names:
                continue
            seen_names.add(name)
            try:
                radio.check(timeout=1000)
            except PlaywrightError:
                pass
    except PlaywrightError:
        pass


def find_add_to_cart(page, timeout_ms=0):
    return address_entry.find_visible(page, ADD_TO_CART_SELECTORS, timeout_ms=timeout_ms)


def cart_in_page(page) -> bool:
    try:
        raw = page.evaluate(task4.READ_CART_JS)
    except PlaywrightError:
        return False
    return bool(task4.summarize_cart(raw).get("in_cart"))


def wait_for_cart(page, timeout_ms=CART_CONFIRM_TIMEOUT_MS) -> bool:
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        if cart_in_page(page):
            return True
        if time.monotonic() >= deadline:
            return False
        page.wait_for_timeout(CART_POLL_MS)


def open_product_to_checkout(page, url, page_timeout_ms=PAGE_TIMEOUT_MS) -> None:
    """открыть сайт, положить товар в корзину и дойти до формы адреса."""
    response = page.goto(url, wait_until="domcontentloaded", timeout=page_timeout_ms)
    if response is not None and response.status in (401, 403, 429):
        raise CheckoutFlowError("company site blocked the request (HTTP %s)" % response.status)
    dismiss_overlays(page)
    if is_cloudflare(page):
        raise CheckoutFlowError("blocked by Cloudflare")

    platform = detect_platform(page)
    if platform not in ("magento", "unknown"):
        raise CheckoutFlowError("not a Magento shop (platform: %s)" % platform)

    if find_add_to_cart(page) is None:
        link = address_entry.find_visible(
            page, PRODUCT_LINK_SELECTORS, timeout_ms=PRODUCT_LINK_TIMEOUT_MS
        ) or find_any(page, PRODUCT_LINK_SELECTORS)
        if link is None:
            _search_for_product(page, page_timeout_ms)
            link = address_entry.find_visible(
                page, PRODUCT_LINK_SELECTORS, timeout_ms=PRODUCT_LINK_TIMEOUT_MS
            ) or find_any(page, PRODUCT_LINK_SELECTORS)
        if link is not None:
            _open_product_link(page, link, page_timeout_ms)
            _wait_domcontentloaded(page, page_timeout_ms)
            dismiss_overlays(page)

    add_button = find_add_to_cart(page, timeout_ms=10_000)
    if add_button is None:
        raise CheckoutFlowError("add-to-cart button was not found on %s" % page.url)

    _select_required_options(page)
    add_button = find_add_to_cart(page, timeout_ms=5_000) or add_button
    # Клик может сразу увести на /checkout/cart/ — это не ошибка.
    _click_or_js(add_button)
    if not wait_for_cart(page):
        raise CheckoutFlowError("the cart was not confirmed after clicking add-to-cart")

    go_to_checkout(page, page_timeout_ms=page_timeout_ms)


def go_to_checkout(page, page_timeout_ms=PAGE_TIMEOUT_MS) -> None:
    """Кнопка корзины → «Zur Kasse» → форма адреса на экране."""
    dismiss_overlays(page)

    if not _form_visible(page):
        cart_toggle = address_entry.find_visible(page, CART_TOGGLE_SELECTORS, timeout_ms=5000)
        if cart_toggle is not None:
            _click_or_js(cart_toggle)
            page.wait_for_timeout(800)
            dismiss_overlays(page)

    if not _form_visible(page):
        proceed = address_entry.find_visible(page, PROCEED_SELECTORS, timeout_ms=10_000)
        if proceed is not None:
            _click_or_js(proceed)
            _wait_domcontentloaded(page, page_timeout_ms)
        else:
            parts = urlsplit(page.url)
            page.goto(
                "%s://%s/checkout/" % (parts.scheme or "https", parts.netloc),
                wait_until="domcontentloaded",
                timeout=page_timeout_ms,
            )

    controls = address_entry.wait_for_address_form(page, timeout_ms=CHECKOUT_TIMEOUT_MS)
    try:
        controls["postcode"].scroll_into_view_if_needed(timeout=5000)
        controls["street"].scroll_into_view_if_needed(timeout=5000)
    except PlaywrightError:
        pass


# --- Расширение и запись ----------------------------------------------------

class _ProbeHandler(BaseHTTPRequestHandler):
    """Крошечная страница для проверки, что content script расширения внедрился."""

    def do_GET(self):  # noqa: N802 - имя задано http.server
        body = b"<!doctype html><html><body>qwfv probe</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _verify_content_script(context, timeout_ms):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProbeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    page = context.new_page()
    try:
        page.goto(
            "http://127.0.0.1:%d/" % server.server_address[1],
            wait_until="domcontentloaded",
            timeout=timeout_ms,
        )
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            try:
                urls = page.evaluate(
                    """() => Array.from(document.querySelectorAll('link,script,img,iframe'))
                        .map(el => el.href || el.src || '')
                        .filter(url => url.startsWith('chrome-extension://'))"""
                )
            except PlaywrightError:
                urls = []
            for url in urls:
                extension_id = extension_id_from_url(url)
                if extension_id:
                    return extension_id
            if time.monotonic() >= deadline:
                return None
            page.wait_for_timeout(200)
    finally:
        try:
            page.close()
        except Exception:  # noqa: BLE001
            pass
        server.shutdown()
        server.server_close()


def verify_extension(context, timeout_ms=EXTENSION_WORKER_TIMEOUT_MS) -> str:
    """проверить, что расширение действительно загрузилось."""
    workers = list(context.service_workers)
    if not workers:
        try:
            workers = [context.wait_for_event("serviceworker", timeout=min(timeout_ms, 5000))]
        except PlaywrightTimeoutError:
            workers = []
    for worker in workers:
        extension_id = extension_id_from_url(worker.url)
        if extension_id:
            return extension_id

    extension_id = _verify_content_script(context, timeout_ms)
    if extension_id:
        return extension_id
    raise RuntimeError(
        "QWFV extension did not load: no chrome-extension:// service worker or content script"
    )


def write_results(path, results) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(results, handle, ensure_ascii=False, indent=2)


def process_company(context, conn, row, args, api_key) -> dict:
    """Одна компания: адрес → корзина/чекаут → запись → загрузка → БД."""
    company = row["company_name"]
    record = result_record(company)

    address, source = ensure_address(conn, row, api_key)
    record["address_source"] = source
    if address is None:
        record["status"] = "address_incomplete"
        record["error"] = "postcode/city/street/house_no could not be completed"
        log.info("%r: address incomplete, skipped", company)
        return record

    web = impressum.normalize_url(row.get("web"))
    if web is None:
        set_status(conn, row["id"], STATUS_NO_WEBSITE)
        record["error"] = "companies.web is empty"
        log.info("%r: no website", company)
        return record

    os.makedirs(args.video_dir, exist_ok=True)
    video_path = os.path.join(args.video_dir, safe_video_name(company))
    if os.path.exists(video_path):
        os.remove(video_path)

    page = context.new_page()
    recording = False
    try:
        open_product_to_checkout(page, web)
        # Запись начинается ровно в момент, когда форма адреса видна.
        address_entry.wait_for_address_form(page, timeout_ms=10_000)
        page.screencast.show_actions(cursor="pointer", duration=600)
        page.screencast.start(
            path=video_path,
            size={"width": args.width, "height": args.height},
        )
        recording = True

        result = address_entry.run_address_scenario(
            page,
            address,
            suggestion_selectors=address_entry.parse_selectors(args.suggestion_selectors),
        )

        page.screencast.stop()
        recording = False
        if not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
            raise RuntimeError("the screencast produced no video file")

        video_url = video_client.UploadVideo(args.server, video_path, company)
        update_address(conn, row["id"], address, status=STATUS_OK)
        record.update(
            status="ok",
            video_path=video_path,
            video_url=video_url,
            country=result.country,
            city_autofilled=result.city_autofilled,
            street_suggested=result.street_suggested,
            error=None,
        )
        log.info("%r: ok, video %s", company, video_url)
    except address_entry.AddressScenarioError as exc:
        log.exception("%r: address scenario failed", company)
        record["status"] = "address_incomplete"
        record["error"] = "%s: %s" % (type(exc).__name__, exc)
        if recording:
            try:
                page.screencast.stop()
            except Exception:  # noqa: BLE001 - запись могла не стартовать
                pass
        try:
            update_address(conn, row["id"], address, status=STATUS_ADDRESS_INCOMPLETE)
        except Exception:  # noqa: BLE001 - база могла стать недоступной
            log.exception("%r: could not update status", company)
    except Exception as exc:  # noqa: BLE001 - сбой компании не останавливает пакет
        log.exception("%r: failed", company)
        record["status"] = "error"
        record["error"] = "%s: %s" % (type(exc).__name__, exc)
        if recording:
            try:
                page.screencast.stop()
            except Exception:  # noqa: BLE001 - запись могла не стартовать
                pass
        try:
            update_address(conn, row["id"], address, status=STATUS_ERROR)
        except Exception:  # noqa: BLE001 - база могла стать недоступной
            log.exception("%r: could not update status", company)
    finally:
        try:
            page.close()
        except Exception:  # noqa: BLE001
            pass
    return record


# --- CLI --------------------------------------------------------------------

def env_flag(name) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def env_int(name, default):
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        sys.exit("%s must be an integer, got %r" % (name, value))


def parse_args(argv=None):
    # .env читается до того, как argparse возьмёт значения по умолчанию из окружения.
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument(
        "--env-file",
        default=os.environ.get("QWFV_ENV_FILE", ".env"),
        help="path to .env file",
    )
    pre_args, _ = pre_parser.parse_known_args(argv)
    enrich_companies.load_dotenv(pre_args.env_file)

    parser = argparse.ArgumentParser(
        parents=[pre_parser],
        description="Record the checkout address entry with the QWFV extension.",
    )
    parser.add_argument("--company", default=os.environ.get("QWFV_COMPANY"), help="process only this company")
    parser.add_argument(
        "--limit",
        type=int,
        default=env_int("QWFV_LIMIT", None),
        help="process at most N companies",
    )
    parser.add_argument(
        "--extension-dir",
        default=os.environ.get("QWFV_EXTENSION_DIR", DEFAULT_EXTENSION_DIR),
        help="unpacked QWFV extension (the folder with manifest.json)",
    )
    parser.add_argument(
        "--profile-dir",
        default=os.environ.get("QWFV_PROFILE_DIR", DEFAULT_PROFILE_DIR),
        help="persistent Chrome profile directory",
    )
    parser.add_argument(
        "--server",
        default=os.environ.get("QWFV_SERVER", DEFAULT_SERVER),
        help="web-service base URL for POST /upload",
    )
    parser.add_argument(
        "--video-dir",
        default=os.environ.get("QWFV_VIDEO_DIR", DEFAULT_VIDEO_DIR),
        help="directory for recorded videos",
    )
    parser.add_argument("--width", type=int, default=env_int("QWFV_WIDTH", DEFAULT_WIDTH))
    parser.add_argument("--height", type=int, default=env_int("QWFV_HEIGHT", DEFAULT_HEIGHT))
    parser.add_argument(
        "--stop-on-first",
        action="store_true",
        default=env_flag("QWFV_STOP_ON_FIRST"),
        help="stop after the first processed company",
    )
    parser.add_argument(
        "--output",
        default=os.environ.get("QWFV_OUTPUT", DEFAULT_OUTPUT),
        help="per-company results JSON",
    )
    parser.add_argument(
        "--suggestion-selectors",
        default=os.environ.get("QWFV_SUGGESTION_SELECTORS"),
        help="comma-separated suggestion-list selectors",
    )
    return parser.parse_args(argv)


def run(args):
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        log.warning("DEEPSEEK_API_KEY is not set: the Impressum fallback cannot run")

    extension = os.path.abspath(args.extension_dir)
    if not os.path.isfile(os.path.join(extension, "manifest.json")):
        sys.exit(
            "QWFV extension is not installed at %s (the folder must contain manifest.json; "
            "see README)" % extension
        )
    os.makedirs(args.video_dir, exist_ok=True)

    conn = enrich_companies.connect()
    try:
        rows = select_companies(conn, company=args.company, limit=args.limit)
        if not rows:
            log.info("No companies without a video")
            write_results(args.output, [])
            return []
        log.info("Companies to process: %d", len(rows))

        results = []
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                args.profile_dir,
                headless=False,
                args=[
                    "--disable-extensions-except=%s" % extension,
                    "--load-extension=%s" % extension,
                ],
                viewport={"width": args.width, "height": args.height},
            )
            try:
                extension_id = verify_extension(context)
                log.info("QWFV extension loaded: chrome-extension://%s", extension_id)
                for index, row in enumerate(rows, start=1):
                    log.info("[%d/%d] %s", index, len(rows), row["company_name"])
                    results.append(process_company(context, conn, row, args, api_key))
                    write_results(args.output, results)
                    if args.stop_on_first:
                        log.info("Stopping after the first company (--stop-on-first)")
                        break
            finally:
                context.close()
    finally:
        conn.close()
    log.info("Results written to %s", args.output)
    return results


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    run(parse_args(argv))


if __name__ == "__main__":
    main()
