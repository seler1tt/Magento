"""Сценарий ввода адреса: чистые функции и прогон на настоящем DOM в Chromium."""
import random

import pytest

import address_entry


# --- Чистые функции ---------------------------------------------------------

def test_normalize_text_trims_and_casefolds():
    assert address_entry.normalize_text("  Main   Street\n") == "main street"
    assert address_entry.normalize_text(None) == ""


def test_parse_selectors_splits_and_trims():
    assert address_entry.parse_selectors(' [role="option"] , .q-autocomplete-suggestion ') == (
        '[role="option"]',
        ".q-autocomplete-suggestion",
    )
    assert address_entry.parse_selectors("") == address_entry.DEFAULT_SUGGESTION_SELECTORS
    assert address_entry.parse_selectors(None) == address_entry.DEFAULT_SUGGESTION_SELECTORS


@pytest.mark.parametrize("value", ["DE", "DEU", "de", "Deutschland", "Germany", " Deutschland "])
def test_is_deutschland_accepts_known_values(value):
    assert address_entry.is_deutschland(value)


@pytest.mark.parametrize("value", ["", None, "AT", "Österreich", "France"])
def test_is_deutschland_rejects_other_countries(value):
    assert not address_entry.is_deutschland(value)


def test_letter_pause_is_within_500_700_ms():
    rng = random.Random(42)
    pauses = [address_entry.letter_pause_ms(rng) for _ in range(200)]
    assert min(pauses) >= 500
    assert max(pauses) <= 700
    assert len(set(pauses)) > 1


def test_is_autofilled_detects_new_value():
    assert address_entry.is_autofilled("", "Berlin")
    assert address_entry.is_autofilled("Berlin", "Berlin Mitte")
    assert not address_entry.is_autofilled("", "  ")
    assert not address_entry.is_autofilled("Berlin", "Berlin")


def test_street_key_equates_german_abbreviations():
    assert address_entry.street_key("Erica-Sinauer-Straße") == address_entry.street_key(
        "Erica-Sinauer-Str."
    )
    assert address_entry.street_key("Hauptstr.") == address_entry.street_key("Hauptstraße")
    assert address_entry.street_key("Hauptstr. 5").startswith(
        address_entry.street_key("Hauptstraße")
    )
    assert address_entry.street_key("Bahnhofstraße") == "bahnhofstrasse"


# --- Прогон на настоящем DOM ------------------------------------------------

HTML = """<!doctype html>
<html lang="de">
<head><meta charset="utf-8"></head>
<body>
<form id="shipping" onsubmit="window.__submitted = true; return false;">
  <select name="country_id">
    <option value="">Bitte wählen</option>
    <option value="AT">Österreich</option>
    <option value="DE">Deutschland</option>
  </select>
  <input name="postcode" autocomplete="postal-code">
  <input name="city" autocomplete="address-level2">
  <input name="street[0]" autocomplete="address-line1">
</form>
<script>
window.__submitted = false;
window.__streetKeyTimes = [];
window.__cityKeyTimes = [];
const autofill = __AUTOFILL__;
const cityOptions = __CITY_OPTIONS__;
const streetOptions = __STREET_OPTIONS__;
const postcode = document.querySelector('input[name="postcode"]');
const city = document.querySelector('input[name="city"]');
const street = document.querySelector('input[name="street[0]"]');
let list = null;
function hideList() {
  if (list) { list.remove(); list = null; }
}
function showList(input, values) {
  hideList();
  if (!values.length) return;
  list = document.createElement('div');
  list.className = 'q-autocomplete-suggestions';
  for (const value of values) {
    const option = document.createElement('div');
    option.className = 'q-autocomplete-suggestion';
    option.setAttribute('val', value);
    option.textContent = value;
    option.addEventListener('mousedown', (event) => {
      event.preventDefault();
      input.dataset.picked = '1';
      input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      hideList();
    });
    list.appendChild(option);
  }
  document.body.appendChild(list);
}
function matchingOptions(input, values) {
  const prefix = input.value.trim().toLowerCase();
  return values.filter((value) => value.toLowerCase().startsWith(prefix));
}
postcode.addEventListener('input', () => {
  if (autofill && postcode.value === '10115') {
    setTimeout(() => {
      city.value = 'Berlin';
      city.dispatchEvent(new Event('input', { bubbles: true }));
    }, 100);
  }
});
city.addEventListener('keyup', (event) => {
  if (!event.ctrlKey && !event.metaKey && !event.altKey && event.key.length === 1
      && city.dataset.picked !== '1') {
    window.__cityKeyTimes.push(performance.now());
  }
  if (city.value.length >= 2) showList(city, matchingOptions(city, cityOptions));
});
street.addEventListener('keyup', (event) => {
  if (!event.ctrlKey && !event.metaKey && !event.altKey && event.key.length === 1
      && street.dataset.picked !== '1') {
    window.__streetKeyTimes.push(performance.now());
  }
  if (street.value.length >= 2) showList(street, matchingOptions(street, streetOptions));
});
</script>
</body>
</html>"""


