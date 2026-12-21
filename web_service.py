"""Веб-сервис: загрузка видео и поиск его URL по названию компании,
импорт компаний из CSV и чтение их данных (включая извлечённый Impressum),
страница плеера /watch?id=<token> и учёт времени просмотра."""
import csv
import hashlib
import hmac
import io
import math
import mimetypes
import os
import re
import tempfile
import time
from urllib.parse import quote

import psycopg2
from flask import Flask, abort, g, jsonify, render_template_string, request, send_from_directory
from psycopg2.extras import RealDictCursor

import apply_zoom

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
# Результаты worker.py; отдаются по /media/processed/.
PROCESSED_DIR = os.path.join(UPLOAD_DIR, "processed")
# Таблица companies; выполняется при старте.
COMPANIES_SCHEMA_FILE = os.path.join(BASE_DIR, "schema.sql")

DB_CONNECT_TIMEOUT_S = 10
# Сколько ждать готовности базы при старте: 30 попыток по 2 с.
DB_WAIT_ATTEMPTS = 30
DB_WAIT_DELAY_S = 2
MAX_UPLOAD_BYTES = 1024 ** 3
DEFAULT_EXTENSION = ".webm"
VIDEO_EXTENSIONS = {".webm", ".mp4", ".m4v", ".mkv", ".mov", ".avi", ".ogv"}
# засчитываются только просмотры длиннее 5 с;
# больше суток — заведомо неверное значение, оно игнорируется.
MIN_VIEW_SECONDS = 5
MAX_VIEW_SECONDS = 24 * 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    id           SERIAL      PRIMARY KEY,
    company_name TEXT        NOT NULL UNIQUE,
    file_path    TEXT        NOT NULL,
    video_url    TEXT        NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- Zoom-обработка (worker.py). ADD COLUMN IF NOT EXISTS дополняет таблицу, созданную без этих колонок.
-- processing_status: pending -> processing -> done | skipped (нет sidecar) | failed.
ALTER TABLE videos
    ADD COLUMN IF NOT EXISTS zoom_path           TEXT,
    ADD COLUMN IF NOT EXISTS processing_status   TEXT NOT NULL DEFAULT 'pending',
    ADD COLUMN IF NOT EXISTS processing_error    TEXT,
    ADD COLUMN IF NOT EXISTS processed_file_path TEXT,
    ADD COLUMN IF NOT EXISTS processed_video_url TEXT;
