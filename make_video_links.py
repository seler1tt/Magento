"""Ссылки на видео компаний: генерирует, сохраняет и печатает /watch?id=<token>.

    python make_video_links.py [--company "ACME GmbH"] [--base-url http://localhost:8000] [--force]

Обрабатываются компании, у которых есть видео (JOIN videos) и ещё нет link_token; с --force — все такие
компании. Повторный запуск идемпотентен: компании с токеном пропускаются.
Токен — HMAC-SHA256(VIDEO_LINK_SECRET, str(id)), см. web_service.make_link_token.
"""
import argparse
import os
import sys

import enrich_companies
from web_service import _connect, make_link_token


def select_companies(cur, company=None, force=False):
    """id компаний с видео, в порядке id."""
    conditions = []
    params = []
    if not force:
        conditions.append("c.link_token IS NULL")
    if company:
        conditions.append("c.company_name = %s")
        params.append(company)
    sql = "SELECT c.id FROM companies c JOIN videos v ON v.company_name = c.company_name"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY c.id"
    cur.execute(sql, params)
    return [row["id"] for row in cur.fetchall()]


def make_links(conn, base_url, company=None, force=False):
    """Вычисляет и сохраняет токены; возвращает ссылки после COMMIT."""
    links = []
    with conn, conn.cursor() as cur:
        for company_id in select_companies(cur, company=company, force=force):
            token = make_link_token(company_id)
            cur.execute("UPDATE companies SET link_token = %s WHERE id = %s", (token, company_id))
            links.append(f"{base_url}/watch?id={token}")
    return links


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Generate shareable /watch?id=<token> video links.")
    parser.add_argument("--company", help="process only this company")
    parser.add_argument("--base-url", help="base URL of the links (default: VIDEO_BASE_URL)")
    parser.add_argument("--force", action="store_true", help="regenerate tokens that already exist")
    return parser.parse_args(argv)


def main(argv=None):
    # DB_*, VIDEO_LINK_SECRET и VIDEO_BASE_URL берутся из окружения, недостающие — из .env.
    enrich_companies.load_dotenv()
    args = parse_args(argv)
    base_url = (args.base_url or os.environ.get("VIDEO_BASE_URL", "")).strip().rstrip("/")
    if not base_url:
        sys.exit("Base URL is not set: pass --base-url or set VIDEO_BASE_URL")
    if not os.environ.get("VIDEO_LINK_SECRET"):
        sys.exit("VIDEO_LINK_SECRET is not set (environment or .env)")
    conn = _connect()
    try:
        links = make_links(conn, base_url, company=args.company, force=args.force)
    finally:
        conn.close()
    for link in links:
        print(link)


if __name__ == "__main__":
    main()
