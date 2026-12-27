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
| `schema.sql` | таблица `companies` (импорт из CSV и обогащение Impressum; `link_token`, `video_opened`), таблицы `pipeline_state` и `pipeline_runs` |
| `run_pipeline.py` | оркестратор: проводит компании через `enrich → record → link`, пишет `pipeline_report.json` |
| `pipeline.py` | модель этапов: гейты, план, переходы состояний, отчёт |
| `make_video_links.py` | генерация, сохранение и вывод ссылок `/watch?id=<token>` на видео компаний |
| `impressum.py` | извлечение текста Impressum, обрезка под бюджет токенов, клиент DeepSeek |
| `enrich_companies.py` | обогащение компаний: поиск Impressum, извлечение реквизитов, запись в PostgreSQL |
| `companies.csv` | образец CSV для импорта компаний |
| `web_service.wsgi` | точка входа mod_wsgi |
| `apache.conf` | VirtualHost: WSGI-приложение и раздача `/media/` из `uploads/` через Alias |
| `.env.example` | образец настроек: подключение к базе, `VIDEO_LINK_SECRET`, `VIDEO_BASE_URL` и др. |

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
запускается с хоста:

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
## Запись ввода адреса на оформлении заказа

`capture_address_video.py` берёт компании, у которых ещё нет видео, при необходимости дополняет
адрес из Impressum, проходит путь «сайт → товар → корзина → форма адреса»,
включает запись ровно в момент появления формы адреса, вводит страну, индекс, город и улицу
с расширением QWFV и загружает видео через `POST /upload`.

### Установка расширения QWFV

Распакуйте расширение в папку, где лежит `manifest.json` (папка `extensions/` в git не попадает):

```powershell
Invoke-WebRequest -Uri https://download.qaddress.com/test/qwfv-integration-chrome-extension-1.0.0.zip -OutFile qwfv.zip
Expand-Archive -Path qwfv.zip -DestinationPath extensions\qwfv-integration-chrome-extension-1.0.0
Test-Path extensions\qwfv-integration-chrome-extension-1.0.0\manifest.json
```

Расширение должно работать в том же браузере, который проходит оформление заказа. Chromium
загружает распакованные расширения только в persistent-контексте (`launch_persistent_context`)
и только в headed-режиме; инструмент запускает bundled Chromium Playwright с флагами
`--disable-extensions-except` и `--load-extension`. Каталог `.chrome-profile` — это профиль
Chromium: в нём живёт расширение и cookies. Профиль переиспользуется между запусками;
удалите его (`Remove-Item -Recurse .chrome-profile`) для чистого состояния.

### Запуск

Стек `docker compose up` должен быть поднят (нужны PostgreSQL и `POST /upload` на `:8000`).

```powershell
pip install -r requirements.txt
python -m playwright install chromium
python capture_address_video.py --company "Muster-GmbH"
python capture_address_video.py --limit 3
```

Для выбранной компании инструмент:

1. Проверяет `postcode`, `city`, `street`, `house_no`. Если чего-то нет — запускает извлечение
   Impressum (`enrich_companies.process_company`) и записывает недостающие поля.
   Непустые значения не перезаписываются. Если адрес всё равно неполный — `status = 3`
   (`ADDRESS_INCOMPLETE`), компания пропускается.
2. Открывает сайт компании, закрывает cookie-баннеры, добавляет товар в корзину и нажимает
   «Zur Kasse» / «Proceed to Checkout» (детерминированные селекторы Magento).
3. Ждёт видимую форму адреса, прокручивает её в вид и только тогда вызывает
   `page.screencast.show_actions(cursor="pointer", duration=600)` и
   `page.screencast.start(path=...)` — видео начинается с формы адреса.
4. Вводит адрес в порядке:
   - страна `Deutschland` (значение проверяется до ввода адреса);
   - клик по полю индекса и ввод `postcode`;
   - ожидание автозаполнения города (опросы примерно раз в 100 мс);
   - если город не заполнился — ввод по буквам с паузой 500–700 мс после каждой буквы,
     проверка списка подсказок и выбор мышью; иначе город пропускается;
   - улица по буквам с такой же паузой и выбором подсказки мышью;
   - номер дома дописывается через пробел (`Main Street 12`) или в отдельное поле.
   Заказ не отправляется, e-mail/имя/телефон не заполняются.
5. Останавливает запись, загружает видео через `video_client.UploadVideo`, обновляет
   `companies` (адрес, `status`, `updated_at = NOW()`) и пишет строку в результаты.

### Универсальное определение полей адреса

