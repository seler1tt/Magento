"""Обогащение таблицы companies: для каждой компании открывает её сайт, находит Impressum/Imprint,
извлекает реквизиты через DeepSeek и записывает результат обратно в PostgreSQL.

Запуск (веб-сервер не нужен):
    python enrich_companies.py [--company "ACME GmbH"] [--limit N] [--status 0]

Подключение к базе — из тех же переменных окружения, что у веб-сервиса
(DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD). Ключ DeepSeek — DEEPSEEK_API_KEY.
"""
import argparse
import logging
import os
import sys
import time
from enum import IntEnum
from urllib import robotparser
from urllib.parse import urlsplit

import psycopg2
import requests
from psycopg2.extras import Json, RealDictCursor

import impressum

DB_CONNECT_TIMEOUT_S = 10
HTTP_TIMEOUT_S = 20
# Небольшая пауза между запросами к одному сайту.
REQUEST_DELAY_S = 1
MODEL_ENV = "DEEPSEEK_MODEL"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

log = logging.getLogger("enrich")


class Status(IntEnum):
    """Коды столбца companies.status. NULL означает «импортировано, ещё не обработано»."""

    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5


def load_dotenv(path=None):
    """Дочитывает DEEPSEEK_API_KEY и т.п. из .env, если их нет в окружении."""
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as env_file:
        for line in env_file:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def connect():
    return psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=os.environ["DB_PORT"],
        dbname=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        connect_timeout=DB_CONNECT_TIMEOUT_S,
        cursor_factory=RealDictCursor,
    )


def select_companies(conn, company=None, limit=None, status=None):
    """Строки в порядке id. По умолчанию — ещё не OK (status IS NULL OR status <> 0)."""
    conditions = []
    params = []
    if company:
        conditions.append("company_name = %s")
        params.append(company)
    if status is None:
        conditions.append("(status IS NULL OR status <> 0)")
    else:
        conditions.append("status = %s")
        params.append(status)
    sql = "SELECT * FROM companies WHERE " + " AND ".join(conditions) + " ORDER BY id"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


class RobotsDisallowedError(Exception):
    """robots.txt сайта запрещает обход запрошенного URL."""


# robots.txt каждого хоста загружается один раз за прогон: значение — RobotFileParser или None.
ROBOTS_CACHE = {}


def _robots_parser(url):
    """RobotFileParser хоста или None, если robots.txt нет или он недоступен (ограничений нет)."""
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    if origin in ROBOTS_CACHE:
        return ROBOTS_CACHE[origin]
    parser = robotparser.RobotFileParser()
    try:
        response = requests.get(
            origin + "/robots.txt",
            headers={"User-Agent": USER_AGENT},
            timeout=HTTP_TIMEOUT_S,
        )
        if response.status_code == 200:
            parser.parse(response.text.splitlines())
        else:
            # 4xx/5xx или редирект на не-robots: считаем, что ограничений нет.
            parser = None
    except requests.RequestException:
        parser = None
    ROBOTS_CACHE[origin] = parser
    return parser


def _fetch(url):
    parser = _robots_parser(url)
    if parser is not None and not parser.can_fetch(USER_AGENT, url):
        raise RobotsDisallowedError(f"robots.txt disallows {url}")
    response = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=HTTP_TIMEOUT_S)
    response.raise_for_status()
    return response


def _text(value):
    """Непустая строка без окружающих пробелов или None."""
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _postal_address(data):
    """Склеивает street/house_no/postcode/city/country в одну строку и отдаёт части адреса."""
    address = data.get("postal_address")
    if not isinstance(address, dict):
        address = {}
    parts = {key: _text(address.get(key)) for key in ("street", "house_no", "postcode", "city", "country")}
    joined = ", ".join(value for value in parts.values() if value)
    return joined, parts


def build_result(data, company_name):
    """Определяет статус по §4.6 и собирает значения для записи в companies."""
    address, parts = _postal_address(data)
    values = {
        "legal_name": _text(data.get("company_name")),
        "handelsregister": _text(data.get("handelsregister")),
        "vat_number": _text(data.get("vat_number")),
        "phone": _text(data.get("phone")),
        "email": _text(data.get("email")),
        "responsible_person": _text(data.get("responsible_person")),
    }
    detected = any(list(values.values()) + list(parts.values()))
    address_complete = all(parts[key] for key in ("postcode", "city", "street", "house_no"))

    if not detected:
        status = Status.PARSING_FAILED
    elif not address_complete:
        status = Status.ADDRESS_INCOMPLETE
    else:
        status = Status.OK

    return {
        "status": status,
        "legal_name": values["legal_name"] or company_name,
        "postal_address": address or None,
        "handelsregister": values["handelsregister"],
        "vat_number": values["vat_number"],
        "phone": values["phone"],
        "email": values["email"],
        "responsible_person": values["responsible_person"],
        "raw_json": data,
    }


