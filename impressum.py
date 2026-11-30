"""Работа со страницей Impressum: извлечение видимого текста, поиск ссылки,
обрезка текста под бюджет токенов и вызов DeepSeek для структурированного извлечения.

Модуль вынесен отдельно от enrich_companies.py, чтобы чистые функции можно было тестировать
без базы данных и сети.
"""
import json
import os
import re
import time
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# Бюджет входного текста: ~2000 токенов по эвристике tokens ≈ len(text) // 4.
MAX_TEXT_CHARS = 1000
# Сколько символов оставить после последнего юридического сигнала; HEAD_MARGIN — запас
# перед первым данным, когда заголовок раздела на странице не найден.
HEAD_MARGIN = 200
TAIL_MARGIN = 400

# Теги, которые не несут видимого текста или являются навигацией/обвязкой страницы.
REMOVE_TAGS = ("script", "style", "noscript", "svg", "nav", "header", "footer", "form")

# Строки-«шаблоны»: cookie-баннеры, меню, футерные ссылки и т.п.
BOILERPLATE_PATTERNS = (
    re.compile(r"cookie|einwilligung|zustimm|akzeptier", re.IGNORECASE),
    re.compile(r"^datenschutz(erklärung)?$", re.IGNORECASE),
    re.compile(r"\bagb\b|allgemeine geschäftsbedingungen", re.IGNORECASE),
    re.compile(r"©|\(c\)\s*\d{4}|copyright", re.IGNORECASE),
    re.compile(r"^men[üu]$", re.IGNORECASE),
    re.compile(
        r"^(deutsch|englisch|english|französisch|francais|français|italienisch|spanisch)$",
        re.IGNORECASE,
    ),
    # Пункт меню вида «Impressum | Datenschutz» или «Impressum » Kontakt».
    re.compile(r"^(impressum|imprint)\s*[|•·»/]\s*", re.IGNORECASE),
)

# Заголовки, открывающие юридический раздел. Сильные стоят в самом разделе и потому надёжнее:
# «Impressum» встречается ещё в меню и в <title> страницы, поэтому оно — только запасной вариант
# и только как целая строка (а не подстрока заголовка вкладки).
HEAD_STRONG_RE = re.compile(
    r"^(?:anbieterkennzeichnung|anbieter|diensteanbieter)\b", re.IGNORECASE
)
# «Angaben gemäß § 5 TMG/DDG» может стоять не с начала строки («LEGAL DISCLOSURE • ANGABEN ...»);
# в верхнем регистре ß передаётся как SS, поэтому учитываются оба написания.
HEAD_LEGAL_RE = re.compile(r"angaben\s+(?:gem(?:äß|äss|ass)|nach)\.?\s*§\s*5", re.IGNORECASE)
HEAD_WEAK_RE = re.compile(r"^(?:impressum|imprint)$", re.IGNORECASE)
# Заголовок — короткая строка; длинный абзац с теми же словами заголовком не считается.
HEAD_LINE_MAX = 120

