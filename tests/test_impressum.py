"""Чистая логика обогащения: URL, поиск Impressum, видимый текст, обрезка и статусы."""
import enrich_companies
import impressum


# --- URL и ссылка Impressum -------------------------------------------------

def test_normalize_url():
    assert impressum.normalize_url("www.example.de") == "https://www.example.de"
    assert impressum.normalize_url("https://example.de") == "https://example.de"
    assert impressum.normalize_url("  ") is None
    assert impressum.normalize_url(None) is None


def test_find_impressum_url_by_visible_text():
    html = '<footer><a href="/impressum">Impressum</a></footer>'
    assert impressum.find_impressum_url(html, "https://example.de/") == "https://example.de/impressum"


def test_find_impressum_url_by_href():
    html = '<a href="../legal/imprint.html"><span>Rechtliches</span></a>'
    assert (
        impressum.find_impressum_url(html, "https://example.de/shop/")
        == "https://example.de/legal/imprint.html"
    )


def test_find_impressum_url_none():
    assert impressum.find_impressum_url('<a href="/about">About</a>', "https://example.de/") is None


# --- Видимый текст и оптимизация -------------------------------------------

def test_visible_text_drops_scripts_and_navigation():
    html = """<html><head><style>.x{}</style><script>var a = 1;</script></head>
    <body><nav>Menu</nav><header>Head</header>
    <p>ACME   GmbH</p><footer>© 2024</footer></body></html>"""
    text = impressum.visible_text(html)
    assert "ACME GmbH" in text
    assert "Menu" not in text and "Head" not in text
    assert "var a" not in text and "©" not in text


def test_optimize_text_keeps_short_text():
    text = "Impressum\nACME GmbH"
    assert impressum.optimize_text(text) == text


def test_optimize_text_ignores_title_and_menu_occurrences():
    legal = (
        "Anbieter\n"
        "ACME GmbH\n"
        "Hauptstraße 5\n"
        "10115 Berlin\n"
        "Telefon: +49 30 1234567\n"
        "E-Mail: info@acme.de\n"
        "USt-IdNr.: DE123456789\n"
    )
    text = (
        "Impressum – Weine online kaufen\n"
        + "Menüpunkt " * 800
        + "\nImpressum\nZurück\nImpressum anzeigen\nNeuheiten\n"
        + legal
        + "Wir sind für die Inhalte verantwortlich. " * 300
    )
    optimized = impressum.optimize_text(text, 2000)
    assert optimized.startswith("Anbieter")
    assert "DE123456789" in optimized
    # Хвост не тянется до конца страницы из-за слова «verantwortlich» в тексте оговорок.
    assert len(optimized) < 1000


def test_optimize_text_finds_legal_heading_inside_line():
    legal = (
        "LEGAL DISCLOSURE • ANGABEN GEMÄSS § 5 DDG\n"
        "Acme Portable GmbH\n"
        "Phone: +49 721 570 453-0\n"
        "E-Mail: sales@acme.example\n"
    )
    text = "Startseite\n" + "Produkt " * 800 + "\n" + legal + "Rechtliches " * 100
    optimized = impressum.optimize_text(text, 2000)
    assert optimized.startswith("LEGAL DISCLOSURE")
    assert "sales@acme.example" in optimized
    assert "Startseite" not in optimized


def test_optimize_text_small_budget_keeps_data_lines():
    legal = (
        "Anbieter\n"
        "ACME GmbH\n"
        "Hauptstraße 5\n"
        "10115 Berlin\n"
        "Telefon: +49 30 1234567\n"
        "E-Mail: info@acme.de\n"
        "USt-IdNr.: DE123456789\n"
        "Geschäftsführer: Max Mustermann\n"
    )
    text = "Impressum\n" + ("HTML Menüpunkt " * 2000) + "\n" + legal
    optimized = impressum.optimize_text(text, 300)
    assert len(optimized) <= 300
    for value in ("Anbieter", "ACME GmbH", "10115 Berlin", "+49 30 1234567",
                  "info@acme.de", "DE123456789"):
        assert value in optimized



    legal = (
        "Impressum\n"
        "ACME GmbH\n"
        "Main Street 12\n"
        "10115 Berlin\n"
        "Telefon: +49 30 1234567\n"
        "E-Mail: info@acme.de\n"
        "USt-IdNr.: DE123456789\n"
        "Geschäftsführer: Max Mustermann\n"
    )
    text = ("Menü Home Produkte Kontakt" * 500) + legal + ("Datenschutz AGB Kontakt" * 500)
    optimized = impressum.optimize_text(text)
    assert len(optimized) < len(text)
    assert len(optimized) <= impressum.MAX_TEXT_CHARS
    assert "Impressum" in optimized
    assert "DE123456789" in optimized
    assert "Geschäftsführer" in optimized


# --- Статусы по §4.6 ---------------------------------------------------------

FULL_ADDRESS = {
    "street": "Main Street",
    "house_no": "12",
    "postcode": "10115",
    "city": "Berlin",
    "country": "Germany",
}


def test_build_result_ok():
    data = {
        "company_name": "ACME GmbH",
        "postal_address": FULL_ADDRESS,
        "handelsregister": "HRB 12345",
        "vat_number": "DE123456789",
        "phone": "+49 30 1234567",
        "email": "info@acme.de",
        "responsible_person": "Max Mustermann",
    }
    result = enrich_companies.build_result(data, "ACME GmbH")
    assert result["status"] is enrich_companies.Status.OK
    assert result["postal_address"] == "Main Street, 12, 10115, Berlin, Germany"
    assert result["raw_json"] is data


def test_build_result_address_incomplete():
    data = {"company_name": "ACME GmbH", "postal_address": {"street": "Main Street", "postcode": "10115", "city": "Berlin"}}
    result = enrich_companies.build_result(data, "ACME GmbH")
    assert result["status"] is enrich_companies.Status.ADDRESS_INCOMPLETE


def test_build_result_parsing_failed():
    result = enrich_companies.build_result({}, "ACME GmbH")
    assert result["status"] is enrich_companies.Status.PARSING_FAILED
    assert result["postal_address"] is None


def test_build_result_legal_name_falls_back_to_csv():
    data = {"postal_address": FULL_ADDRESS}
    result = enrich_companies.build_result(data, "ACME GmbH")
    assert result["status"] is enrich_companies.Status.OK
    assert result["legal_name"] == "ACME GmbH"
