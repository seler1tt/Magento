"""Детерминированный сценарий ввода адреса на форме оформления заказа Magento
с расширением QWFV

Сценарий: страна Deutschland, почтовый индекс,
проверка автозаполнения города, ввод города и улицы по буквам с выбором
подсказки мышью и добавление номера дома через пробел.

Модуль не содержит базы данных и сети: он работает только с переданной
страницей Playwright, поэтому его можно прогонять на локальном DOM в тестах.
"""
import logging
import random
import re
import time
from collections import Counter
from dataclasses import dataclass
from typing import Iterable, Optional

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page

log = logging.getLogger("address_entry")

# DOM списка подсказок QWFV (css/qAutocomplete.css в расширении):
#   .q-autocomplete-suggestions > .q-autocomplete-container
#       > .q-autocomplete-suggestion[val="<значение>"].
DEFAULT_SUGGESTION_SELECTORS = (
    ".q-autocomplete-suggestion",
    '[role="option"]',
    '[role="listbox"] li',
    ".q-autocomplete-suggestions li",
    "ul.autocomplete li",
    "ul.ui-autocomplete li",
)

# Селекторы полей формы адреса. Magento 2 (Luma/Hyva), плюс общие варианты.
COUNTRY_SELECTORS = (
    'select[name="country_id"]',
    'select[name="country"]',
    'select[autocomplete="country"]',
    'select[id*="country" i]',
    'select[name*="country" i]',
    'input[autocomplete="country-name"]',
    'input[name*="country" i]',
)
POSTCODE_SELECTORS = (
    'input[name="postcode"]',
    'input[name="zip"]',
    'input[name="shippingAddress.postcode"]',
    'input[autocomplete="postal-code"]',
    'input[id*="postcode" i]',
    'input[name*="postcode" i]',
    'input[name*="zip" i]',
)
CITY_SELECTORS = (
    'input[name="city"]',
    'input[name="shippingAddress.city"]',
    'input[autocomplete="address-level2"]',
    'input[id*="city" i]',
    'input[name*="city" i]',
)
STREET_SELECTORS = (
    'input[name="street[0]"]',
    'input[name="street[]"]',
    'input[name="street"]',
    'input[name="shippingAddress.street.0"]',
    'input[autocomplete="address-line1"]',
    'input[id*="street" i]',
    'input[name*="street" i]',
)
HOUSE_NO_SELECTORS = (
    'input[name="house_no"]',
    'input[name="houseNo"]',
    'input[name*="house" i]',
    'input[id*="house" i]',
    'input[name*="number" i]',
)

# Универсальное определение полей: сайты называют их по-разному
# (custom_attributes[tig_street], street_name, Adresse, ...), а email-поле
# часто стоит выше адреса. Поэтому ищем не по одному селектору, а по
# autocomplete/name/id/label/placeholder и явно исключаем email, телефон,
# логин, имя, регион и служебные поля.
FIELD_SELECTORS = {
    "country": COUNTRY_SELECTORS,
    "postcode": POSTCODE_SELECTORS,
    "city": CITY_SELECTORS,
    "street": STREET_SELECTORS,
    "house_no": HOUSE_NO_SELECTORS,
}
FIELD_PATTERNS = {
    "country": ("country", "land", "country_id", "country-name"),
    "postcode": ("postcode", "postal", "zip", "plz", "postleitzahl", "postal-code"),
    "city": ("city", "stadt", "town", "ort", "address-level2", "wohnort"),
    "street": ("street", "straße", "strasse", "str.", "address-line1", "adresse", "address"),
    "house_no": ("house", "hausnummer", "hausnr", "housenumber", "house_no", "address-line2", "nummer"),
}
AUTOCOMPLETE_VALUES = {
    "country": ("country-name", "country", "country-code"),
    "postcode": ("postal-code",),
    "city": ("address-level2",),
    "street": ("address-line1",),
    "house_no": ("address-line2",),
}
FORBIDDEN_TYPES = (
    "email", "password", "search", "hidden", "checkbox", "radio",
    "submit", "button", "reset", "file", "image", "range", "color",
)
NEGATIVE_HINTS = (
    "email", "e-mail", "mail", "username", "login", "password", "passwort",
    "phone", "telefon", "telephone", "firstname", "lastname", "vorname", "nachname",
    "fullname", "company", "firma", "vat", "coupon", "gutschein", "newsletter",
    "order", "reference", "notes", "hinweise", "addition", "zusatz",
    "region", "bundesland", "state", "province", "search", "suche",
)

