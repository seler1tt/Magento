"""AI-агент для браузера: добавляет товар Magento в корзину и снимает форму оформления заказа.

Запуск:
    python magento_cart_agent.py --urls urls.txt [--stop-on-success] [--channel chrome]

Для каждого URL запускается собственный Chromium (Playwright) с портом удалённой отладки, к нему по CDP
подключается Browser-Use, а агент сам определяет страницу, закрывает оверлеи, добавляет товар в корзину,
проверяет её инструментом verify_magento_cart и доходит до формы адреса доставки.

Ключ DeepSeek — DEEPSEEK_API_KEY (окружение или .env). Остальные настройки — MAGENTO_* или флаги CLI.
"""
import argparse
import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit

from dotenv import load_dotenv

log = logging.getLogger("magento_cart")

DEFAULT_CDP_PORT = 9222
CDP_READY_TIMEOUT_S = 30
DEFAULT_MAX_STEPS = 40
DEFAULT_TIMEOUT_S = 600
DEFAULT_SCREENSHOT_DIR = "checkout_screenshots"
DEFAULT_OUTPUT = "results.json"
DEFAULT_MODEL = "deepseek:deepseek-flash"

# URL, который обрабатывается сейчас: verify_magento_cart читает корзину только со страниц этого хоста.
CURRENT_URL = None


def normalize_url(url: str) -> str:
    return url if "://" in url else "https://" + url


def read_urls(path):
    """URL из файла: пустые строки и строки с # пропускаются, «голые» домены получают https://."""
    urls = []
    with open(path, encoding="utf-8") as urls_file:
        for line in urls_file:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            urls.append(normalize_url(line))
    return urls


# === Launcher: собственный Chromium через Playwright ===
# Скрывает признаки автоматизации; свой скрипт можно передать через --stealth-js.
STEALTH_SCRIPT = r"""
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['de-DE', 'de', 'en-US', 'en'] });
Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
window.chrome = window.chrome || { runtime: {} };
"""
DEFAULT_VIEWPORT = {"width": 1280, "height": 800}


def parse_proxy(proxy):
    """scheme://[user:pass@]host[:port] -> словарь proxy для Playwright."""
    parts = urlsplit(proxy)
    server = f"{parts.scheme}://{parts.hostname}"
    if parts.port:
        server += f":{parts.port}"
    result = {"server": server}
    if parts.username:
        result["username"] = parts.username
    if parts.password:
        result["password"] = parts.password
    return result


def load_cookies(path):
    """Cookies из JSON-файла: список объектов в формате context.add_cookies()."""
    with open(path, encoding="utf-8") as cookies_file:
        return json.load(cookies_file)


async def wait_for_cdp(port, timeout_s=CDP_READY_TIMEOUT_S):
    """Опрашивает /json/version, пока CDP-эндпоинт не начнёт отвечать."""
    url = f"http://127.0.0.1:{port}/json/version"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        await asyncio.sleep(0.5)
    raise RuntimeError(f"CDP endpoint {url} did not respond within {timeout_s}s")


async def launch_browser(playwright, args, user_data_dir):
    """Запускает persistent context (ровно один контекст) с открытым портом удалённой отладки."""
    options = {
        "headless": args.headless,
        "viewport": DEFAULT_VIEWPORT,
        "args": [
            f"--remote-debugging-port={args.cdp_port}",
            # Новые версии Chromium без этого флага отклоняют WebSocket-подключения по CDP.
            "--remote-allow-origins=*",
        ],
    }
    if args.channel:
        options["channel"] = args.channel
    if args.executable_path:
        options["executable_path"] = args.executable_path
    if args.proxy:
        options["proxy"] = parse_proxy(args.proxy)
    if args.user_agent:
        options["user_agent"] = args.user_agent

    context = await playwright.chromium.launch_persistent_context(user_data_dir, **options)
    if args.stealth_js:
        with open(args.stealth_js, encoding="utf-8") as stealth_file:
            await context.add_init_script(stealth_file.read())
    else:
        await context.add_init_script(STEALTH_SCRIPT)
    if args.cookies:
        await context.add_cookies(load_cookies(args.cookies))
    await wait_for_cdp(args.cdp_port)
    log.info("Chromium started, CDP on http://127.0.0.1:%d", args.cdp_port)
    return context


# === CDP-мост и инструмент verify_magento_cart ===
READ_CART_JS = """
(() => {
  const raw = localStorage.getItem('mage-cache-storage');
  if (raw == null) return { found: false };
  const data = JSON.parse(raw);
  return { found: true, cart: (data && data.cart) ? data.cart : null };
})()
"""