# Конкретные юридически значимые данные. По последнему совпадению находится конец блока.
# Заметки вида «verantwortlich» встречаются и в тексте оговорок, поэтому они ищутся отдельно
# и только в начале строки — как рубрика, а не как слово внутри абзаца.
DATA_RE = re.compile(
    r"""
      (?:\+49|0049)[\d\s/()\-.]{5,}
    | DE[\s-]?\d{3}[\s-]?\d{3}[\s-]?\d{3}
    | [\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+
    | HR[AB]\s?\d+
    | Registergericht
    | Amtsgericht
    | \b\d{5}\s+[A-ZÄÖÜ][a-zäöüß.\-]+
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Рубрики ответственности: учитываются только когда стоят отдельной строкой.
RESP_LINE_RE = re.compile(
    r"^(?:verantwortlich(?:e[r]?|en)?|vertreten\s+durch|geschäftsführer|geschaeftsfuehrer"
    r"|inhaltlich\s+verantwortlich(?:e[r]?)?|vorstand)\b",
    re.IGNORECASE,
)


def _heading_kind(line):
    """«strong», «weak» или None: тип заголовка юридического раздела в строке."""
    heading = line.strip(" :.")
    if not heading or len(heading) > HEAD_LINE_MAX:
        return None
    if HEAD_STRONG_RE.match(heading) or HEAD_LEGAL_RE.search(heading):
        return "strong"
    if HEAD_WEAK_RE.match(heading):
        return "weak"
    return None

# DeepSeek: API совместим с OpenAI. Адрес можно переопределить через DEEPSEEK_API_URL.
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
DEFAULT_MODEL = "deepseek-chat"
MAX_TOKENS = 1024
REQUEST_TIMEOUT_S = 60
MAX_RETRIES = 3
RETRY_DELAY_S = 1.0

# Промпт отправляется модели дословно; требование JSON-режима — слово «json» и схема в промпте.
SYSTEM_PROMPT = """\
You extract legally required company information ("Impressum" / "Imprint") from
German-language website text.
Return ONLY a valid JSON object (no markdown fences, no commentary) that parses
with json.loads. The JSON must have exactly these keys:
{
  "company_name": "<string or null>",
  "postal_address": {
    "street": "<string or null>",
    "house_no": "<string or null>",
    "postcode": "<string or null>",
    "city": "<string or null>",
    "country": "<string or null>"
  },
  "handelsregister": "<string or null>",
  "vat_number": "<string or null>",
  "phone": "<string or null>",
  "email": "<string or null>",
  "responsible_person": "<string or null>"
}
Rules:
- Extract ONLY information actually present in the text; use null when absent.
- Do not invent or guess values.
- phone: keep the international format when possible (e.g. +49 ...).
- vat_number: German VAT ids look like DE followed by 9 digits.
- email: lowercase.
- responsible_person: the named person or role legally responsible for the
  content (e.g. Geschaeftsfuehrer, Vorstand, "inhaltlich verantwortlich").
- Output valid JSON only.
"""


class EmptyResponseError(Exception):
    """DeepSeek вернул пустой или неразбираемый JSON даже после повторов."""


def estimate_tokens(text):
    """Грубая оценка числа токенов для логирования эффекта оптимизации."""
    return len(text) // 4


def normalize_url(web):
    """Нормализует URL компании: пусто → None, нет схемы → https://."""
    if not web or not web.strip():
        return None
    web = web.strip()
    if web.startswith("//"):
        return "https:" + web
    if not urlparse(web).scheme:
        return "https://" + web
    return web


def find_impressum_url(html, base_url):
    """Ищет ссылку на Impressum/Imprint: сначала по видимому тексту, затем по href.

    Возвращает абсолютный URL или None.
    """
    soup = BeautifulSoup(html or "", "lxml")
    fallback = None
    for a in soup.find_all("a"):
        href = (a.get("href") or "").strip()
        if not href:
            continue
        url = urljoin(base_url, href)
        if not url.lower().startswith(("http://", "https://")):
            continue
        text = a.get_text(" ", strip=True).lower()
        if text in ("impressum", "imprint"):
            return url
        if fallback is None and ("impressum" in href.lower() or "imprint" in href.lower()):
            fallback = url
    return fallback


def visible_text(html):
    """Видимый текст страницы без скриптов, стилей и навигационной обвязки.

    Строки сохраняются (по ним работает удаление шаблонных строк), пробелы внутри строки
    нормализуются.
    """
    soup = BeautifulSoup(html or "", "lxml")
    for tag in soup.find_all(REMOVE_TAGS):
        tag.decompose()
    lines = []
    for line in soup.get_text("\n").splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def strip_boilerplate(text):
    """Убирает строки, которые не могут быть юридическими данными (шаг 1 стратегии)."""
    kept = []
    for line in text.splitlines():
        if any(pattern.search(line) for pattern in BOILERPLATE_PATTERNS):
            continue
        kept.append(line)
    return "\n".join(kept)


def head_tail_window(text, max_chars):
    """Крайняя мера: первые N + последние N символов (юридическая информация редко в середине)."""
    if len(text) <= max_chars:
        return text
    n = max((max_chars - 3) // 2, 1)
    return text[:n] + "\n…\n" + text[-n:]


def _lines_with_offsets(text):
    """Непустые строки текста вместе с их смещением в тексте."""
    lines = []
    offset = 0
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            lead = len(line) - len(line.lstrip())
            lines.append((offset + lead, stripped))
        offset += len(line) + 1
    return lines


def _head_anchor(lines, limit):
    """Смещение последнего заголовка раздела не позже limit; сильный заголовок приоритетнее слабого."""
    strong = weak = None
    for offset, line in lines:
        if offset > limit:
            break
        kind = _heading_kind(line)
        if kind == "strong":
            strong = offset
        elif kind == "weak":
            weak = offset
    return strong if strong is not None else weak


def _tail_end(lines, data_matches):
    """Конец юридически значимого блока: последнее данное или рубрика ответственности."""
    end = data_matches[-1].end() if data_matches else None
    for offset, line in lines:
        if RESP_LINE_RE.match(line.strip(" :.")):
            end = max(end or 0, offset + len(line))
    return end


def _key_lines(text, context=2):
    """Строки с данными, заголовки и рубрики плюс ближайшее окружение (если бюджет мал)."""
    lines = text.splitlines()
    keep = set()
    for index, line in enumerate(lines):
        if (
            DATA_RE.search(line)
            or RESP_LINE_RE.match(line.strip(" :."))
            or _heading_kind(line) is not None
        ):
            keep.update(range(max(0, index - context), min(len(lines), index + context + 1)))
    if not keep:
        return None
    return "\n".join(lines[index] for index in sorted(keep))


def optimize_text(text, max_chars=MAX_TEXT_CHARS):
    """Сокращает текст Impressum до юридически значимого блока.

    Границы определяются по смыслу, а не по конкретному сайту: голова — заголовок раздела
    («Anbieter», «Diensteanbieter», «Angaben gemäß § 5 TMG/DDG», в крайнем случае отдельная
    строка «Impressum»), хвост — последнее конкретное данное (телефон, НДС, e-mail, реестр,
    индекс с городом) или рубрика ответственности. Текст короче порога возвращается без изменений.
    """
    if len(text) <= max_chars:
        return text

    cleaned = strip_boilerplate(text)
    if len(cleaned) <= max_chars:
        return cleaned

    lines = _lines_with_offsets(cleaned)
    data_matches = list(DATA_RE.finditer(cleaned))

    # Заголовок ищется до последнего данного: так меню и футер с пунктом «Impressum» не мешают.
    limit = data_matches[-1].end() if data_matches else len(cleaned) // 2
    head = _head_anchor(lines, limit)
    if head is not None:
        # Всё до заголовка — меню и обвязка страницы.
        start = head
    elif data_matches:
        start = max(0, data_matches[0].start() - HEAD_MARGIN)
    else:
        start = 0

    end = _tail_end(lines, data_matches)
    end = min(len(cleaned), end + TAIL_MARGIN) if end is not None else len(cleaned)
    if end <= start:
        start, end = 0, len(cleaned)

    cut = cleaned[start:end]
    if len(cut) > max_chars:
        # Бюджет мал: оставляем строки с данными и их ближайшее окружение.
        keyed = _key_lines(cut)
        if keyed is not None and len(keyed) <= max_chars:
            cut = keyed
        else:
            # Крайняя мера: окно вокруг данных (а не просто начало и конец страницы).
            lo = min(max(0, data_matches[0].start() - HEAD_MARGIN), start) if data_matches else start
            cut = head_tail_window(cleaned[lo:end], max_chars)

    # Проверка по §5: должны остаться и заголовок раздела (если он был найден), и конкретные данные.
    # Если проверка не прошла — ослабляем отсечение и берём весь очищенный текст.
    if DATA_RE.search(cut):
        if head is None:
            return cut
        if any(_heading_kind(line) is not None for _, line in _lines_with_offsets(cut)):
            return cut
    return cleaned


def extract_with_deepseek(text, api_key, model=None, timeout=REQUEST_TIMEOUT_S, retries=MAX_RETRIES):
    """Вызывает DeepSeek в JSON-режиме и возвращает разобранный JSON-объект.

    Сетевые/HTTP-ошибки пробрасываются как есть (это ошибки транспорта), а пустой или
    неразбираемый ответ повторяется и в итоге даёт EmptyResponseError.
    """
    payload = {
        "model": model or DEFAULT_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": f"Extract the Impressum data from the text below and return JSON:\n\n{text}",
            },
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": MAX_TOKENS,
        "temperature": 0,
    }
    headers = {"Authorization": f"Bearer {api_key}"}
    url = os.environ.get("DEEPSEEK_API_URL") or DEEPSEEK_URL

    last_error = None
    for attempt in range(1, retries + 1):
        response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        response.raise_for_status()
        try:
            content = response.json()["choices"][0]["message"]["content"]
            if not content or not content.strip():
                raise ValueError("DeepSeek returned empty content")
            data = json.loads(content)
            if not isinstance(data, dict):
                raise ValueError("DeepSeek returned JSON that is not an object")
            return data
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            # JSON-режим DeepSeek заменяет невалидный вывод пробелами — повторяем с backoff.
            last_error = exc
            if attempt < retries:
                time.sleep(RETRY_DELAY_S * attempt)

    raise EmptyResponseError(f"DeepSeek returned no parseable JSON: {last_error}")