COLLECT_FIELDS_JS = r"""
() => {
  const text = (el) => (el.innerText || el.textContent || '').trim().replace(/\s+/g, ' ');
  const quote = (value) => String(value).replace(/["\\]/g, '\\$&');
  const esc = (value) => (window.CSS && CSS.escape)
    ? CSS.escape(String(value))
    : quote(value);
  if (!window.__qwfvFieldSeq) window.__qwfvFieldSeq = 0;
  return Array.from(document.querySelectorAll('input, select')).map((el, order) => {
    const rect = el.getBoundingClientRect();
    const style = getComputedStyle(el);
    const visible = !!(rect.width && rect.height) &&
      style.visibility !== 'hidden' && style.display !== 'none' && style.opacity !== '0';
    let label = '';
    try {
      if (el.labels && el.labels.length) {
        label = text(el.labels[0]);
      } else if (el.getAttribute('aria-label')) {
        label = el.getAttribute('aria-label');
      } else {
        const closest = el.closest('label');
        if (closest) label = text(closest);
        else if (el.id) {
          const lab = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
          if (lab) label = text(lab);
        }
      }
    } catch (error) {}
    if (!el.dataset.qwfvField) {
      el.dataset.qwfvField = 'qwfv-' + (++window.__qwfvFieldSeq);
    }
    const form = el.closest('form, fieldset, [data-role="shipping-address"], ' +
      '.form-shipping-address, #shipping, #checkout-step-shipping');
    if (form && !form.dataset.qwfvForm) {
      form.dataset.qwfvForm = 'qwfv-form-' + (++window.__qwfvFieldSeq);
    }
    // Стабильный селектор: Magento перерисовывает форму при смене страны,
    // поэтому временный data-атрибут может исчезнуть. Ищем по name/id
    // внутри той же формы — такой селектор переживает перерисовку.
    const count = (selector, root) => {
      try { return (root || document).querySelectorAll(selector).length; } catch (e) { return 0; }
    };
    let formSelector = '';
    if (form) {
      if (form.id) {
        formSelector = '#' + esc(form.id);
      } else if (form.classList) {
        for (const cls of Array.from(form.classList)) {
          const candidate = form.tagName.toLowerCase() + '.' + esc(cls);
          if (count(candidate) === 1) { formSelector = candidate; break; }
        }
      }
    }
    const root = form || document;
    let selector = '';
    if (el.id) {
      const candidate = '#' + esc(el.id);
      if (count(candidate, root) === 1) selector = candidate;
    }
    if (!selector && el.name) {
      const candidate = '[name="' + quote(el.name) + '"]';
      if (count(candidate, root) === 1) selector = candidate;
    }
    if (!selector) {
      selector = '[data-qwfv-field="' + el.dataset.qwfvField + '"]';
    } else if (formSelector) {
      selector = formSelector + ' ' + selector;
    }
    return {
      id: el.dataset.qwfvField,
      tag: el.tagName.toLowerCase(),
      type: (el.type || '').toLowerCase(),
      name: el.name || '',
      elId: el.id || '',
      placeholder: el.placeholder || '',
      autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase(),
      label: label,
      visible: visible,
      disabled: !!el.disabled,
      form: form ? form.dataset.qwfvForm : '',
      selector: selector,
      order: order,
    };
  });
}
"""

# Значения страны, которыми QWFV обозначает Германию (см. content.bundle.js).
COUNTRY_VALUES = ("DE", "DEU", "Deutschland", "Germany")

LETTER_PAUSE_MIN_MS = 500
LETTER_PAUSE_MAX_MS = 700
AUTOFILL_TIMEOUT_MS = 3000
AUTOFILL_POLL_MS = 100

# Сколько ждать каждое поле формы при поиске.
FIELD_TIMEOUT_MS = 30000
FORM_POLL_MS = 200


class AddressScenarioError(RuntimeError):
    """Форма адреса или нужная подсказка не появились — сценарий не выполнен."""


@dataclass
class AddressResult:
    country: str
    city_autofilled: bool
    street_suggested: bool


# --- Чистые функции ---------------------------------------------------------

def normalize_text(value) -> str:
    """Сравнение подсказок: без лишних пробелов, без учёта регистра."""
    return " ".join(str(value or "").split()).casefold()