def cdp_url(port):
    return f"http://127.0.0.1:{port}"


def host_matches(page_url, current_url):
    """Хост страницы совпадает с хостом текущего URL (допускаются www. и поддомены)."""
    if not current_url:
        return False
    page_host = (urlsplit(page_url).hostname or "").lower()
    current_host = (urlsplit(current_url).hostname or "").lower()
    if page_host.startswith("www."):
        page_host = page_host[4:]
    if current_host.startswith("www."):
        current_host = current_host[4:]
    if not page_host or not current_host:
        return False
    return page_host == current_host or page_host.endswith("." + current_host)


def summarize_cart(raw):
    """Компактный JSON для модели из результата READ_CART_JS."""
    if not raw or not raw.get("found"):
        return {"in_cart": False, "found": False, "summary_count": 0, "items_count": 0, "subtotal": None}
    cart = raw.get("cart") or {}
    items = cart.get("items") or []
    try:
        summary_count = int(cart.get("summary_count") or 0)
    except (TypeError, ValueError):
        summary_count = 0
    items_count = len(items)
    return {
        "in_cart": summary_count > 0 or items_count > 0,
        "found": True,
        "summary_count": summary_count,
        "items_count": items_count,
        "subtotal": cart.get("subtotalAmount"),
    }


async def read_cart(port):
    """Читает mage-cache-storage через CDP со страниц хоста CURRENT_URL (ground truth)."""
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.connect_over_cdp(cdp_url(port))
        try:
            best = {"found": False}
            for context in browser.contexts:
                for page in context.pages:
                    if not host_matches(page.url, CURRENT_URL):
                        continue
                    try:
                        raw = await page.evaluate(READ_CART_JS)
                    except Exception as exc:
                        log.debug("cart read failed on %s: %s", page.url, exc)
                        continue
                    if raw.get("found"):
                        best = raw
                        if summarize_cart(raw)["in_cart"]:
                            return summarize_cart(raw)
            return summarize_cart(best)
        finally:
            # connect_over_cdp().close() только отключается, общий браузер остаётся жить.
            await browser.close()


def build_tools(port):
    """Tools с verify_magento_cart: у инструмента нет хэндла страницы, поэтому он сам подключается по CDP."""
    from browser_use import Tools

    tools = Tools()

    @tools.action(
        "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key from the "
        "page's localStorage and reports whether an item is actually in the cart. Call it "
        "after clicking 'Add to Cart' to confirm the item landed. Returns JSON "
        "with 'in_cart', 'summary_count', 'items_count', 'subtotal'."
    )
    async def verify_magento_cart() -> str:
        try:
            return json.dumps(await read_cart(port), ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"in_cart": False, "error": str(exc)}, ensure_ascii=False)

    return tools


# === LLM и промпт задачи ===
# Строки моделей маршрутизируются через провайдеры pydantic-ai. Для DeepSeek это важно: режим размышлений
# отклоняет принудительный tool_choice (400), а провайдер deepseek: отключает размышления, когда он нужен.
PROVIDER_PREFIXES = {
    "deepseek": "deepseek",
    "openrouter": "openrouter",
    "openai": "openai",
    "anthropic": "anthropic",
    "google": "google-gla",
}
PROVIDER_KEY_ENVS = {
    "deepseek": "DEEPSEEK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GOOGLE_API_KEY",
}
REPORT_PREFIX = "REPORT:"

TASK_PROMPT = """Open {url} and add one product to the shopping cart, then reach the checkout shipping address form.

Follow these steps in order. Look at the page, do not assume anything about it.

1. IDENTIFY AND INSPECT. First work out the shop platform (Magento, Shopify, WooCommerce, Shopware, JTL, ...) \
and whether the site is protected by Cloudflare ("Just a moment..." / "Attention Required" / CAPTCHA \
interstitial, __cf_bm cookie, HTTP 403). Then work out which page you landed on (home page, category grid, \
product page, search/CMS/cart/error page). If Cloudflare blocks you, report "blocked by Cloudflare" and finish; \
do not keep retrying.

2. OVERLAYS. Close cookie banners, consent managers (Usercentrics / CookieFirst / eRecht24), newsletter popups, \
age/region gates and chat widgets. Prefer "Accept all" / "Alle akzeptieren" / "Alles akzeptieren"; any way of \
closing them is fine. Check again after every navigation. A hard CAPTCHA or a login wall is a stated blocker.

3. ADD TO CART. On a product page click "Add to Cart". From a listing or the home page open a product first. \
Choose required options (size, colour, ...).

4. VERIFY. Call verify_magento_cart as a tool / function call, NOT as Python code. Finish only after it \
returns in_cart: true. If the platform is not Magento, verify_magento_cart legitimately returns in_cart: false \
(there is no mage-cache-storage): report the platform and finish instead of inventing a Magento cart.

5. CHECKOUT. Open the cart, click "Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse" and go to the \
shipping address form (email, name, street, postcode, city, country, phone). Do NOT fill it in. Scroll it into \
view, leave the browser on that page and finish.

In your final answer include one line of the form:
{prefix} platform=<platform name or unknown>; cloudflare=<yes|no>; page=<page type>
"""