Поля ищутся не по одному жёсткому селектору, а по смыслу элемента: `autocomplete`, `name`,
`id`, `label`, `placeholder` и тип. Кандидаты с `type=email/password/search` и словами
`email`, `mail`, `username`, `login`, `phone`, `telefon`, `vorname`, `region` и т.п.
отбрасываются, поэтому адрес не попадёт в поле e-mail, даже если оно видимо и стоит выше
формы. Предпочтение отдаётся полю из той же формы, что индекс, город и улица; видимые поля
важнее скрытых (например, `custom_attributes[tig_street]` вместо скрытого `street[0]`).
Найденные элементы запоминаются стабильным селектором вида `#form [name="..."]`, который
переживает перерисовку формы Magento при смене страны. Перед каждым вводом фокус
принудительно ставится в выбранное поле. Поля адреса перед началом сценария очищаются:
Magento сохраняет введённый адрес в `localStorage` (`checkout-data`) и восстанавливает его
при следующем заходе — иначе город уже заполнен, автозаполнение после индекса не
детектируется, а QWFV не показывает подсказки.

### Результаты

По умолчанию пишется `address_results.json`; после каждой компании файл перезаписывается.
Ниже — реальный результат демонстрационного прогона: у компании были пусты поля адреса,
поэтому сработал Impressum-фолбэк.

```json
[
  {
    "company_name": "Muster-GmbH",
    "status": "ok",
    "video_path": "video/address_Muster-GmbH.webm",
    "video_url": "http://127.0.0.1:8000/media/Muster-GmbH.webm",
    "address_source": "Impressum",
    "country": "Deutschland",
    "city_autofilled": false,
    "street_suggested": true,
    "error": null
  }
]
```

В полном `address_results.json` рядом с успешными записями остаются `status: "error"`:
не-Magento сайты (Shopware/Shopify), HTTP 403/Cloudflare и адреса, которые QWFV не может
подтвердить; `status: "address_incomplete"` — когда Impressum не дал полный адрес.

`status`: `ok` — видео записано и загружено; `address_incomplete` — адрес не удалось дополнить
(в БД `status = 3`); `error` — сбой пути корзина/чекаут, сценария, записи или загрузки
(в БД `status = 4`; для пустого `web` — `status = 5`). `address_source`: `DB` — адрес уже был
полным, `Impressum` — использовалось извлечение. `city_autofilled` — город заполнился
после ввода индекса; `street_suggested` — улица выбрана из подсказок.

| Флаг | Назначение |
|---|---|
| `--company` | обработать одну компанию |
| `--limit N` | не более N компаний |
| `--extension-dir` | распакованное расширение QWFV (по умолчанию `extensions/qwfv-integration-chrome-extension-1.0.0`) |
| `--profile-dir` | persistent-профиль Chromium (по умолчанию `.chrome-profile`) |
| `--server` | базовый URL сервиса для `POST /upload` (по умолчанию `http://127.0.0.1:8000`) |
| `--video-dir` | папка видео (по умолчанию `video`) |
| `--width`, `--height` | размер окна и записи (по умолчанию 1280×720) |
| `--stop-on-first` | остановиться после первой обработанной компании |
| `--output` | JSON с результатами (по умолчанию `address_results.json`) |
| `--suggestion-selectors` | селекторы списка подсказок через запятую |
| `--env-file` | путь к `.env` |

Те же настройки читаются из `QWFV_*` (см. `.env.example`), подключение к базе — из `DB_*`.
`DEEPSEEK_API_KEY` нужен только для Impressum-фолбэка; адрес API по умолчанию —
`https://api.deepseek.com/chat/completions`, его можно переопределить через `DEEPSEEK_API_URL`.

Сценарий адреса вынесен в `address_entry.py`: детектор подсказок ищет видимые
`.q-autocomplete-suggestion`, `[role="option"]`, `[role="listbox"] li` и сравнивает текст/атрибут
`val` с целевым значением без учёта регистра. Его тесты работают на локальном DOM:

```powershell
python -m pytest tests/test_address_entry.py tests/test_capture_address_video.py
```

## Ссылки на видео: страница плеера `/watch`

Видео компании открывается по ссылке `http://<host>/watch?id=<token>`. Настоящий последовательный `id`
компании в URL не попадает: `token = HMAC-SHA256(VIDEO_LINK_SECRET, str(id))` (hex). Токен не содержит
`id`, а без секрета нельзя вычислить токен соседнего `id` (простой `SHA256(id)` перебирается, поэтому
не используется). Сервер проверяет токен поиском в базе (`companies.link_token`).

### Настройка

В `.env` (см. `.env.example`):