# QWFV отдаёт улицы в сокращённом виде («Erica-Sinauer-Str.»), а в БД они
# записаны полностью («Erica-Sinauer-Straße»). Для сравнения приводим оба
# варианта к одной форме.
STREET_ABBREVIATIONS = (
    (re.compile(r"str\.?(?=\s|$|[,;])"), "strasse"),
    (re.compile(r"pl\.?(?=\s|$|[,;])"), "platz"),
)


def street_key(value) -> str:
    """Ключ сравнения улиц: ß→ss, «Str.»→«Strasse», без города после запятой."""
    text = normalize_text(value).replace("ß", "ss")
    text = text.split(",", 1)[0]
    for pattern, replacement in STREET_ABBREVIATIONS:
        text = pattern.sub(replacement, text)
    text = re.sub(r"[.,;]", " ", text)
    return " ".join(text.split())


def parse_selectors(value) -> tuple:
    """QWFV_SUGGESTION_SELECTORS: список через запятую; пусто — значения по умолчанию."""
    if not value:
        return DEFAULT_SUGGESTION_SELECTORS
    parsed = tuple(part.strip() for part in str(value).split(",") if part.strip())
    return parsed or DEFAULT_SUGGESTION_SELECTORS


def is_deutschland(value) -> bool:
    normalized = normalize_text(value)
    return bool(normalized) and (
        normalized in {normalize_text(item) for item in COUNTRY_VALUES}
        or "deutschland" in normalized
    )


def letter_pause_ms(rng=None) -> int:
    """Пауза после очередной буквы: 500–700 мс"""
    rng = rng or random
    return rng.randint(LETTER_PAUSE_MIN_MS, LETTER_PAUSE_MAX_MS)


def is_autofilled(before, current) -> bool:
    """Город автозаполнен, если поле было пустым (или другим) и получило значение."""
    current_text = normalize_text(current)
    return bool(current_text) and current_text != normalize_text(before)


# --- Поиск элементов --------------------------------------------------------

def find_visible(page: Page, selectors: Iterable[str], timeout_ms: int = 0, poll_ms: int = 100) -> Optional[Locator]:
    """Первый видимый элемент по любому из селекторов; опционально ждёт появления."""
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        for selector in selectors:
            try:
                candidates = page.locator(selector)
                count = candidates.count()
            except PlaywrightError:
                continue
            for index in range(min(count, 100)):
                candidate = candidates.nth(index)
                try:
                    if candidate.is_visible():
                        return candidate
                except PlaywrightError:
                    break
        if timeout_ms <= 0 or time.monotonic() >= deadline:
            return None
        page.wait_for_timeout(poll_ms)


def _score_candidate(field: str, candidate: dict) -> int:
    """Насколько элемент похож на поле field; <= 0 — не подходит."""
    if not candidate.get("visible") or candidate.get("disabled"):
        return -1000
    if candidate.get("type") in FORBIDDEN_TYPES:
        return -1000

    name = str(candidate.get("name") or "").casefold()
    el_id = str(candidate.get("elId") or "").casefold()
    placeholder = str(candidate.get("placeholder") or "").casefold()
    autocomplete = str(candidate.get("autocomplete") or "").casefold()
    label = str(candidate.get("label") or "").casefold()
    text = " ".join((name, el_id, placeholder, autocomplete, label))

    if any(negative in text for negative in NEGATIVE_HINTS):
        return -500

    score = 0
    if autocomplete in AUTOCOMPLETE_VALUES.get(field, ()):
        score += 100
    for token in FIELD_PATTERNS.get(field, ()):
        if token in name or token in el_id:
            score += 50
        if token in label or token in placeholder:
            score += 30
    if field == "country":
        score += 30 if candidate.get("tag") == "select" else -10
    return score


def _is_forbidden_control(locator: Locator) -> bool:
    """Email/телефон/логин и т.п. нельзя использовать как поле адреса."""
    try:
        info = locator.evaluate(
            """el => ({
                type: (el.type || '').toLowerCase(),
                name: (el.name || '').toLowerCase(),
                id: (el.id || '').toLowerCase(),
                autocomplete: (el.getAttribute('autocomplete') || '').toLowerCase(),
                label: el.labels && el.labels.length
                    ? (el.labels[0].innerText || '').toLowerCase()
                    : ''
            })"""
        )
    except PlaywrightError:
        return False
    text = " ".join(str(value or "") for value in info.values())
    return info.get("type") in FORBIDDEN_TYPES or any(
        negative in text for negative in NEGATIVE_HINTS
    )


