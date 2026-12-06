import enum
import json
import logging
import os
import re
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

log = logging.getLogger("impressum")

# --- Status codes ---

class Status(enum.IntEnum):
    OK = 0
    NO_IMPRESSUM_LINK_FOUND = 1
    PARSING_FAILED = 2
    ADDRESS_INCOMPLETE = 3
    ERROR = 4
    NO_WEBSITE = 5

def status_name(value):
    """NULL means 'imported, not processed yet'."""
    if value is None:
        return "PENDING"
    try:
        return Status(value).name
    except ValueError:
        return "UNKNOWN"

# --- Settings ---

def env_int(name, default):
    return int(os.environ.get(name) or default)

USER_AGENT = os.environ.get("HTTP_USER_AGENT") or (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0 Safari/537.36"
)
HTTP_TIMEOUT = env_int("HTTP_TIMEOUT", 20)

MAX_TEXT_CHARS = env_int("MAX_TEXT_CHARS", 8000)
MIN_OPTIMIZE_CHARS = env_int("MIN_OPTIMIZE_CHARS", 1500)
HEAD_LOOKBACK = 1500
HEAD_CONTEXT = 300
HEAD_MARGIN = 40
TAIL_CHARS = 400
CLUSTER_GAP = 600
PROSE_CHARS = 120
SNIPPETS_CHARS = 400

DEEPSEEK_BASE_URL = (os.environ.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").rstrip("/")
DEEPSEEK_TIMEOUT = 60

def estimate_tokens(text):
    return len(text) // 4

def load_dotenv(path):
    """Minimal .env reader (KEY=VALUE lines); variables already set in the environment win."""
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key, value)

# --- Fetching ---

def new_session():
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
    })
    return session

def normalize_url(web):
    """'www.acme.de' -> 'https://www.acme.de'; blank -> None."""
    web = (web or "").strip()
    if not web:
        return None
    if not re.match(r"^[a-z][a-z0-9+.-]*://", web, re.I):
        web = "https://" + web.lstrip("/")
    return web

def fetch(session, url):
    """GET a page; raises requests.RequestException on network errors and HTTP 4xx/5xx."""
    response = session.get(url, timeout=HTTP_TIMEOUT)
    response.raise_for_status()
    return response

def html_of(response):
    """Text if the server declared a charset, otherwise bytes so BeautifulSoup reads <meta charset>
    (requests would fall back to ISO-8859-1 and break umlauts)."""
    if "charset" in response.headers.get("Content-Type", "").lower():
        return response.text
    return response.content

# --- Impressum link ---

LINK_WORDS = ("impressum", "imprint")

def find_impressum_link(html, base_url):
    """Prefer explicit Impressum links, then look for the site's company details page."""
    soup = BeautifulSoup(html, "lxml")
    base = soup.find("base", href=True)
    if base is not None:
        base_url = urljoin(base_url, base["href"].strip())

    anchors = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href and not href.lower().startswith(("javascript:", "mailto:", "tel:", "#")):
            anchors.append((a, href))

    for a, href in anchors:
        text = re.sub(r"[^a-z]", "", a.get_text(" ", strip=True).lower())
        if text in LINK_WORDS:
            return urljoin(base_url, href)
    for a, href in anchors:
        if any(word in href.lower() for word in LINK_WORDS):
            return urljoin(base_url, href)
    for a, href in anchors:
        label = " ".join(a.get_text(" ", strip=True).casefold().split())
        if label in ("unternehmensangaben", "unsere wichtigsten daten"):
            return urljoin(base_url, href)
    return None

# --- Visible text ---

LAYOUT_TAGS = ["nav", "header", "footer", "form"]
NOISE_TAGS = ["script", "style", "noscript", "svg", "template", "iframe"]

def decode_cfemail(hex_string):
    """Cloudflare e-mail protection: first byte is the XOR key for the rest."""
    data = bytes.fromhex(hex_string)
    return bytes(b ^ data[0] for b in data[1:]).decode("utf-8")