| Переменная | Назначение |
|---|---|
| `VIDEO_LINK_SECRET` | **обязательно**, ключ HMAC — длинная случайная строка, в git не коммитится |
| `VIDEO_BASE_URL` | базовый URL ссылок, которые печатает `make_video_links.py` (например, `http://localhost:8000`) |

```powershell
python -c "import secrets; print(secrets.token_hex(32))"   # значение для VIDEO_LINK_SECRET
```

Compose передаёт обе переменные контейнеру `web`; без `VIDEO_LINK_SECRET` `docker compose up` не стартует.
Колонки `link_token` (`TEXT UNIQUE`, `NULL` — ссылки ещё нет) и `video_opened` (`INTEGER`, по умолчанию `0`)
добавляются в `companies` при старте сервиса из `schema.sql` (идемпотентно).

### Генерация ссылок

```powershell
python make_video_links.py                                  # все компании с видео и без токена
python make_video_links.py --company "ACME GmbH"
python make_video_links.py --base-url http://localhost:8000
python make_video_links.py --force                          # пересоздать все токены
# внутри compose-сети:
docker compose exec web python make_video_links.py
```

Для каждой компании, у которой есть видео (`JOIN videos`) и ещё нет `link_token` (с `--force` — для
всех), скрипт вычисляет токен, сохраняет его в `companies.link_token` и печатает
`<base-url>/watch?id=<token>`. `--base-url` по умолчанию берётся из `VIDEO_BASE_URL`. Повторный запуск
идемпотентен: компании с токеном пропускаются. Смена `VIDEO_LINK_SECRET` делает все старые ссылки
недействительными — после неё запустите `python make_video_links.py --force`.

### Эндпоинты

| Метод | Путь | Ответ |
|---|---|---|
| GET | `/watch?id=<token>` | HTML-страница с `<video controls>` этой компании; нет `id` — `400`; неизвестный токен — `404` |
| POST | `/watch_progress` | JSON `{"token": "<link_token>", "seconds": <float>}`; неизвестный токен — `404` |

Страница плеера — нативный `<video>` (без сторонних плееров и фреймворков), `src` — `videos.video_url`
компании, `type` определяется по расширению (`.webm` → `video/webm`, `.mp4` → `video/mp4`). Видео отдаёт
Apache через `Alias /media/` (поддерживает Range-запросы, перемотка работает). Ответ `404` одинаков для
неверного токена и для компании без видео.

**Учёт просмотра.** Небольшой скрипт на vanilla JS считает только реальное время воспроизведения:
таймер идёт с `play`/`playing` и останавливается на `pause`, `seeking`, `waiting` и `ended`. Время
отправляется через `navigator.sendBeacon` в `/watch_progress` по окончании видео и при закрытии
вкладки (`pagehide`), в том числе посреди воспроизведения. Сервер засчитывает только просмотры
длиннее 5 секунд (значения больше суток игнорируются) и хранит в `companies.video_opened`
самый долгий просмотр: `GREATEST(video_opened, seconds)` — короткий просмотр не затирает длинный,
просмотры не суммируются.

**Финальный экран.** По окончании видео под плеером появляется ссылка «Try our Demo Shop» на
`https://demo.magento.qaddress.com` (без автоперехода).

```powershell
curl.exe -i "http://127.0.0.1:8000/watch"                    # 400
curl.exe -i "http://127.0.0.1:8000/watch?id=wrong"           # 404
curl.exe -i "http://127.0.0.1:8000/watch?id=<token>"         # 200, HTML с <video controls>
curl.exe http://127.0.0.1:8000/companies                    # video_opened у каждой компании
```

## Весь путь одной командой: `run_pipeline.py`

`run_pipeline.py` проводит каждую компанию из PostgreSQL через три этапа и выдаёт готовую ссылку `/watch?id=…`:

| Этап | Инструмент | Нужен, если | Успех (проверяется по базе) |
|---|---|---|---|
| `enrich` | `enrich_companies.py` | адрес неполный или `companies.status` не `0` | адрес полный или `status = 0` |
| `record` | `capture_address_video.py` | нет строки в `videos` | есть `videos.video_url` |
| `link` | `make_video_links.py` | видео есть, `link_token` пуст | `link_token` заполнен |

Инструменты запускаются как есть, с `--company`. Код возврата `0` успехом не считается: после каждого
этапа строка компании перечитывается из базы. Компания, у которой уже есть видео и ссылка, пропускается целиком.

`enrich_companies.py` хранит найденный адрес в `postal_address` и `raw_json`. Пустые колонки
`postcode/city/street/house_no` заполняет `capture_address_video.py` на этапе `record`.