def _fallback_control(page: Page, field: str) -> Optional[Locator]:
    locator = find_visible(page, FIELD_SELECTORS.get(field, ()))
    if locator is None or _is_forbidden_control(locator):
        return None
    return locator


def resolve_address_controls(page: Page) -> dict:
    """Надёжно находит поля адреса; email и служебные поля исключаются.

    Сначала оценивает все видимые input/select по autocomplete/name/id/
    label/placeholder, затем предпочитает поля из той же формы, что и
    индекс/город/улица. Если ничего не найдено — старые селекторы.
    """
    try:
        candidates = page.evaluate(COLLECT_FIELDS_JS) or []
    except PlaywrightError:
        return {}
    if not candidates:
        return {}

    fields = ("country", "postcode", "city", "street", "house_no")

    preliminary = {}
    for field in fields:
        best = None
        best_score = 0
        for candidate in candidates:
            score = _score_candidate(field, candidate)
            if score > best_score:
                best, best_score = candidate, score
        preliminary[field] = best

    forms = [
        preliminary[field]["form"]
        for field in ("postcode", "city", "street")
        if preliminary[field] and preliminary[field].get("form")
    ]
    dominant_form = Counter(forms).most_common(1)[0][0] if forms else None

    controls = {}
    for field in fields:
        best = None
        best_score = 0
        for candidate in candidates:
            score = _score_candidate(field, candidate)
            if score <= 0:
                continue
            if dominant_form and candidate.get("form") == dominant_form:
                score += 20
            if score > best_score:
                best, best_score = candidate, score
        controls[field] = (
            page.locator(best.get("selector") or '[data-qwfv-field="%s"]' % best["id"])
            if best is not None
            else _fallback_control(page, field)
        )
    return controls


def wait_for_address_form(page: Page, timeout_ms: int = FIELD_TIMEOUT_MS) -> dict:
    """Ждёт форму адреса; возвращает локаторы её полей (включая house_no)."""
    deadline = time.monotonic() + timeout_ms / 1000
    controls = {}
    while True:
        controls = resolve_address_controls(page)
        if all(controls.get(name) for name in ("country", "postcode", "city", "street")):
            return controls
        if time.monotonic() >= deadline:
            missing = [
                name
                for name in ("country", "postcode", "city", "street")
                if not controls.get(name)
            ]
            raise AddressScenarioError(
                "checkout address form did not become visible (missing: %s)" % ", ".join(missing)
            )
        page.wait_for_timeout(FORM_POLL_MS)


def read_value(locator: Locator) -> str:
    try:
        return (locator.input_value() or "").strip()
    except PlaywrightError:
        return ""


def read_country(locator: Locator) -> str:
    """Текст выбранного пункта у <select> или значение поля ввода."""
    try:
        value = locator.evaluate(
            "el => el.tagName === 'SELECT'"
            " ? (el.selectedIndex >= 0 && el.options[el.selectedIndex]"
            "     ? el.options[el.selectedIndex].text"
            "     : '')"
            " : el.value"
        )
        return str(value or "").strip()
    except PlaywrightError:
        return read_value(locator)


def set_country_deutschland(page: Page, country: Locator) -> None:
    """Устанавливает страну Deutschland в <select> или в поле расширения."""
    try:
        tag = str(country.evaluate("el => el.tagName") or "").upper()
    except PlaywrightError:
        tag = ""

    if tag == "SELECT":
        for label in ("Deutschland", "Germany"):
            try:
                country.select_option(label=label, timeout=3000)
                return
            except PlaywrightError:
                pass
        for value in ("DE", "DEU", "de", "deu"):
            try:
                country.select_option(value=value, timeout=3000)
                return
            except PlaywrightError:
                pass
        # Последний шанс: выбрать пункт по точному тексту/значению через DOM.
        try:
            country.evaluate(
                """el => {
                    const targets = ['deutschland', 'germany', 'de', 'deu'];
                    for (let i = 0; i < el.options.length; i++) {
                        const option = el.options[i];
                        const text = (option.textContent || '').trim().toLowerCase();
                        const value = (option.value || '').trim().toLowerCase();
                        if (targets.includes(text) || targets.includes(value)) {
                            el.selectedIndex = i;
                            el.dispatchEvent(new Event('focus'));
                            el.dispatchEvent(new Event('input'));
                            el.dispatchEvent(new Event('change'));
                            return;
                        }
                    }
                }"""
            )
        except PlaywrightError:
            pass
        return

    # Поле расширения вместо <select>: набрать страну и выбрать подсказку.
    country.click()
    ensure_focused(country)
    try:
        page.keyboard.press("Control+A")
        page.keyboard.press("Delete")
    except PlaywrightError:
        pass
    page.keyboard.type("Deutschland")
    page.wait_for_timeout(600)
    option = find_suggestion(page, "Deutschland", DEFAULT_SUGGESTION_SELECTORS)
    if option is None:
        option = find_suggestion(page, "Germany", DEFAULT_SUGGESTION_SELECTORS)
    if option is not None:
        option.click()