def reveal_emails(soup):
    """Cloudflare replaces addresses with '[email protected]' and keeps them encoded in an attribute."""
    for element in soup.select("[data-cfemail]"):
        try:
            element.replace_with(decode_cfemail(element["data-cfemail"]))
        except (ValueError, UnicodeDecodeError):
            pass
    for a in soup.find_all("a", href=True):
        marker = "/cdn-cgi/l/email-protection#"
        if marker in a["href"] and "protected" in a.get_text():
            try:
                a.string = decode_cfemail(a["href"].split(marker, 1)[1])
            except (ValueError, UnicodeDecodeError):
                pass

def normalize_whitespace(text):
    lines = (re.sub(r"\s+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)

def extract_text(html, strip_layout=True):
    """Visible text, one block element per line."""
    soup = BeautifulSoup(html, "lxml")
    reveal_emails(soup)
    for tag in soup(NOISE_TAGS + (LAYOUT_TAGS if strip_layout else [])):
        tag.decompose()
    return normalize_whitespace(soup.get_text("\n"))

def page_text(html):
    """Some sites put the Impressum data into <footer>/<header>: if removing them leaves no legal
    data at all, use the text with them."""
    text = extract_text(html)
    if not find_signals(text):
        loose = extract_text(html, strip_layout=False)
        if find_signals(loose):
            return loose
    return text

# --- Token optimization ---

SIGNALS = {
    "phone": re.compile(r"(?<![\w+])(?:\+|00)49[\s()/.\-]*\d(?:[\s()/.\-]*\d){5,}"),
    "vat": re.compile(r"\bDE[\s.]?\d{3}[\s.]?\d{3}[\s.]?\d{3}\b"),
    "email": re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)*\.[A-Za-z]{2,}"),
    "register": re.compile(r"\bHR[AB]\s?\d+|\bRegistergericht|\bAmtsgericht|\bHandelsregister"),
    "responsible": re.compile(
        r"\bInhaltlich [Vv]erantwortlich|\bVerantwortlich|\bV\.\s?i\.\s?S\.\s?d\.\s?P"
        r"|\b[Vv]ertreten durch|\bGeschäftsführ|\bGesellschafter|\bInhaber|\bVorstand"
    ),
}
BANK_LINE = re.compile(r"\b(?:IBAN|BIC|Konto|BLZ)\b", re.I)

HEAD_ANCHOR = re.compile(
    r"^(?:Impressum|Imprint|Legal notice|Angaben gem(?:ä|ae)ß\s*§\s*5|Anbieter|Diensteanbieter)",
    re.I | re.M,
)

SECTION_BREAK = re.compile(
    r"^(?:Haftung|Disclaimer|Urheberrecht|Copyright|Datenschutz|Privacy|Streitschlichtung|"
    r"Streitbeilegung|Online-Streitbeilegung|Verbraucherstreitbeilegung|EU-Streitschlichtung|"
    r"Bildnachweis|Bildquellen|Fotos?\b|Rechtliche Hinweise|Konzeption|Gestaltung|Webdesign|"
    r"Realisierung|Umsetzung|Allgemeines|Die Europäische Kommission|Plattform der EU)",
    re.I,
)

BOILERPLATE = re.compile(
    r"cookie|datenschutz|privacy|\bagb\b|widerruf|versand|zahlungs|warenkorb|newsletter|anmelden|"
    r"\blogin\b|registrieren|\bsuche\b|suchen|menü|\bmenu\b|springen|zurück|©|\(c\)|"
    r"alle rechte vorbehalten|all rights reserved|barrierefrei|akzeptieren|ablehnen|"
    r"einstellungen|startseite|kontaktformular|^(?:deutsch|english|français|italiano|español|de|en|fr)$",
    re.I,
)

KEY_LINE = re.compile(
    r"str(?:\.|aße|asse)|weg\b|platz\b|\b\d{5}\s+\S|\bTel|\bFax|\bMobil|\bFon\b|E-?Mail|\bUSt|"
    r"\bHR[AB]\b|Register|vertreten|Geschäftsführ|Verantwortlich|Inhaber|Gesellschafter|"
    r"\b(?:GmbH|AG|UG|GbR|KG|OHG|e\.\s?K\.?|e\.\s?V\.?|mbH|SE)\b",
    re.I,
)

def find_signals(text):
    """[(start, end, kind)] of strong legal-data patterns, in text order."""
    found = []
    for kind, pattern in SIGNALS.items():
        for m in pattern.finditer(text):
            if kind == "phone" and BANK_LINE.search(line_at(text, m.start())):
                continue
            found.append((m.start(), m.end(), kind))
    found.sort()
    return found

def line_start(text, pos):
    return text.rfind("\n", 0, pos) + 1

def line_end(text, pos):
    end = text.find("\n", pos)
    return len(text) if end == -1 else end

def line_at(text, pos):
    return text[line_start(text, pos):line_end(text, pos)]

def is_boilerplate(line):
    if len(line) <= 2:
        return True
    if len(line) > 80 or any(p.search(line) for p in SIGNALS.values()):
        return False
    return bool(BOILERPLATE.search(line))

def strip_boilerplate(text):
    """Drop menu / cookie / footer-link lines and repeated 'Impressum' lines. Of the repeats the
    last one is kept: menu items come first, the page heading comes right before the data."""
    kept, seen_headings = [], set()
    for line in reversed(text.split("\n")):
        if is_boilerplate(line):
            continue
        key = line.lower()
        if key in LINK_WORDS:
            if key in seen_headings:
                continue
            seen_headings.add(key)
        kept.append(line)
    return "\n".join(reversed(kept))

def best_cluster(signals):
    """Group data points that are at most CLUSTER_GAP apart; the legal block is the group with the
    most kinds of data (then most data points, then the earliest)."""
    clusters, current = [], [signals[0]]
    for signal in signals[1:]:
        if signal[0] - current[-1][1] <= CLUSTER_GAP:
            current.append(signal)
        else:
            clusters.append(current)
            current = [signal]
    clusters.append(current)
    return max(clusters, key=lambda c: (len({s[2] for s in c}), len(c), -c[0][0]))

def head_start(text, block_start):
    """Start of the last heading before the block; without one, HEAD_CONTEXT before the block."""
    anchors = [m.start() for m in HEAD_ANCHOR.finditer(text, 0, block_start)
               if block_start - m.start() <= HEAD_LOOKBACK]
    if not anchors:
        return line_start(text, max(0, block_start - HEAD_CONTEXT)), False
    start = anchors[-1]
    previous = line_start(text, max(0, start - 1))
    if 0 < start - previous <= HEAD_MARGIN and HEAD_ANCHOR.match(text, previous):
        start = previous
    return start, True

def tail_end(text, last_end):
    """End of the line with the last data point, then following short lines until a prose line,
    a section heading (Haftung, Datenschutz, ...) or TAIL_CHARS."""
    limit = min(len(text), last_end + TAIL_CHARS)
    end = line_end(text, last_end)
    if end > limit:
        space = text.rfind(" ", last_end, limit)
        return space if space > last_end else limit
    while end < len(text):
        next_end = line_end(text, end + 1)
        line = text[end + 1:next_end]
        if next_end > limit or len(line) >= PROSE_CHARS or SECTION_BREAK.match(line):
            break
        end = next_end
    return end

def outside_snippets(text, signals, start, end):
    """Lines with kinds of data that the block lacks (one line each, plus a short label line above)."""
    inside = {kind for s, e, kind in signals if start <= s < end}
    snippets, used, seen_lines = [], 0, set()
    for s, e, kind in signals:
        if kind in inside or start <= s < end:
            continue
        a, b = line_start(text, s), line_end(text, s)
        if a in seen_lines or b - a > PROSE_CHARS * 2:
            continue
        label_start = line_start(text, max(0, a - 1))
        if 0 < a - label_start <= 40:
            a = label_start
        snippet = text[a:b]
        if used + len(snippet) > SNIPPETS_CHARS:
            break
        snippets.append(snippet)
        used += len(snippet)
        inside.add(kind)
        seen_lines.add(line_start(text, s))
    return snippets

def key_lines(text, context=1):
    """Only lines with a known key (Straße, Tel, E-Mail, USt, HRB, ...) plus `context` lines around."""
    lines = text.split("\n")
    keep = set()
    for i, line in enumerate(lines):
        if KEY_LINE.search(line) or any(p.search(line) for p in SIGNALS.values()):
            keep.update(range(max(0, i - context), min(len(lines), i + context + 1)))
    return "\n".join(lines[i] for i in sorted(keep))

def head_tail_window(text, max_chars):
    """Last resort: first and last max_chars/2 characters; legal data is rarely in the very middle."""
    half = max(0, (max_chars - 5) // 2)
    return text[:half] + "\n...\n" + text[len(text) - half:]

def optimize_text(text, max_chars=None, min_chars=None):
    """Returns (text to send, info) with info = before/after chars and tokens and the strategy used."""
    max_chars = MAX_TEXT_CHARS if max_chars is None else max_chars
    min_chars = MIN_OPTIMIZE_CHARS if min_chars is None else min_chars

    def result(out, strategy):
        return out, {
            "strategy": strategy,
            "before_chars": len(text), "after_chars": len(out),
            "before_tokens": estimate_tokens(text), "after_tokens": estimate_tokens(out),
        }

    if len(text) <= min_chars:
        return result(text, "unchanged")

    cleaned = strip_boilerplate(text)
    signals = find_signals(cleaned)
    if not signals:
        if len(cleaned) <= max_chars:
            return result(cleaned, "no-signals")
        return result(head_tail_window(cleaned, max_chars), "no-signals+window")

    block = best_cluster(signals)
    start, has_heading = head_start(cleaned, block[0][0])
    end = tail_end(cleaned, block[-1][1])
    out = cleaned[start:end]
    strategy = "sandwich"

    heading_on_page = HEAD_ANCHOR.search(cleaned, 0, block[0][0]) is not None
    if heading_on_page and not has_heading:
        far = [m.start() for m in HEAD_ANCHOR.finditer(cleaned, 0, block[0][0])][-1]
        if end - far <= max_chars:
            start, out, strategy = far, cleaned[far:end], "sandwich-extended"
        else:
            out, strategy = cleaned, "fallback-whole"
    if strategy != "fallback-whole":
        snippets = outside_snippets(cleaned, signals, start, end)
        if snippets:
            out += "\n...\n" + "\n".join(snippets)
            strategy += "+snippets"
    if not find_signals(out):
        out, strategy = cleaned, "fallback-whole"

    if len(out) > max_chars:
        out, strategy = key_lines(out), strategy + "+key-lines"
    if len(out) > max_chars:
        out, strategy = head_tail_window(out, max_chars), strategy + "+window"
    return result(out, strategy)

# --- DeepSeek ---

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

class DeepSeekError(Exception):
    """Transport or API failure (network, HTTP error, bad API response)."""

RETRY_STATUS = {429, 500, 502, 503, 504}

def parse_json_content(content):
    """The model's message as a dict, or None if it is blank / not a JSON object."""
    content = (content or "").strip()
    if content.startswith("```"):
        content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content)
    if not content:
        return None
    try:
        data = json.loads(content)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None

def extract_impressum(text, api_key=None, model=None, session=None, retries=3, backoff=2.0):
    """Ask DeepSeek for the Impressum JSON.

    Returns (parsed dict or None, usage). None means the model gave blank / non-JSON output even
    after `retries` attempts (-> PARSING_FAILED). Raises DeepSeekError on transport / API errors.
    """
    api_key = api_key or os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        raise DeepSeekError("DEEPSEEK_API_KEY is not set")
    model = model or os.environ.get("DEEPSEEK_MODEL") or "deepseek-chat"
    session = session or requests.Session()
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "Extract the Impressum data from the text below and return JSON:\n\n" + text},
        ],
        "response_format": {"type": "json_object"},
        "max_tokens": 1024,
        "temperature": 0,
    }
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "prompt_cache_hit_tokens": 0, "calls": 0}
    transport_error = None

    for attempt in range(1, retries + 1):
        if attempt > 1:
            time.sleep(backoff * 2 ** (attempt - 2))
        try:
            response = session.post(
                DEEPSEEK_BASE_URL + "/chat/completions",
                headers={"Authorization": "Bearer " + api_key},
                json=payload,
                timeout=DEEPSEEK_TIMEOUT,
            )
        except requests.RequestException as e:
            transport_error = "DeepSeek request failed: {}".format(e)
            log.warning("%s (attempt %s/%s)", transport_error, attempt, retries)
            continue

        if response.status_code in RETRY_STATUS:
            transport_error = "DeepSeek HTTP {}".format(response.status_code)
            log.warning("%s (attempt %s/%s)", transport_error, attempt, retries)
            continue
        if response.status_code >= 400:
            raise DeepSeekError("DeepSeek HTTP {}: {}".format(response.status_code, api_error_message(response)))

        try:
            body = response.json()
            message = body["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError):
            transport_error = "DeepSeek returned an unexpected response"
            log.warning("%s (attempt %s/%s)", transport_error, attempt, retries)
            continue

        transport_error = None
        usage["calls"] += 1
        for key in ("prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens"):
            usage[key] += int((body.get("usage") or {}).get(key) or 0)

        data = parse_json_content(message.get("content"))
        if data is not None:
            return data, usage
        log.warning("DeepSeek returned blank / non-JSON content (attempt %s/%s)", attempt, retries)

    if transport_error:
        raise DeepSeekError(transport_error)
    return None, usage

def api_error_message(response):
    try:
        return response.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return response.text[:200]

# --- Result -> status and DB columns ---

FIELDS = ("company_name", "handelsregister", "vat_number", "phone", "email", "responsible_person")
ADDRESS_FIELDS = ("street", "house_no", "postcode", "city", "country")
ADDRESS_REQUIRED = ("street", "house_no", "postcode", "city")
EMPTY_VALUES = {"", "null", "none", "n/a", "na", "-", "--", "unknown", "unbekannt", "nicht angegeben"}

def clean_value(value):
    if value is None or isinstance(value, (dict, bool)):
        return None
    if isinstance(value, list):
        value = ", ".join(str(v).strip() for v in value if clean_value(v))
    value = re.sub(r"\s+", " ", str(value)).strip()
    return None if value.lower() in EMPTY_VALUES else value

def normalize_result(data):
    """Any parsed JSON -> the exact schema with cleaned strings or None (missing keys tolerated)."""
    data = data if isinstance(data, dict) else {}
    result = {key: clean_value(data.get(key)) for key in FIELDS}
    address = data.get("postal_address")
    address = address if isinstance(address, dict) else {}
    result["postal_address"] = {key: clean_value(address.get(key)) for key in ADDRESS_FIELDS}
    if result["email"]:
        result["email"] = result["email"].lower()
    return result

def has_fields(result):
    return any(result[key] for key in FIELDS) or any(result["postal_address"].values())

def address_complete(result):
    return all(result["postal_address"][key] for key in ADDRESS_REQUIRED)

def decide_status(result):
    if not has_fields(result):
        return Status.PARSING_FAILED
    if not address_complete(result):
        return Status.ADDRESS_INCOMPLETE
    return Status.OK

def format_address(address):
    """{'street': 'Hauptstr.', 'house_no': '1', 'postcode': '10115', ...} -> 'Hauptstr. 1, 10115 Berlin, Deutschland'"""
    parts = [
        " ".join(v for v in (address.get("street"), address.get("house_no")) if v),
        " ".join(v for v in (address.get("postcode"), address.get("city")) if v),
        address.get("country") or "",
    ]
    return ", ".join(p for p in parts if p) or None

def db_fields(result, csv_company_name):
    """Normalized result -> companies columns (legal_name falls back to the CSV name)."""
    return {
        "legal_name": result["company_name"] or csv_company_name,
        "postal_address": format_address(result["postal_address"]),
        "handelsregister": result["handelsregister"],
        "vat_number": result["vat_number"],
        "phone": result["phone"],
        "email": result["email"],
        "responsible_person": result["responsible_person"],
    }