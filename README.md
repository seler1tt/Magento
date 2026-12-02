# Веб-сервис видео в Docker

Три контейнера под управлением Docker Compose:

- `web` — Apache + mod_wsgi, внутри Flask-приложение `web_service.py` (Python 3.9);
- `worker` — `worker.py`: zoom-обработка загруженных видео через ffmpeg (тот же образ, что и `web`);
- `db` — PostgreSQL 16.

Apache и PostgreSQL работают только внутри контейнеров: на саму машину их ставить не нужно, достаточно Docker.

| Файл | Назначение |
|---|---|
| `Dockerfile` | образ `web` и `worker`: Apache, mod_wsgi, собранный под Python образа, ffmpeg, зависимости |
| `docker-compose.yml` | сервисы `web`, `worker` и `db`, тома `db_data` и `uploads`, healthcheck базы |
| `worker.py` | фоновая zoom-обработка: берёт видео со статусом `pending`, пишет результат в PostgreSQL |
| `apply_zoom.py` | рендер zoom по sidecar `<видео>.zoom.json` через ffmpeg `zoompan` |
| `schema.sql` | таблица `companies` (импорт из CSV и обогащение Impressum) |
| `impressum.py` | извлечение текста Impressum, обрезка под бюджет токенов, клиент DeepSeek |
| `enrich_companies.py` | обогащение компаний: поиск Impressum, извлечение реквизитов, запись в PostgreSQL |
| `companies.csv` | образец CSV для импорта компаний |
| `web_service.wsgi` | точка входа mod_wsgi |
| `apache.conf` | VirtualHost: WSGI-приложение и раздача `/media/` из `uploads/` через Alias |
| `.env.example` | образец настроек подключения к базе |

## Подготовка (Windows)

1. Установите [Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/) с бэкендом WSL 2
   (установщик сам предложит включить WSL 2; после установки может потребоваться перезагрузка).
2. Запустите Docker Desktop и проверьте в PowerShell:

   ```powershell
   docker compose version
   ```

## Запуск

Из папки проекта:

```powershell
Copy-Item .env.example .env   # в Linux/macOS: cp .env.example .env
# при желании поменяйте DB_PASSWORD в .env
docker compose up --build
```

Сервис доступен на `http://127.0.0.1:8000`. Контейнер `web` стартует только после того, как `db` пройдёт
healthcheck, а при старте приложение ещё и само дожидается подключения к базе.

Запуск в фоне: `docker compose up --build -d`; логи: `docker compose logs -f web`; остановка: `docker compose down`.

## Проверка

```powershell
# UploadVideo
curl.exe -F "company_name=Muster GmbH" -F "file=@video/Muster GmbH.webm" http://127.0.0.1:8000/upload
# GetVideoURL
curl.exe "http://127.0.0.1:8000/get_video_url?company_name=Muster%20GmbH"
# список записей
curl.exe http://127.0.0.1:8000/videos
# изнутри контейнера
docker compose exec web curl http://localhost/videos
```

Возвращённый `video_url` (`http://127.0.0.1:8000/media/Muster_GmbH.webm`) открывается и воспроизводится в браузере.

## Компании: импорт CSV и обогащение Impressum

Таблица `companies` создаётся при старте сервиса из `schema.sql` (идемпотентно, вместе с таблицей `videos`).
CSV — UTF-8, разделитель `;`, квалификатор `"`. Обязательны `Company Name` (уникальный ключ) и `Web`;
остальные столбцы сохраняются как переданы. Повторный импорт идемпотентен и не затирает результаты
обогащения: обновляются только столбцы из CSV.

| Метод | Путь | Назначение |
|---|---|---|
| GET | `/upload_companies` | форма загрузки CSV |
| POST | `/upload_companies` | импорт/upsert CSV, ответ `{"imported": N, "updated": M, "total_rows": K}` |
| GET | `/companies` | все компании в JSON (необязательно `?status=N`) |
| GET | `/companies/<company_name>` | одна компания, 404 если не найдена |

```powershell
# в браузере: http://127.0.0.1:8000/upload_companies
curl.exe -F "file=@companies.csv" http://127.0.0.1:8000/upload_companies
curl.exe http://127.0.0.1:8000/companies
curl.exe "http://127.0.0.1:8000/companies/ACME%20GmbH"
curl.exe "http://127.0.0.1:8000/companies?status=0"
```

Статусы (`companies.status`):

| Значение | Имя | Смысл |
|---|---|---|
| NULL | — | импортировано, ещё не обработано |
| 0 | OK | Impressum разобран и адрес полный |
| 1 | NO_IMPRESSUM_LINK_FOUND | на домашней странице нет ссылки Impressum/Imprint |
| 2 | PARSING_FAILED | Impressum разобран, но поля не обнаружены |
| 3 | ADDRESS_INCOMPLETE | поля есть, но postcode/city/street/house_no заполнены не все |
| 4 | ERROR | недоступность, HTTP 4xx/5xx, ошибка DeepSeek API |
| 5 | NO_WEBSITE | столбец `web` пуст |