def make_html(autofill=True, city_options=("Berlin",), street_options=("Ring",)):
    return (
        HTML.replace("__AUTOFILL__", "true" if autofill else "false")
        .replace("__CITY_OPTIONS__", repr(list(city_options)))
        .replace("__STREET_OPTIONS__", repr(list(street_options)))
    )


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


def open_page(browser, html):
    page = browser.new_page()
    page.set_content(html)
    return page


def test_address_scenario_uses_autofilled_city(browser):
    page = open_page(browser, make_html(autofill=True, street_options=("Ring", "Ringer")))
    try:
        result = address_entry.run_address_scenario(
            page,
            {"postcode": "10115", "city": "Berlin", "street": "Ring", "house_no": "12"},
            autofill_timeout_ms=1500,
        )
        assert result.country == "Deutschland"
        assert result.city_autofilled is True
        assert result.street_suggested is True

        assert page.input_value('input[name="postcode"]') == "10115"
        assert page.input_value('input[name="city"]') == "Berlin"
        assert page.input_value('input[name="street[0]"]') == "Ring 12"
        assert page.input_value('select[name="country_id"]') == "DE"
        assert page.evaluate("window.__submitted") is False
    finally:
        page.close()


def test_address_scenario_matches_abbreviated_street_suggestion(browser):
    page = open_page(
        browser,
        make_html(autofill=True, street_options=("Erica-Sinauer-Str.",)),
    )
    try:
        result = address_entry.run_address_scenario(
            page,
            {
                "postcode": "10115",
                "city": "Berlin",
                "street": "Erica-Sinauer-Straße",
                "house_no": "10",
            },
            autofill_timeout_ms=1500,
        )
        assert result.street_suggested is True
        assert page.input_value('input[name="street[0]"]') == "Erica-Sinauer-Str. 10"
        assert page.evaluate("window.__submitted") is False
    finally:
        page.close()


def test_address_scenario_types_city_and_street_by_letters(browser):
    page = open_page(
        browser,
        make_html(
            autofill=False,
            city_options=("Berlin", "Bernau", "Bonn"),
            street_options=("Ring", "Ringer"),
        ),
    )
    try:
        result = address_entry.run_address_scenario(
            page,
            {"postcode": "99999", "city": "Bonn", "street": "Ring", "house_no": "7"},
            autofill_timeout_ms=400,
        )
        assert result.city_autofilled is False
        assert result.street_suggested is True

        assert page.input_value('input[name="city"]') == "Bonn"
        assert page.input_value('input[name="street[0]"]') == "Ring 7"
        assert page.evaluate("window.__submitted") is False

        # Между буквами выдержана пауза 500–700 мс (плюс накладные расходы вызовов).
        for key_times in ("window.__cityKeyTimes", "window.__streetKeyTimes"):
            times = page.evaluate(key_times)
            assert len(times) >= 2
            gaps = [later - earlier for earlier, later in zip(times, times[1:])]
            assert min(gaps) >= 500
            assert max(gaps) <= 900
    finally:
        page.close()


