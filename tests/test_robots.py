"""robots.txt: запрещённые URL не запрашиваются, проверка кэшируется по хосту."""
import argparse

import pytest

import enrich_companies


class FakeResponse:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise enrich_companies.requests.HTTPError(f"HTTP {self.status_code}")


@pytest.fixture(autouse=True)
def clear_robots_cache():
    enrich_companies.ROBOTS_CACHE.clear()
    yield
    enrich_companies.ROBOTS_CACHE.clear()


def test_fetch_refuses_url_disallowed_by_robots(monkeypatch):
    requested = []

    def fake_get(url, headers=None, timeout=None):
        requested.append(url)
        assert url == "https://example.de/robots.txt"
        return FakeResponse(200, "User-agent: *\nDisallow: /impressum\n")

    monkeypatch.setattr(enrich_companies.requests, "get", fake_get)
    with pytest.raises(enrich_companies.RobotsDisallowedError):
        enrich_companies._fetch("https://example.de/impressum")
    # Страница Impressum не запрашивалась вовсе.
    assert requested == ["https://example.de/robots.txt"]


def test_fetch_proceeds_when_robots_allows(monkeypatch):
    requested = []

    def fake_get(url, headers=None, timeout=None):
        requested.append(url)
        if url.endswith("/robots.txt"):
            return FakeResponse(200, "User-agent: *\nDisallow: /admin\n")
        return FakeResponse(200, "<html>Impressum</html>")

    monkeypatch.setattr(enrich_companies.requests, "get", fake_get)
    response = enrich_companies._fetch("https://example.de/impressum")
    assert response.text == "<html>Impressum</html>"
    assert requested == ["https://example.de/robots.txt", "https://example.de/impressum"]


def test_fetch_allows_when_robots_is_missing(monkeypatch):
    requested = []

    def fake_get(url, headers=None, timeout=None):
        requested.append(url)
        if url.endswith("/robots.txt"):
            return FakeResponse(404, "")
        return FakeResponse(200, "page")

    monkeypatch.setattr(enrich_companies.requests, "get", fake_get)
    assert enrich_companies._fetch("https://example.de/impressum").text == "page"
    assert requested[-1] == "https://example.de/impressum"


def test_fetch_allows_when_robots_is_unreachable(monkeypatch):
    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/robots.txt"):
            raise enrich_companies.requests.ConnectionError("robots timeout")
        return FakeResponse(200, "page")

    monkeypatch.setattr(enrich_companies.requests, "get", fake_get)
    assert enrich_companies._fetch("https://example.de/impressum").text == "page"


def test_robots_is_fetched_once_per_host(monkeypatch):
    robots_requests = []

    def fake_get(url, headers=None, timeout=None):
        if url.endswith("/robots.txt"):
            robots_requests.append(url)
            return FakeResponse(200, "User-agent: *\nDisallow: /admin\n")
        return FakeResponse(200, "page")

    monkeypatch.setattr(enrich_companies.requests, "get", fake_get)
    enrich_companies._fetch("https://example.de/")
    enrich_companies._fetch("https://example.de/impressum")
    assert robots_requests == ["https://example.de/robots.txt"]


def test_run_marks_robots_disallowed_as_error(monkeypatch):
    statuses = []

    class FakeConn:
        def close(self):
            pass

    monkeypatch.setattr(enrich_companies, "load_dotenv", lambda: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(enrich_companies, "connect", lambda: FakeConn())
    monkeypatch.setattr(
        enrich_companies,
        "select_companies",
        lambda conn, company=None, limit=None, status=None: [
            {"id": 7, "company_name": "ACME", "web": "https://acme.de"}
        ],
    )

    def disallowed(row, api_key):
        raise enrich_companies.RobotsDisallowedError("robots.txt disallows https://acme.de")

    monkeypatch.setattr(enrich_companies, "process_company", disallowed)
    monkeypatch.setattr(
        enrich_companies,
        "set_status",
        lambda conn, row_id, status: statuses.append((row_id, int(status))),
    )

    enrich_companies.run(argparse.Namespace(company=None, limit=None, status=None))
    assert statuses == [(7, 4)]