Ключ DeepSeek задаётся в `.env` (`DEEPSEEK_API_KEY`), compose передаёт его контейнеру `web`; модель —
необязательная переменная `DEEPSEEK_MODEL` (по умолчанию `deepseek-chat`). Ключ в git не попадает.
Адрес API по умолчанию — `https://api.deepseek.com/chat/completions`; для отладки его можно
переопределить через `DEEPSEEK_API_URL` (совместимый OpenAI-эндпоинт, путь `.../chat/completions`).

Обогащение — отдельная программа, веб-сервер ей не нужен: только доступ к PostgreSQL (те же `DB_*`, что
у сервиса) и `DEEPSEEK_API_KEY`. Порт базы опубликован на хост именно для этого, поэтому скрипт
запускается с хоста, как и требует задание:

```powershell
python enrich_companies.py
python enrich_companies.py --company "ACME GmbH"
python enrich_companies.py --limit 10
python enrich_companies.py --status 0
```

Все параметры подключения берутся из окружения: `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`,
`DB_PASSWORD`, `DEEPSEEK_API_KEY`. Задайте их в `.env` (см. `.env.example`). Пример для хоста:
`DB_HOST=127.0.0.1`, `DB_PORT=5432`. Порт, на котором compose публикует базу, задаётся через
`DB_HOST_PORT` в `.env` (по умолчанию `5432`).

Тот же скрипт можно запустить внутри compose-сети, тогда `DB_HOST=db`, `DB_PORT=5432` уже
приходят из compose и менять ничего не нужно:

```powershell
docker compose run --rm web python enrich_companies.py
```

По умолчанию обрабатываются ещё не OK строки (`status IS NULL OR status <> 0`) в порядке `id`.
Для каждой компании скрипт нормализует URL, проверяет `robots.txt` хоста (одна загрузка на домен за
прогон; если обход запрещён — статус `4 ERROR`, данные строки не трогаются), ищет ссылку
Impressum/Imprint, извлекает видимый текст, обрезает его до юридически значимого блока (якоря
головы и хвоста, бюджет `MAX_TEXT_CHARS`), отправляет в DeepSeek в JSON-режиме и записывает реквизиты
и `raw_json`. В лог выводятся размер текста и оценка токенов до/после обрезки.

## Zoom-обработка в сервисе

`/upload` принимает необязательное поле `zoom` — sidecar с zoom-событиями (`UploadVideo` из `video_client.py`
отправляет его сам, если рядом с видео лежит `<имя>.zoom.json`):

```powershell
curl.exe -F "company_name=Muster GmbH" -F "file=@video/Muster GmbH.webm" -F "zoom=@video/Muster GmbH.zoom.json" http://127.0.0.1:8000/upload
```

Sidecar сохраняется рядом с видео в томе `uploads`. Каждая загрузка получает статус `pending`; контейнер `worker`
забирает такие записи, запускает `apply_zoom.py` и сохраняет в таблице `videos`:

| Колонка | Значение |
|---|---|
| `processing_status` | `pending` → `processing` → `done`, `skipped` (загружено без sidecar) или `failed` |
| `processed_video_url` | URL обработанного видео: `http://127.0.0.1:8000/media/processed/Muster_GmbH.webm` |
| `processing_error` | текст ошибки при `failed` |

Статус и URL результата видны в `curl.exe http://127.0.0.1:8000/videos`, лог обработки — `docker compose logs -f worker`.
Повторная загрузка видео снова ставит его в очередь. Колонки добавляются к уже существующей таблице при старте сервиса.

## Сохранность данных

База лежит в именованном томе `db_data`, загруженные видео — в томе `uploads`. После
`docker compose down` и повторного `docker compose up` записи и файлы остаются на месте.
Удалить всё вместе с данными: `docker compose down -v`.

## Рекордер

Рекордер запускается на хосте (Python 3.9+):

```powershell
pip install -r requirements.txt
python -m playwright install chromium
python capture_video.py --server http://127.0.0.1:8000
```

`mod-wsgi` в `requirements.txt` помечен `sys_platform == "linux"`: он собирается только в контейнере,
а на Windows pip его пропускает.

### Zoom во время записи

- **F5** в окне браузера переключает zoom: первое нажатие — начало zoom-in в точке, где сейчас мышь, второе —
  начало zoom-out. Страница при этом не перезагружается. Цветное кольцо показывает переключение:
  зелёное — zoom-in, синее — zoom-out.
- **`window.__zoomAt(x, y)`** делает то же переключение из сценария. Сценарий `qscript.py` сам показывает zoom
  на первом результате поиска перед кликом; `python capture_video.py --no-auto-zoom` отключает это, и тогда
  zoom-события записываются только по F5.
- Если было хотя бы одно событие, рядом с видео пишется sidecar `video/<имя>.zoom.json`:

  ```json
  {
    "viewport": {"width": 1280, "height": 720},
    "fps": 25,
    "zoom_factor": 2.0,
    "ramp_sec": 0.5,
    "events": [
      {"t": 3.0, "x": 640, "y": 360, "type": "in"},
      {"t": 8.0, "x": 640, "y": 360, "type": "out"}
    ]
  }
  ```

  `t` — секунды от начала видео, `x`/`y` — пиксели viewport (видео записывается в размере viewport, поэтому они
  совпадают с пикселями видео).