def test_address_scenario_fails_when_city_is_not_suggested(browser):
    page = open_page(browser, make_html(autofill=False, city_options=("Berlin", "Bernau")))
    try:
        with pytest.raises(address_entry.AddressScenarioError):
            address_entry.run_address_scenario(
                page,
                {"postcode": "99999", "city": "Zzz", "street": "Ring", "house_no": "1"},
                autofill_timeout_ms=400,
            )
    finally:
        page.close()


def test_address_scenario_sets_country_before_address(browser):
    page = open_page(browser, make_html(autofill=True))
    page.on(
        "console",
        lambda message: None,
    )
    try:
        # После сценария страна уже выбрана; до его запуска — пустая.
        assert page.input_value('select[name="country_id"]') == ""
        address_entry.run_address_scenario(
            page,
            {"postcode": "10115", "city": "Berlin", "street": "Ring", "house_no": "3"},
            autofill_timeout_ms=1500,
        )
        assert page.input_value('select[name="country_id"]') == "DE"
    finally:
        page.close()


# --- Универсальный поиск полей ---------------------------------------------

SENSO_HTML = """<!doctype html>
<html lang="de">
<head><meta charset="utf-8"></head>
<body>
<form id="login" class="form-login">
  <label for="customer-email">E-Mailadresse</label>
  <input id="customer-email" name="username" type="email" autocomplete="email">
</form>
<form id="shipping" class="form-shipping-address">
  <label for="country">Land</label>
  <select id="country" name="country_id">
    <option value="">Bitte wählen</option>
    <option value="DE">Deutschland</option>
  </select>
  <label for="postcode">PLZ</label>
  <input id="postcode" name="postcode" placeholder="Postleitzahl">
  <label for="city">Stadt</label>
  <input id="city" name="city">
  <label for="street">Straße</label>
  <input id="street" name="custom_attributes[tig_street]" placeholder="Straße">
  <input id="street0" name="street[0]" style="display:none">
  <label for="house">Hausnummer</label>
  <input id="house" name="custom_attributes[tig_housenumber]">
  <input id="addition" name="custom_attributes[tig_housenumber_addition]" placeholder="Zusatz">
  <input id="phone" name="telephone" placeholder="Telefon">
  <input id="region" name="region" placeholder="Region">
</form>
</body>
</html>"""


def test_resolver_ignores_email_and_picks_visible_address_fields(browser):
    page = open_page(browser, SENSO_HTML)
    try:
        controls = address_entry.wait_for_address_form(page, timeout_ms=1000)
        assert controls["country"].evaluate("el => el.name") == "country_id"
        assert controls["postcode"].evaluate("el => el.name") == "postcode"
        assert controls["city"].evaluate("el => el.name") == "city"
        assert controls["street"].evaluate("el => el.name") == "custom_attributes[tig_street]"
        assert controls["house_no"].evaluate("el => el.name") == (
            "custom_attributes[tig_housenumber]"
        )
    finally:
        page.close()


LABEL_ONLY_HTML = """<!doctype html>
<html lang="de">
<head><meta charset="utf-8"></head>
<body>
<form>
  <label for="f1">Land</label>
  <select id="f1"><option value="">Bitte wählen</option><option value="DE">Deutschland</option></select>
  <label for="f2">Postleitzahl</label>
  <input id="f2">
  <label for="f3">Stadt</label>
  <input id="f3">
  <label for="f4">Straße</label>
  <input id="f4">
  <label for="f5">Hausnummer</label>
  <input id="f5">
</form>
</body>
</html>"""