# --- Подсказки --------------------------------------------------------------

def find_suggestion(
    page: Page,
    target: str,
    selectors: Iterable[str],
    key=normalize_text,
) -> Optional[Locator]:
    """Видимая подсказка, текст/значение которой совпадает с target.

    key задаёт сравнение: точное (normalize_text) или с учётом сокращений улиц.
    """
    wanted = key(target)
    if not wanted:
        return None
    for selector in selectors:
        try:
            options = page.locator(selector)
            count = options.count()
        except PlaywrightError:
            continue
        for index in range(min(count, 100)):
            option = options.nth(index)
            try:
                if not option.is_visible():
                    continue
                candidates = [option.inner_text(timeout=1000)]
                for attribute in ("val", "data-value", "value"):
                    attribute_value = option.get_attribute(attribute)
                    if attribute_value:
                        candidates.append(attribute_value)
                if any(key(text) == wanted for text in candidates):
                    return option
            except PlaywrightError:
                continue
    return None


def wait_for_city_autofill(
    page: Page,
    city: Locator,
    before: str,
    timeout_ms: int = AUTOFILL_TIMEOUT_MS,
    poll_ms: int = AUTOFILL_POLL_MS,
) -> bool:
    """Опрашивает поле города: расширение заполняет его асинхронно."""
    ticks = max(1, timeout_ms // poll_ms)
    for index in range(ticks + 1):
        if is_autofilled(before, read_value(city)):
            return True
        if index < ticks:
            page.wait_for_timeout(poll_ms)
    return False


def ensure_focused(locator: Locator) -> None:
    """Гарантирует фокус в нужном поле: клавиатурный ввод не должен уйти в e-mail."""
    try:
        if locator.evaluate("el => el === document.activeElement"):
            return
    except PlaywrightError:
        pass
    try:
        locator.focus()
    except PlaywrightError:
        pass


def click_and_clear(page: Page, locator: Locator) -> None:
    """Клик мышью по полю (нужен в записи) и очистка старого значения."""
    locator.click()
    ensure_focused(locator)
    page.keyboard.press("Control+A")
    page.keyboard.press("Delete")


def type_until_suggestion(
    page: Page,
    target: str,
    selectors: Iterable[str],
    rng=None,
    field: Optional[Locator] = None,
    key=normalize_text,
) -> str:
    """Печатает target по буквам, после каждой ждёт 500–700 мс и ищет подсказку.

    Возвращает "clicked" (нажали мышью), "autofilled" (расширение само
    дописало значение) или "" (подсказка так и не появилась).
    """
    wanted = key(target)
    typed = ""
    if field is not None:
        ensure_focused(field)
    for char in str(target):
        page.keyboard.type(char)
        typed += char
        # Значение сразу после нажатия и после паузы: расширение дописывает
        # остаток города/улицы асинхронно (QWFV — через delayAutoFill).
        after_type = key(read_value(field)) if field is not None else ""
        page.wait_for_timeout(letter_pause_ms(rng))
        option = find_suggestion(page, target, selectors, key=key)
        if option is not None:
            option.click()
            page.wait_for_timeout(200)
            return "clicked"
        if field is not None:
            after_wait = key(read_value(field))
            if after_wait == wanted and after_wait != after_type:
                return "autofilled"
            # Расширение дописало значение ещё в обработчике нажатия.
            if after_type == wanted and key(typed) != wanted:
                return "autofilled"
    return ""


def same_element(first: Locator, second: Locator) -> bool:
    """Совпадают ли локаторы (улица и отдельное поле номера дома)."""
    try:
        handle = second.element_handle()
        if handle is None:
            return False
        return bool(first.evaluate("(el, other) => el === other", handle))
    except PlaywrightError:
        return False


# --- Сценарий ---------------------------------------------------------------

def run_address_scenario(
    page: Page,
    address: dict,
    suggestion_selectors: Optional[Iterable[str]] = None,
    timeout_ms: int = FIELD_TIMEOUT_MS,
    autofill_timeout_ms: int = AUTOFILL_TIMEOUT_MS,
    rng=None,
) -> AddressResult:
    """страна → индекс → город → улица → номер дома.

    Заказ не отправляется, посторонние поля (e-mail, имя, телефон) не трогаются.
    """
    selectors = tuple(suggestion_selectors or DEFAULT_SUGGESTION_SELECTORS)
    controls = wait_for_address_form(page, timeout_ms=timeout_ms)
    country, postcode, city, street = (
        controls["country"],
        controls["postcode"],
        controls["city"],
        controls["street"],
    )

    # Страна = Deutschland; значение проверяется до ввода адреса.
    set_country_deutschland(page, country)
    country_name = read_country(country)
    if not is_deutschland(country_name):
        raise AddressScenarioError("country was not set to Deutschland (got %r)" % country_name)

    # Magento сохраняет введённый адрес в localStorage (checkout-data) и
    # восстанавливает его при следующем заходе. Из-за этого город уже
    # заполнен, автозаполнение после индекса не детектируется, а QWFV
    # не предлагает подсказки. Начинаем с пустых полей адреса.
    for name in ("house_no", "street", "city", "postcode"):
        control = controls.get(name)
        if control is None:
            continue
        try:
            if read_value(control):
                click_and_clear(page, control)
        except PlaywrightError:
            continue

    # Индекс: клик мышью и ввод.
    click_and_clear(page, postcode)
    page.keyboard.type(str(address.get("postcode") or "").strip())

    # Проверка автозаполнения города.
    before_city = read_value(city)
    city_autofilled = wait_for_city_autofill(
        page, city, before_city, timeout_ms=autofill_timeout_ms
    )

    # Город по буквам, если автозаполнения не было.
    if not city_autofilled:
        click_and_clear(page, city)
        outcome = type_until_suggestion(
            page, str(address.get("city") or ""), selectors, rng=rng, field=city
        )
        if not outcome:
            raise AddressScenarioError(
                "city %r was not offered in the suggestion list" % address.get("city")
            )
        city_value = normalize_text(read_value(city))
        if not city_value.startswith(normalize_text(address.get("city"))):
            raise AddressScenarioError(
                "city suggestion was not applied (field is %r)" % read_value(city)
            )

    # Улица по буквам и выбор подсказки мышью.
    click_and_clear(page, street)
    outcome = type_until_suggestion(
        page,
        str(address.get("street") or ""),
        selectors,
        rng=rng,
        field=street,
        key=street_key,
    )
    if not outcome:
        raise AddressScenarioError(
            "street %r was not offered in the suggestion list" % address.get("street")
        )
    street_suggested = True
    if not street_key(read_value(street)).startswith(street_key(address.get("street"))):
        raise AddressScenarioError(
            "street suggestion was not applied (field is %r)" % read_value(street)
        )

    # Номер дома: через пробел после улицы или в отдельное поле.
    house_no = str(address.get("house_no") or "").strip()
    if house_no:
        house_field = controls.get("house_no")
        if house_field is None:
            house_field = find_visible(page, HOUSE_NO_SELECTORS)
        if house_field is not None and not same_element(house_field, street):
            click_and_clear(page, house_field)
            page.keyboard.type(house_no)
        else:
            street.click()
            ensure_focused(street)
            page.keyboard.press("End")
            current = street.input_value() or ""
            # Расширение может оставить пробел после выбранной улицы:
            # второй пробел не добавляем, номер дома отделён ровно одним.
            separator = "" if current.endswith((" ", "\t")) else " "
            page.keyboard.type(separator + house_no)
            page.wait_for_timeout(200)

    # Кнопку оформления заказа не нажимаем.
    return AddressResult(
        country=read_country(country),
        city_autofilled=city_autofilled,
        street_suggested=street_suggested,
    )