### Zoom локально: apply_zoom.py

```powershell
python apply_zoom.py --video "video/Muster GmbH.webm"            # -> video/Muster GmbH_zoomed.webm
python apply_zoom.py --video "video/Muster GmbH.webm" --dry-run  # только напечатать команду ffmpeg
python apply_zoom.py --video "video/Muster GmbH.webm" --ffmpeg C:\ffmpeg\bin\ffmpeg.exe
```

Каждый `in` в паре со следующим `out`: плавный zoom-in (`ramp_sec`), удержание до `out`, плавный zoom-out.
`in` без `out` держит zoom до конца видео. Кадр центрируется на точке мыши и не выходит за границы видео.
Без sidecar или без событий видео копируется без изменений. Результат — VP9 `.webm` в исходном разрешении.

## Тесты

```powershell
pip install -r requirements.txt
python -m pytest
```

Интеграционные тесты (`tests/test_docker_integration.py`: ffmpeg в образах `web` и `worker`, zoom-обработка
загруженного видео) запускаются при поднятом `docker compose up` и пропускаются без адреса сервиса:

```powershell
$env:ZOOM_SERVICE_URL = "http://127.0.0.1:8000"; python -m pytest tests/test_docker_integration.py
```

## Браузерный агент: корзина Magento и скриншот оформления заказа

`magento_cart_agent.py` читает `urls.txt` (один URL на строку, пустые строки и строки с `#` игнорируются,
«голый» домен получает `https://`) и для каждого URL запускает собственный Chromium через Playwright с
портом удалённой отладки. Browser-Use 1.0.6 подключается к этому же браузеру по CDP, агент (DeepSeek)
сам определяет платформу и страницу, закрывает оверлеи, добавляет товар в корзину, проверяет её
инструментом `verify_magento_cart` и доходит до формы адреса доставки, не заполняя её. Нужен Python 3.11+.

```powershell
pip install -r requirements.txt
python -m playwright install chromium   # либо используйте установленный браузер: --channel chrome|msedge
Copy-Item .env.example .env             # задайте DEEPSEEK_API_KEY
python magento_cart_agent.py --urls urls.txt
python magento_cart_agent.py --urls urls.txt --channel chrome --stop-on-success
```

Ключ DeepSeek читается из `DEEPSEEK_API_KEY` (окружение или `.env`), в git не попадает. Модель по умолчанию —
`deepseek:deepseek-flash`.

Для отладки можно использовать OpenRouter: ключ `OPENROUTER_API_KEY` (окружение или `.env`), запрос идёт на
`https://openrouter.ai/api/v1`, а `DEEPSEEK_API_URL` на него не влияет. Имя модели задаётся через `--model`:

```powershell
python magento_cart_agent.py --urls urls.txt --llm openrouter --model deepseek/deepseek-chat
```

При `--llm auto` используется DeepSeek, если задан `DEEPSEEK_API_KEY` (или `--api-key`); иначе — OpenRouter,
если задан `OPENROUTER_API_KEY`.

| Флаг | Назначение |
|---|---|
| `--urls` | файл с URL (по умолчанию `urls.txt`) |
| `--llm`, `--model`, `--api-key` | провайдер `auto\|deepseek\|openrouter\|openai\|anthropic\|google`, модель и ключ |
| `--cdp-port` | порт удалённой отладки (по умолчанию `9222`) |
| `--profile-dir` | профиль браузера; без него используется временный каталог, который удаляется после прогона |
| `--channel`, `--executable-path` | установленный Chrome/Edge вместо Chromium Playwright |
| `--headless`, `--proxy`, `--user-agent`, `--cookies`, `--stealth-js` | параметры браузера |
| `--max-steps`, `--timeout` | бюджет агента на один URL |
| `--stop-on-success` | остановиться после первой подтверждённой корзины (по умолчанию обрабатываются все URL) |
| `--screenshot-dir`, `--output` | папка скриншотов (`checkout_screenshots/`) и JSON с результатами (`results.json`) |
| `--env-file` | путь к `.env` |

Важнейшие флаги дублируются переменными `MAGENTO_*` (см. `.env.example`).

После каждого прогона агента скрипт сам заново читает `mage-cache-storage` (только со страниц хоста текущего
URL) и не доверяет самодокладу агента. Для каждого URL в `results.json` записываются `url`, `platform`,
`cloudflare`, `status`, `agent_success`, `error`, `final_result`, `cart` и `screenshot`. Статусы: `cart_ok`,
`blocked_cloudflare`, `platform_mismatch` (не Magento: отсутствие `mage-cache-storage` не считается неудачей
корзины), `cart_not_confirmed`, `error`. Скриншот формы оформления делает скрипт и сохраняет его в
`checkout_screenshots/<NN>_<domain>.png`.