def test_resolver_uses_labels_when_names_are_missing(browser):
    page = open_page(browser, LABEL_ONLY_HTML)
    try:
        controls = address_entry.wait_for_address_form(page, timeout_ms=1000)
        assert controls["country"].evaluate("el => el.id") == "f1"
        assert controls["postcode"].evaluate("el => el.id") == "f2"
        assert controls["city"].evaluate("el => el.id") == "f3"
        assert controls["street"].evaluate("el => el.id") == "f4"
        assert controls["house_no"].evaluate("el => el.id") == "f5"
    finally:
        page.close()


def test_focus_guard_keeps_typing_out_of_email(browser):
    page = open_page(browser, SENSO_HTML)
    try:
        controls = address_entry.wait_for_address_form(page, timeout_ms=1000)
        email = page.locator("#customer-email")
        email.focus()
        street = controls["street"]
        address_entry.click_and_clear(page, street)
        page.keyboard.type("Ring")
        assert street.input_value() == "Ring"
        assert email.input_value() == ""
    finally:
        page.close()


def test_type_until_suggestion_focuses_target_field(browser):
    page = open_page(browser, SENSO_HTML)
    try:
        controls = address_entry.wait_for_address_form(page, timeout_ms=1000)
        email = page.locator("#customer-email")
        email.focus()
        street = controls["street"]
        # Подсказок нет: важно лишь, что ввод ушёл в улицу, а не в e-mail.
        outcome = address_entry.type_until_suggestion(
            page, "Ring", [], field=street
        )
        assert outcome == ""
        assert street.input_value() == "Ring"
        assert email.input_value() == ""
    finally:
        page.close()


def test_resolved_locators_survive_form_rerender(browser):
    page = open_page(browser, make_html(autofill=True))
    try:
        controls = address_entry.wait_for_address_form(page, timeout_ms=1000)
        # Magento пересоздаёт форму при смене страны: старые элементы
        # заменяются новыми, временные data-атрибуты исчезают.
        page.evaluate(
            """() => {
                const form = document.querySelector('#shipping');
                const clone = form.cloneNode(false);
                clone.innerHTML = form.innerHTML;
                clone.querySelectorAll('[data-qwfv-field]').forEach(
                    (el) => el.removeAttribute('data-qwfv-field')
                );
                form.replaceWith(clone);
            }"""
        )
        address_entry.click_and_clear(page, controls["postcode"])
        page.keyboard.type("10115")
        assert page.input_value('#shipping input[name="postcode"]') == "10115"
        address_entry.click_and_clear(page, controls["street"])
        page.keyboard.type("Ring")
        assert page.input_value('#shipping input[name="street[0]"]') == "Ring"
    finally:
        page.close()


def test_address_scenario_clears_prefilled_form(browser):
    # Magento восстанавливает адрес из checkout-data: поля уже заполнены,
    # поэтому автозаполнение города после индекса не детектируется.
    html = (
        make_html(autofill=True)
        .replace(
            '<input name="postcode" autocomplete="postal-code">',
            '<input name="postcode" autocomplete="postal-code" value="08344">',
        )
        .replace(
            '<input name="city" autocomplete="address-level2">',
            '<input name="city" autocomplete="address-level2" value="Grünhain-Beierfeld">',
        )
        .replace(
            '<input name="street[0]" autocomplete="address-line1">',
            '<input name="street[0]" autocomplete="address-line1" value="Main Street">',
        )
    )
    page = open_page(browser, html)
    try:
        result = address_entry.run_address_scenario(
            page,
            {"postcode": "10115", "city": "Berlin", "street": "Ring", "house_no": "7"},
            autofill_timeout_ms=1500,
        )
        assert result.city_autofilled is True
        assert page.input_value('input[name="city"]') == "Berlin"
        assert page.input_value('input[name="street[0]"]') == "Ring 7"
    finally:
        page.close()