def process_company(row, api_key):
    """Обрабатывает одну компанию. Сетевые ошибки и ошибки DeepSeek API — на совести вызывающего."""
    url = impressum.normalize_url(row["web"])
    if url is None:
        log.info("%r: web is empty", row["company_name"])
        return {"status": Status.NO_WEBSITE}

    home = _fetch(url)
    time.sleep(REQUEST_DELAY_S)

    imprint_url = impressum.find_impressum_url(home.content, home.url)
    if imprint_url is None:
        log.info("%r: no Impressum link on %s", row["company_name"], url)
        return {"status": Status.NO_IMPRESSUM_LINK_FOUND}

    page = _fetch(imprint_url)
    text = impressum.visible_text(page.content)
    optimized = impressum.optimize_text(text)
    log.info(
        "%r: impressum %s, %d -> %d chars (~%d -> ~%d tokens)",
        row["company_name"],
        imprint_url,
        len(text),
        len(optimized),
        impressum.estimate_tokens(text),
        impressum.estimate_tokens(optimized),
    )

    try:
        data = impressum.extract_with_deepseek(
            optimized, api_key, model=os.environ.get(MODEL_ENV) or None
        )
    except impressum.EmptyResponseError as exc:
        log.warning("%r: %s", row["company_name"], exc)
        return {"status": Status.PARSING_FAILED, "impressum_url": imprint_url, "raw_json": None}
    except requests.RequestException as exc:
        # Ошибка DeepSeek API: найденный Impressum сохраняем, реквизитов нет.
        # Тело ответа содержит причину (например, неверная модель или формат запроса).
        body = getattr(exc.response, "text", "") if exc.response is not None else ""
        log.warning("%r: DeepSeek API error: %s %s", row["company_name"], exc, body[:500])
        return {"status": Status.ERROR, "impressum_url": imprint_url}

    result = build_result(data, row["company_name"])
    result["impressum_url"] = imprint_url
    return result


def save_result(conn, row_id, result):
    with conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE companies SET
                status             = %s,
                impressum_url      = %s,
                legal_name         = %s,
                postal_address     = %s,
                handelsregister    = %s,
                vat_number         = %s,
                phone              = %s,
                email              = %s,
                responsible_person = %s,
                raw_json           = %s,
                updated_at         = NOW()
            WHERE id = %s
            """,
            (
                int(result["status"]),
                result.get("impressum_url"),
                result.get("legal_name"),
                result.get("postal_address"),
                result.get("handelsregister"),
                result.get("vat_number"),
                result.get("phone"),
                result.get("email"),
                result.get("responsible_person"),
                Json(result["raw_json"]) if result.get("raw_json") is not None else None,
                row_id,
            ),
        )


def set_status(conn, row_id, status):
    with conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE companies SET status = %s, updated_at = NOW() WHERE id = %s",
            (int(status), row_id),
        )


def run(args):
    load_dotenv()
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        sys.exit("DEEPSEEK_API_KEY is not set (environment or .env)")

    conn = connect()
    try:
        rows = select_companies(conn, company=args.company, limit=args.limit, status=args.status)
        if not rows:
            log.info("No companies to process")
            return
        for row in rows:
            log.info("Processing %r", row["company_name"])
            try:
                result = process_company(row, api_key)
            except RobotsDisallowedError as exc:
                # Обход сайта запрещён robots.txt: данные не трогаем, фиксируем ERROR.
                log.warning("%r: %s", row["company_name"], exc)
                set_status(conn, row["id"], Status.ERROR)
                continue
            except requests.RequestException as exc:
                # Недоступный сайт, HTTP 4xx/5xx, ошибка DeepSeek API: пакет не останавливаем.
                log.warning("%r: transport error: %s", row["company_name"], exc)
                set_status(conn, row["id"], Status.ERROR)
                continue
            if result["status"] in (Status.NO_WEBSITE, Status.NO_IMPRESSUM_LINK_FOUND):
                # Ранние пути отказа: меняется только статус, извлечённые поля не трогаем.
                set_status(conn, row["id"], result["status"])
            else:
                save_result(conn, row["id"], result)
            log.info("%r: %s", row["company_name"], result["status"].name)
    finally:
        conn.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Extract Impressum data via DeepSeek.")
    parser.add_argument("--company", help="process only this company")
    parser.add_argument("--limit", type=int, help="process at most N rows")
    parser.add_argument("--status", type=int, help="process only rows with this status")
    return parser.parse_args(argv)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    run(parse_args())