"""

# В Python до 3.11 и в части реестров Windows для .webm нет типа: файл отдавался бы как
# application/octet-stream, и Chromium скачивал бы его вместо воспроизведения.
mimetypes.add_type("video/webm", ".webm")
mimetypes.add_type("video/mp4", ".mp4")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES


def _connect():
    # Параметры подключения приходят только из окружения (docker-compose.yml / .env).
    return psycopg2.connect(
        host=os.environ["DB_HOST"],
        port=os.environ["DB_PORT"],
        dbname=os.environ["DB_NAME"],
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        connect_timeout=DB_CONNECT_TIMEOUT_S,
        cursor_factory=RealDictCursor,
    )


def _wait_for_db():
    """healthcheck на pg_isready может пройти раньше, чем PostgreSQL начнёт принимать TCP-подключения
    (при первом запуске образ postgres поднимает временный сервер только на unix-сокете), поэтому повторяем."""
    for attempt in range(1, DB_WAIT_ATTEMPTS + 1):
        try:
            return _connect()
        except psycopg2.OperationalError as exc:
            if attempt == DB_WAIT_ATTEMPTS:
                raise
            app.logger.warning("Database is not ready (%s), retrying in %s s", exc, DB_WAIT_DELAY_S)
            time.sleep(DB_WAIT_DELAY_S)


def init_storage():
    os.makedirs(PROCESSED_DIR, exist_ok=True)
    with open(COMPANIES_SCHEMA_FILE, encoding="utf-8") as schema_file:
        companies_schema = schema_file.read()
    conn = _wait_for_db()
    try:
        with conn, conn.cursor() as cur:
            # Схему одновременно создают все процессы mod_wsgi, а CREATE TABLE IF NOT EXISTS
            # в PostgreSQL при гонке падает с UniqueViolation: блокировка до конца транзакции.
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('videos_schema'))")
            cur.execute(SCHEMA)
            cur.execute(companies_schema)
    finally:
        conn.close()


def get_db():
    # psycopg2-соединение нельзя делить между потоками, поэтому у каждого запроса своё.
    if "db" not in g:
        g.db = _connect()
    return g.db


@app.teardown_appcontext
def close_db(exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def _error(status, message):
    response = jsonify({"error": message})
    response.status_code = status
    return response


@app.errorhandler(404)
def not_found(exc):
    return _error(404, "Not found")


@app.errorhandler(413)
def too_large(exc):
    return _error(413, f"File is larger than {MAX_UPLOAD_BYTES} bytes")


def _base_filename(company_name):
    """Название компании становится частью имени файла и URL: оставляем только безопасные символы."""
    cleaned = re.sub(r"[^\w.-]+", "_", company_name, flags=re.UNICODE)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-")[:150].strip("._-")
    if not cleaned:
        return "video"
    if re.fullmatch(r"(?i)con|prn|aux|nul|com\d|lpt\d", cleaned):
        return f"_{cleaned}"
    return cleaned


def _extension(filename):
    ext = os.path.splitext(filename or "")[1].lower()
    return ext or DEFAULT_EXTENSION


def _pick_filename(cur, company_name, ext):
    """"A/B" и "A B" дают одно имя файла: чужой файл не перезаписываем, а добавляем суффикс.

    Уникальным должно быть и имя без расширения: от него строятся <имя>.zoom.json и processed/<имя>.webm."""
    base = _base_filename(company_name)
    n = 1
    while True:
        stem = base if n == 1 else f"{base}_{n}"
        cur.execute(
            r"SELECT 1 FROM videos WHERE regexp_replace(file_path, '\.[^./]*$', '') = %s"
            " AND company_name <> %s",
            (os.path.join(UPLOAD_DIR, stem), company_name),
        )
        if cur.fetchone() is None:
            return f"{stem}{ext}"
        n += 1


def _remove_quietly(path):
    if path is None:
        return
    try:
        os.remove(path)
    except OSError:
        pass


def _video_url(filename):
    # host_url берётся из запроса, поэтому URL совпадает с адресом, по которому к сервису обратился клиент.
    return f"{request.host_url}media/{quote(filename)}"


def _save_temp(file):
    fd, tmp_path = tempfile.mkstemp(dir=UPLOAD_DIR, suffix=".part")
    os.close(fd)
    file.save(tmp_path)
    return tmp_path


@app.post("/upload")
def upload_video():
    """UploadVideo: multipart/form-data с полями file и company_name;
    необязательное поле zoom — sidecar <видео>.zoom.json, по нему worker.py отрендерит zoom."""
    company_name = (request.form.get("company_name") or "").strip()
    file = request.files.get("file")
    zoom_file = request.files.get("zoom")
    if not company_name:
        return _error(400, "company_name is required")
    if file is None or not file.filename:
        return _error(400, "file is required")
    ext = _extension(file.filename)
    if ext not in VIDEO_EXTENSIONS:
        return _error(400, f"Unsupported file type {ext!r}")

    # Файл сначала целиком пишется во временный: блокировка базы не держится, пока идёт загрузка,
    # а оборванная загрузка не портит уже сохранённое видео.
    tmp_paths = []
    try:
        tmp_path = _save_temp(file)
        tmp_paths.append(tmp_path)
        tmp_zoom_path = None
        if zoom_file is not None and zoom_file.filename:
            tmp_zoom_path = _save_temp(zoom_file)
            tmp_paths.append(tmp_zoom_path)
            try:
                apply_zoom.load_sidecar(tmp_zoom_path)
            except ValueError as exc:
                return _error(400, str(exc))
        # with conn: COMMIT при успехе, ROLLBACK при исключении.
        with get_db() as conn, conn.cursor() as cur:
            # EXCLUSIVE не мешает чтению, но выстраивает загрузки в очередь:
            # иначе две параллельные загрузки могли бы выбрать одно и то же имя файла.
            cur.execute("LOCK TABLE videos IN EXCLUSIVE MODE")
            cur.execute(
                "SELECT file_path, zoom_path, processed_file_path FROM videos WHERE company_name = %s",
                (company_name,),
            )
            previous = cur.fetchone()
            filename = _pick_filename(cur, company_name, ext)
            file_path = os.path.join(UPLOAD_DIR, filename)
            video_url = _video_url(filename)
            zoom_path = apply_zoom.sidecar_path(file_path) if tmp_zoom_path else None
            os.replace(tmp_path, file_path)
            if zoom_path:
                os.replace(tmp_zoom_path, zoom_path)
            # Новое видео снова ждёт обработки: прежний результат к нему не относится. Удаляем его
            # под блокировкой: после COMMIT worker может записать новый результат по тому же пути.
            if previous is not None:
                _remove_quietly(previous["processed_file_path"])
            cur.execute(
                """
                INSERT INTO videos (company_name, file_path, video_url, zoom_path) VALUES (%s, %s, %s, %s)
                ON CONFLICT (company_name) DO UPDATE SET
                    file_path           = EXCLUDED.file_path,
                    video_url           = EXCLUDED.video_url,
                    zoom_path           = EXCLUDED.zoom_path,
                    processing_status   = 'pending',
                    processing_error    = NULL,
                    processed_file_path = NULL,
                    processed_video_url = NULL,
                    updated_at          = NOW()
                """,
                (company_name, file_path, video_url, zoom_path),
            )
    except OSError as exc:
        # Например, в Windows файл нельзя заменить, пока его кто-то воспроизводит.
        app.logger.exception("Upload failed for %r", company_name)
        return _error(500, f"Could not store the file: {exc.strerror or exc}")
    finally:
        for path in tmp_paths:
            if os.path.exists(path):
                os.remove(path)

    if previous is not None:
        # Повторная загрузка с другим расширением или без sidecar оставила бы старые файлы сиротами.
        if previous["file_path"] != file_path:
            _remove_quietly(previous["file_path"])
        if previous["zoom_path"] != zoom_path:
            _remove_quietly(previous["zoom_path"])

    return jsonify({"company_name": company_name, "video_url": video_url})


@app.get("/get_video_url")
def get_video_url():
    """GetVideoURL: ?company_name=<name>."""
    company_name = (request.args.get("company_name") or "").strip()
    if not company_name:
        return _error(400, "company_name is required")
    with get_db().cursor() as cur:
        cur.execute(
            "SELECT company_name, video_url FROM videos WHERE company_name = %s", (company_name,)
        )
        row = cur.fetchone()
    if row is None:
        return _error(404, f"Company {company_name!r} not found")
    return jsonify({"company_name": row["company_name"], "video_url": row["video_url"]})


@app.get("/media/<path:filename>")
def media(filename):
    # Под Apache /media/ отдаёт сам Apache (Alias в apache.conf) и сюда запрос не доходит;
    # маршрут нужен при запуске через python web_service.py.
    # Незавершённые загрузки лежат в той же папке, но отдавать их не нужно.
    if filename.endswith(".part"):
        abort(404)
    # send_from_directory не выпускает за пределы папки и поддерживает Range: видео можно перематывать.
    return send_from_directory(UPLOAD_DIR, filename)


@app.get("/videos")
def list_videos():
    with get_db().cursor() as cur:
        cur.execute(
            "SELECT company_name, file_path, video_url, processing_status, processed_video_url,"
            " processing_error, created_at, updated_at"
            " FROM videos ORDER BY company_name"
        )
        rows = cur.fetchall()
    return jsonify(rows)


UPLOAD_COMPANIES_FORM = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Upload companies</title></head>
<body>
<h1>Upload companies CSV</h1>
<form method="post" action="/upload_companies" enctype="multipart/form-data">
    <input type="file" name="file" accept=".csv" required>
    <button type="submit">Upload</button>
</form>
<p><a href="/companies">Companies</a></p>
</body>
</html>"""