### Запуск пайплайна

Нужны запущенный `docker compose up --build` (таблицы `pipeline_state` и `pipeline_runs` создаются при старте
сервиса из `schema.sql`), расширение QWFV и заполненный `.env`: `DB_*`, `DEEPSEEK_API_KEY`,
`VIDEO_LINK_SECRET`, `VIDEO_BASE_URL`. Скрипт запускается на хосте: этапу `record` нужен браузер с окном.

```powershell
python run_pipeline.py --dry-run                 # только показать план: без записи в базу, браузера и DeepSeek
python run_pipeline.py                           # все компании
python run_pipeline.py --company "ACME GmbH"
python run_pipeline.py --limit 5 --workers 3
python run_pipeline.py --from-stage record       # без enrich
```

| Флаг | Назначение | `.env` |
|---|---|---|
| `--company` | одна компания | |
| `--limit N` | не более N компаний | |
| `--stages` | какие этапы выполнять, через запятую | `PIPELINE_STAGES` |
| `--from-stage` | убрать этапы до указанного | |
| `--force` | выполнить все этапы выбранных компаний заново | |
| `--force-stage` | выполнить заново только указанный этап | |
| `--retries N` | повторы временного сбоя (по умолчанию 1), паузы 2 с, 4 с, … | `PIPELINE_RETRIES` |
| `--stop-on-first` | остановить запуск после первого сбоя | `PIPELINE_STOP_ON_FIRST` |
| `--workers N` | параллельные `enrich`; `record` и `link` всегда идут по одному | `PIPELINE_WORKERS` |
| `--dry-run` | показать план и записать его в отчёт | |
| `--output` | файл отчёта (по умолчанию `pipeline_report.json`) | `PIPELINE_OUTPUT` |
| `--env-file` | путь к `.env` | `PIPELINE_ENV_FILE` (только из окружения) |

### Состояния, повторы и возобновление

Состояние каждого этапа хранится в `pipeline_state`: `pending → running → done | failed | skipped`.
`companies.status` по-прежнему описывает только результат обогащения.

- `done` и `skipped` не выполняются снова. После Ctrl-C или сбоя повторный запуск продолжает с незавершённых этапов.
- `failed` повторяется при следующем запуске. Внутри одного запуска повторяются только временные сбои
  (`companies.status = 4`).
- После сбоя следующие этапы компании получают `skipped` с `detail.reason = "blocked"`, а пакет переходит
  к следующей компании. Это тоже завершённое состояние: когда причина сбоя устранена, запустите
  `python run_pipeline.py --company "ACME GmbH" --force`.
- `--force-stage` возвращает зависимые этапы в `pending`, если результат этапа изменился: их выполнит следующий запуск.
- `capture_address_video.py` не перезаписывает готовое видео, поэтому `record` с `--force` для такой компании
  получает `skipped`.

### Отчёт

`pipeline_report.json` записывается в конце каждого запуска, в том числе прерванного и `--dry-run`:

```json
{
  "run_id": 7,
  "status": "completed",
  "total": 2,
  "summary": {
    "enrich": {"done": 0, "skipped": 1, "failed": 1, "blocked": 0},
    "record": {"done": 1, "skipped": 0, "failed": 0, "blocked": 1},
    "link": {"done": 1, "skipped": 0, "failed": 0, "blocked": 1}
  },
  "companies": [
    {
      "company_name": "ACME GmbH",
      "stages": {"enrich": "skipped", "record": "done", "link": "done"},
      "video_url": "http://localhost:8000/media/ACME_GmbH.webm",
      "watch_url": "http://localhost:8000/watch?id=6f9c2f1a3b…"
    },
    {
      "company_name": "Broken GmbH",
      "stages": {"enrich": "failed", "record": "blocked", "link": "blocked"},
      "error": "transport/API error"
    }
  ]
}
```

| Значение | Смысл |
|---|---|
| `done` | этап выполнен (в этом или в одном из прошлых запусков) |
| `skipped` | этап не нужен: результат уже есть либо у компании нет сайта (`companies.status = 5`) |
| `failed` | этап не удался, причина — в `error` |
| `blocked` | этап не запускался из-за сбоя предыдущего; сам сбоем не считается |
| `pending` | этап ещё не выполнялся; в `--dry-run` — будет выполнен |

`status` запуска: `completed`, `aborted` (Ctrl-C или `--stop-on-first`) или `dry-run`. Тот же `summary` хранится
в `pipeline_runs.summary`. По ходу работы в консоль выводится строка `компания / этап / состояние`.
Подробная причина сбоя `record` — в логе `capture_address_video.py` выше этой строки.