def build_task(url):
    return TASK_PROMPT.format(url=url, prefix=REPORT_PREFIX)


def parse_report(text):
    """Разбирает строку REPORT: из ответа агента в словарь; пустой словарь, если строки нет."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if not line.startswith(REPORT_PREFIX):
            continue
        report = {}
        for part in line[len(REPORT_PREFIX):].split(";"):
            key, _, value = part.partition("=")
            if key.strip():
                report[key.strip().lower()] = value.strip()
        return report
    return {}


def resolve_llm(args):
    """Строка модели для Agent(llm=...); ключ из --api-key кладётся в переменную окружения провайдера."""
    provider = args.llm
    if provider == "auto":
        if os.environ.get("DEEPSEEK_API_KEY") or args.api_key:
            provider = "deepseek"
        elif os.environ.get("OPENROUTER_API_KEY"):
            provider = "openrouter"
        else:
            sys.exit("DEEPSEEK_API_KEY is not set (environment or .env); or choose --llm and --api-key")
    if args.api_key:
        os.environ[PROVIDER_KEY_ENVS[provider]] = args.api_key
    if not os.environ.get(PROVIDER_KEY_ENVS[provider]):
        sys.exit(f"{PROVIDER_KEY_ENVS[provider]} is not set (environment, .env or --api-key)")

    model = args.model
    # Готовая строка вида provider:model; у OpenRouter в имени модели тоже бывает «:» (например, ...:free).
    if model and model.split(":", 1)[0] in PROVIDER_PREFIXES.values():
        return model
    if provider == "deepseek":
        return f"deepseek:{model or DEFAULT_MODEL.split(':', 1)[1]}"
    if not model:
        sys.exit(f"--model is required for --llm {provider}")
    return f"{PROVIDER_PREFIXES[provider]}:{model}"


# === Скриншот формы оформления заказа ===
# Признаки страницы оформления заказа в URL.
CHECKOUT_MARKERS = ("checkout", "onepage", "kasse", "cassa")


def screenshot_path(directory, index, url):
    """checkout_screenshots/<NN>_<domain>.png"""
    domain = (urlsplit(url).hostname or "site").lower()
    if domain.startswith("www."):
        domain = domain[4:]
    return os.path.join(directory, f"{index:02d}_{domain}.png")


async def take_checkout_screenshot(port, current_url, path):
    """Скриншот страницы оформления заказа через CDP (делает скрипт, а не агент); путь или None."""
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        browser = await playwright.chromium.connect_over_cdp(cdp_url(port))
        try:
            candidates = [
                page
                for context in browser.contexts
                for page in context.pages
                if any(marker in page.url.lower() for marker in CHECKOUT_MARKERS)
            ]
            if not candidates:
                log.warning("No checkout page found for %s", current_url)
                return None
            # Предпочитаем страницу текущего сайта; из нескольких берём самую свежую.
            preferred = [page for page in candidates if host_matches(page.url, current_url)]
            page = (preferred or candidates)[-1]
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            await page.screenshot(path=path)
            log.info("Checkout screenshot of %s saved to %s", page.url, path)
            return path
        finally:
            # connect_over_cdp().close() только отключается, общий браузер остаётся жить.
            await browser.close()


# === Цикл оркестрации ===
CLOUDFLARE_TITLES = ("just a moment", "attention required")
CLOUDFLARE_COOKIES = ("__cf_bm", "cf_clearance")

# Маркеры платформы и челленджа Cloudflare на странице.
DETECT_JS = r"""
(() => {
  const html = (document.documentElement ? document.documentElement.outerHTML : '').toLowerCase();
  let magento = false, shopifyKeys = false;
  try {
    magento = localStorage.getItem('mage-cache-storage') != null;
    shopifyKeys = Object.keys(localStorage).some(k => k.startsWith('shopify:'));
  } catch (e) {}
  let platform = 'unknown';
  if (magento || html.includes('data-mage-init')) platform = 'magento';
  else if (window.Shopify || shopifyKeys || html.includes('powered by shopify')) platform = 'shopify';
  else if (window.shopware || html.includes('shopware')) platform = 'shopware';
  else if (html.includes('jtl-')) platform = 'jtl';
  else if (html.includes('woocommerce') || html.includes('/wp-content/') || html.includes('/wp-json/')) platform = 'woocommerce';
  return {
    title: document.title || '',
    challenge: !!document.querySelector('#challenge-form, #challenge-running'),
    platform: platform,
  };
})()
"""


async def inspect_site(port, current_url):
    """Платформа и маркеры Cloudflare по страницам текущего хоста; blocked — виден челлендж."""
    from playwright.async_api import async_playwright

    info = {"platform": "unknown", "blocked": False, "markers": []}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.connect_over_cdp(cdp_url(port))
        try:
            for context in browser.contexts:
                for cookie in await context.cookies():
                    domain = cookie["domain"].lstrip(".")
                    if cookie["name"] in CLOUDFLARE_COOKIES and host_matches("https://" + domain, current_url):
                        info["markers"].append(f"cookie {cookie['name']}")
                for page in context.pages:
                    if not host_matches(page.url, current_url):
                        continue
                    try:
                        found = await page.evaluate(DETECT_JS)
                    except Exception as exc:
                        log.debug("site detection failed on %s: %s", page.url, exc)
                        continue
                    if any(title in found["title"].lower() for title in CLOUDFLARE_TITLES):
                        info["blocked"] = True
                        info["markers"].append(f"title {found['title']!r}")
                    if found["challenge"]:
                        info["blocked"] = True
                        info["markers"].append("#challenge-form")
                    if info["platform"] == "unknown":
                        info["platform"] = found["platform"]
            return info
        finally:
            # connect_over_cdp().close() только отключается, общий браузер остаётся жить.
            await browser.close()


async def process_url(index, url, args, llm, browser, tools):
    """Один прогон агента + независимая проверка корзины, платформы, Cloudflare и скриншот."""
    from browser_use import Agent

    global CURRENT_URL
    CURRENT_URL = url
    record = {
        "url": url,
        "platform": "unknown",
        "cloudflare": False,
        "status": "error",
        "agent_success": None,
        "error": None,
        "final_result": None,
        "cart": None,
        "screenshot": None,
    }
    try:
        agent = Agent(task=build_task(url), llm=llm, browser=browser, tools=tools)
        result = await agent.run(max_steps=args.max_steps, timeout=args.timeout)
        record["agent_success"] = result.success
        record["final_result"] = result.final_result()
        record["error"] = result.error
    except Exception as exc:
        log.exception("%s: agent failed", url)
        record["error"] = str(exc)

    # Вердикт агента — не ground truth: корзину и сайт перечитываем сами.
    report = parse_report(record["final_result"])
    try:
        record["cart"] = await read_cart(args.cdp_port)
        site = await inspect_site(args.cdp_port, url)
    except Exception as exc:
        log.warning("%s: verification failed: %s", url, exc)
        record["error"] = record["error"] or f"verification failed: {exc}"
        site = {"platform": "unknown", "blocked": False, "markers": []}

    in_cart = bool(record["cart"] and record["cart"]["in_cart"])
    platform = "magento" if in_cart else site["platform"]
    if platform == "unknown":
        platform = report.get("platform", "unknown") or "unknown"
    said_blocked = "blocked by cloudflare" in (record["final_result"] or "").lower()
    record["platform"] = platform
    record["cloudflare"] = bool(site["markers"]) or site["blocked"] or report.get("cloudflare") == "yes"

    if in_cart:
        record["status"] = "cart_ok"
        record["screenshot"] = await take_checkout_screenshot(
            args.cdp_port, url, screenshot_path(args.screenshot_dir, index, url)
        )
    elif site["blocked"] or said_blocked:
        record["status"] = "blocked_cloudflare"
        record["error"] = "blocked by Cloudflare: " + (", ".join(site["markers"]) or "reported by agent")
    elif platform not in ("magento", "unknown"):
        record["status"] = "platform_mismatch"
        record["error"] = f"not a Magento shop (platform: {platform}); mage-cache-storage is not applicable"
    else:
        record["status"] = "cart_not_confirmed"
    log.info("%s: %s (platform=%s, cloudflare=%s)", url, record["status"], platform, record["cloudflare"])
    return record


# === CLI ===
def env_flag(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def parse_args(argv=None):
    # .env читается до того, как argparse берёт значения по умолчанию из окружения.
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--env-file", default=os.environ.get("MAGENTO_ENV_FILE", ".env"), help="path to .env file")
    pre_args, _ = pre_parser.parse_known_args(argv)
    load_dotenv(pre_args.env_file)

    parser = argparse.ArgumentParser(
        parents=[pre_parser],
        description="Add a Magento product to the cart and screenshot the checkout form.",
    )
    parser.add_argument("--urls", default=os.environ.get("MAGENTO_URLS", "urls.txt"), help="file with one URL per line")
    parser.add_argument(
        "--llm",
        choices=("auto", "deepseek", "openrouter", "openai", "anthropic", "google"),
        default=os.environ.get("MAGENTO_LLM", "auto"),
        help="LLM provider (auto: DeepSeek when DEEPSEEK_API_KEY is set)",
    )
    parser.add_argument("--model", default=os.environ.get("MAGENTO_MODEL"), help="model name, e.g. deepseek-flash")
    parser.add_argument("--api-key", default=os.environ.get("MAGENTO_API_KEY"), help="API key (default: DEEPSEEK_API_KEY)")
    parser.add_argument(
        "--cdp-port", type=int, default=int(os.environ.get("MAGENTO_CDP_PORT", DEFAULT_CDP_PORT)), help="remote debugging port"
    )
    parser.add_argument("--profile-dir", default=os.environ.get("MAGENTO_PROFILE_DIR"), help="browser profile directory (default: temporary)")
    parser.add_argument("--channel", default=os.environ.get("MAGENTO_CHANNEL"), help="installed browser: chrome or msedge")
    parser.add_argument("--executable-path", default=os.environ.get("MAGENTO_EXECUTABLE_PATH"), help="path to a browser executable")
    parser.add_argument("--headless", action="store_true", default=env_flag("MAGENTO_HEADLESS"), help="run the browser headless")
    parser.add_argument("--proxy", default=os.environ.get("MAGENTO_PROXY"), help="scheme://[user:pass@]host[:port]")
    parser.add_argument("--user-agent", default=os.environ.get("MAGENTO_USER_AGENT"), help="user agent string")
    parser.add_argument("--cookies", default=os.environ.get("MAGENTO_COOKIES"), help="JSON file with cookies")
    parser.add_argument("--stealth-js", default=os.environ.get("MAGENTO_STEALTH_JS"), help="JS file injected into every page")
    parser.add_argument(
        "--max-steps", type=int, default=int(os.environ.get("MAGENTO_MAX_STEPS", DEFAULT_MAX_STEPS)), help="agent steps per URL"
    )
    parser.add_argument(
        "--timeout", type=float, default=float(os.environ.get("MAGENTO_TIMEOUT", DEFAULT_TIMEOUT_S)), help="agent timeout per URL, seconds"
    )
    parser.add_argument(
        "--stop-on-success", action="store_true", default=env_flag("MAGENTO_STOP_ON_SUCCESS"), help="stop after the first confirmed cart"
    )
    parser.add_argument(
        "--screenshot-dir", default=os.environ.get("MAGENTO_SCREENSHOT_DIR", DEFAULT_SCREENSHOT_DIR), help="checkout screenshots directory"
    )
    parser.add_argument("--output", default=os.environ.get("MAGENTO_OUTPUT", DEFAULT_OUTPUT), help="results JSON file")
    return parser.parse_args(argv)


async def run(args):
    from browser_use import Browser
    from playwright.async_api import async_playwright

    urls = read_urls(args.urls)
    log.info("Loaded %d URLs from %s", len(urls), args.urls)
    llm = resolve_llm(args)
    tools = build_tools(args.cdp_port)

    # launch_persistent_context требует user_data_dir: без --profile-dir берём временный каталог и удаляем его в конце.
    user_data_dir = args.profile_dir or tempfile.mkdtemp(prefix="magento_profile_")
    results = []
    playwright = await async_playwright().start()
    context = None
    browser = None
    try:
        context = await launch_browser(playwright, args, user_data_dir)
        browser = Browser(cdp_url=cdp_url(args.cdp_port), keep_alive=True)
        for index, url in enumerate(urls, start=1):
            log.info("[%d/%d] %s", index, len(urls), url)
            record = await process_url(index, url, args, llm, browser, tools)
            results.append(record)
            if args.stop_on_success and record["status"] == "cart_ok":
                log.info("Cart confirmed, stopping (--stop-on-success)")
                break
    finally:
        with open(args.output, "w", encoding="utf-8") as output_file:
            json.dump(results, output_file, ensure_ascii=False, indent=2)
        log.info("Results written to %s", args.output)
        if browser is not None:
            await browser.stop()
        if context is not None:
            await context.close()
        await playwright.stop()
        if not args.profile_dir:
            shutil.rmtree(user_data_dir, ignore_errors=True)
    return results


def main(argv=None):
    args = parse_args(argv)
    asyncio.run(run(args))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    main()