def _csv_value(row, key):
    """Значение столбца CSV без окружающих пробелов; пустое — None."""
    value = row.get(key)
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


@app.get("/upload_companies")
def upload_companies_form():
    return render_template_string(UPLOAD_COMPANIES_FORM)


@app.post("/upload_companies")
def upload_companies():
    """Импорт CSV (UTF-8, разделитель ';'): upsert по company_name.

    Обновляются только столбцы из CSV; status и извлечённые поля не трогаются.
    """
    file = request.files.get("file")
    if file is None or not file.filename:
        return _error(400, "file is required")
    try:
        text = file.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        return _error(400, "CSV must be UTF-8 encoded")

    reader = csv.DictReader(io.StringIO(text), delimiter=";", quotechar='"')
    if reader.fieldnames:
        # В образце заголовок заканчивается пробелом ("Web ").
        reader.fieldnames = [name.strip() for name in reader.fieldnames]

    imported = updated = total_rows = 0
    with get_db() as conn, conn.cursor() as cur:
        for row in reader:
            company_name = (row.get("Company Name") or "").strip()
            if not company_name:
                continue
            values = (
                company_name,
                _csv_value(row, "Language"),
                _csv_value(row, "Country"),
                _csv_value(row, "Postcode"),
                _csv_value(row, "City"),
                _csv_value(row, "Street"),
                _csv_value(row, "HouseNo"),
                _csv_value(row, "Web"),
            )
            cur.execute(
                """
                INSERT INTO companies
                    (company_name, language, country, postcode, city, street, house_no, web)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (company_name) DO UPDATE SET
                    language = EXCLUDED.language,
                    country  = EXCLUDED.country,
                    postcode = EXCLUDED.postcode,
                    city     = EXCLUDED.city,
                    street   = EXCLUDED.street,
                    house_no = EXCLUDED.house_no,
                    web      = EXCLUDED.web
                RETURNING (xmax = 0) AS inserted
                """,
                values,
            )
            total_rows += 1
            if cur.fetchone()["inserted"]:
                imported += 1
            else:
                updated += 1

    return jsonify({"imported": imported, "updated": updated, "total_rows": total_rows})


@app.get("/companies")
def list_companies():
    """Все компании; ?status=N — фильтр по коду статуса."""
    sql = "SELECT * FROM companies"
    params = ()
    status = request.args.get("status")
    if status is not None:
        try:
            status = int(status)
        except ValueError:
            return _error(400, "status must be an integer")
        sql += " WHERE status = %s"
        params = (status,)
    sql += " ORDER BY id"
    with get_db().cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return jsonify(rows)


@app.get("/companies/<company_name>")
def get_company(company_name):
    with get_db().cursor() as cur:
        cur.execute("SELECT * FROM companies WHERE company_name = %s", (company_name,))
        row = cur.fetchone()
    if row is None:
        return _error(404, f"Company {company_name!r} not found")
    return jsonify(row)


def make_link_token(company_id):
    """Токен ссылки /watch?id=...: HMAC-SHA256 от id компании с ключом VIDEO_LINK_SECRET (hex).

    Простой SHA256(id) любой посчитает для соседних id, а без секрета токен для них не вычислить.
    Токен не содержит id, поэтому id из URL не извлечь."""
    secret = os.environ.get("VIDEO_LINK_SECRET", "")
    if not secret:
        raise RuntimeError("VIDEO_LINK_SECRET is not set")
    return hmac.new(secret.encode("utf-8"), str(company_id).encode("utf-8"), hashlib.sha256).hexdigest()


WATCH_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>{{ company_name }} — video</title>
</head>
<body>
  <video id="player" width="640" height="360" controls>
    <source src="{{ video_url }}" type="{{ mime_type }}">
    Your browser does not support HTML5 video.
  </video>

  <div id="endscreen" hidden>
    <a href="https://demo.magento.qaddress.com" target="_blank" rel="noopener">
      Try our Demo Shop
    </a>
  </div>

  <script>
    const TOKEN_FROM_URL = {{ token|tojson }};
    let watched = 0, lastTs = null;
    const video = document.getElementById('player');

    // Считается только время воспроизведения: пауза, перемотка и буферизация останавливают таймер.
    function start() { if (lastTs === null) { lastTs = Date.now(); } }
    function stop() { if (lastTs !== null) { watched += (Date.now() - lastTs) / 1000; lastTs = null; } }

    video.addEventListener('play', start);
    // После буферизации и перемотки воспроизведение продолжается событием playing, а не play.
    video.addEventListener('playing', start);
    video.addEventListener('pause', stop);
    video.addEventListener('seeking', stop);
    video.addEventListener('waiting', stop);
    video.addEventListener('ended', () => { stop(); report(); showEndScreen(); });
    window.addEventListener('pagehide', report);

    function report() {
      // Вкладку могут закрыть посреди воспроизведения: текущий отрезок тоже входит в отчёт.
      const seconds = watched + (lastTs !== null ? (Date.now() - lastTs) / 1000 : 0);
      if (seconds <= 0) return;
      // sendBeacon не отменяется при выгрузке страницы, в отличие от обычного fetch/XHR.
      navigator.sendBeacon('/watch_progress',
        JSON.stringify({ token: TOKEN_FROM_URL, seconds: Math.round(seconds * 10) / 10 }));
    }

    function showEndScreen() {
      document.getElementById('endscreen').hidden = false;
    }
  </script>
</body>
</html>"""


@app.get("/watch")
def watch():
    """Страница HTML5-плеера: ?id=<link_token>. Настоящий id компании в URL и на странице не появляется."""
    token = (request.args.get("id") or "").strip()
    if not token:
        return _error(400, "id is required")
    with get_db().cursor() as cur:
        cur.execute(
            """
            SELECT c.id, c.company_name, v.video_url
            FROM companies c
            JOIN videos v ON v.company_name = c.company_name
            WHERE c.link_token = %s
            """,
            (token,),
        )
        row = cur.fetchone()
    if row is None:
        # Одинаковый ответ и для неверного токена, и для компании без видео.
        return _error(404, "link invalid or unknown")
    return render_template_string(
        WATCH_PAGE,
        company_name=row["company_name"],
        video_url=row["video_url"],
        # .webm -> video/webm, .mp4 -> video/mp4: неверный type — и плеер ничего не покажет.
        mime_type=mimetypes.guess_type(row["video_url"])[0],
        token=token,
    )


@app.post("/watch_progress")
def watch_progress():
    """Время просмотра от страницы /watch: {"token": "<link_token>", "seconds": <float>}.

    video_opened хранит самый долгий просмотр: GREATEST не даёт короткому просмотру затереть
    длинный, и просмотры не суммируются."""
    # sendBeacon со строкой отправляет Content-Type text/plain, поэтому JSON разбирается независимо от типа.
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return _error(400, "JSON body is required")
    token = data.get("token")
    seconds = data.get("seconds")
    if not isinstance(token, str) or not token.strip():
        return _error(400, "token is required")
    # bool в Python — подкласс int; NaN и Infinity json.loads пропускает.
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not math.isfinite(seconds)
        or seconds < 0
    ):
        return _error(400, "seconds must be a finite non-negative number")
    # Порог проверяется здесь, а не только в браузере: клиенту доверять нельзя.
    if seconds <= MIN_VIEW_SECONDS or seconds > MAX_VIEW_SECONDS:
        return jsonify({"stored": False})
    with get_db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            UPDATE companies
            SET video_opened = GREATEST(video_opened, %s), updated_at = NOW()
            WHERE link_token = %s
            """,
            (seconds, token.strip()),
        )
        if cur.rowcount == 0:
            return _error(404, "link invalid or unknown")
    return jsonify({"stored": True})


def main():
    init_storage()
    host = os.environ.get("FLASK_HOST", "0.0.0.0")
    port = int(os.environ.get("FLASK_PORT", "8000"))
    app.run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    main()
