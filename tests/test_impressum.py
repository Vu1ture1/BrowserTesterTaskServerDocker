import json
import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import enrich_companies
import impressum
from impressum import Status

# --- Fixtures ---

MENU = "\n".join(["Start", "Produkte", "Weine", "Champagner", "Über uns", "Kontakt", "Impressum",
                  "Datenschutz", "AGB", "Warenkorb", "Menü schließen"] + ["Kategorie {}".format(i) for i in range(150)])

LEGAL = """\
Impressum
Angaben gemäß § 5 DDG
ACME GmbH
Hauptstraße 12
10115 Berlin
Vertreten durch: Max Mustermann (Geschäftsführer)
Telefon: +49 30 1234567
E-Mail: info@acme.de
Registergericht: Amtsgericht Berlin-Charlottenburg
Registernummer: HRB 123456
USt-IdNr.: DE123456789"""

DISCLAIMER = "\n".join([
    "Haftung für Inhalte",
    "Als Diensteanbieter sind wir gemäß § 7 Abs.1 DDG für eigene Inhalte auf diesen Seiten nach den "
    "allgemeinen Gesetzen verantwortlich. " * 6,
    "Urheberrecht",
    "Die durch die Seitenbetreiber erstellten Inhalte und Werke auf diesen Seiten unterliegen dem "
    "deutschen Urheberrecht. " * 8,
    "© 2024 ACME GmbH",
    "Cookie-Einstellungen",
])

LONG_PAGE = MENU + "\n" + LEGAL + "\n" + DISCLAIMER

def cf_encode(email, key=0x42):
    return "{:02x}".format(key) + "".join("{:02x}".format(ord(c) ^ key) for c in email)

# --- URL and link ---

@pytest.mark.parametrize("web, expected", [
    ("www.acme.de", "https://www.acme.de"),
    ("  acme.de/ ", "https://acme.de/"),
    ("http://acme.de", "http://acme.de"),
    ("HTTPS://acme.de", "HTTPS://acme.de"),
    ("//acme.de", "https://acme.de"),
    ("", None),
    ("   ", None),
    (None, None),
])
def test_normalize_url(web, expected):
    assert impressum.normalize_url(web) == expected

def test_link_by_visible_text_is_preferred_and_resolved():
    html = """<a href="/legal/impressum-alt">Rechtliches</a>
              <a href="../seiten/rechtliches.html"> IMPRESSUM </a>"""
    assert impressum.find_impressum_link(html, "https://acme.de/shop/start.html") == \
        "https://acme.de/seiten/rechtliches.html"

def test_link_text_imprint_and_punctuation():
    html = '<a href="/en/legal">Imprint.</a>'
    assert impressum.find_impressum_link(html, "https://acme.de/") == "https://acme.de/en/legal"

def test_link_falls_back_to_href():
    html = '<a href="mailto:impressum@acme.de">Mail</a><a href="/Impressum.html">Rechtliches</a>'
    assert impressum.find_impressum_link(html, "https://acme.de") == "https://acme.de/Impressum.html"

def test_link_respects_base_tag():
    html = '<base href="https://cdn.acme.de/site/"><a href="impressum">Impressum</a>'
    assert impressum.find_impressum_link(html, "https://acme.de") == "https://cdn.acme.de/site/impressum"

def test_no_link():
    assert impressum.find_impressum_link('<a href="/kontakt">Kontakt</a>', "https://acme.de") is None

# --- Visible text ---

def test_extract_text_removes_noise_and_layout():
    html = """<html><head><style>.x{}</style><script>var a = 1;</script></head><body>
        <header>Logo Menü</header><nav><a>Start</a></nav>
        <main><h1>Impressum</h1><p>ACME   GmbH<br>Hauptstraße&nbsp;12</p><svg><text>icon</text></svg>
        <noscript>enable js</noscript><form><input value="x">Suche</form></main>
        <footer>© 2024</footer></body></html>"""
    assert impressum.extract_text(html) == "Impressum\nACME GmbH\nHauptstraße 12"

def test_cloudflare_protected_emails_are_decoded():
    html = """<p>E-Mail: <a href="/cdn-cgi/l/email-protection" class="__cf_email__"
        data-cfemail="{}">[email&#160;protected]</a></p>
        <p><a href="/cdn-cgi/l/email-protection#{}">[email protected]</a></p>""".format(
        cf_encode("info@acme.de"), cf_encode("kontakt@acme.de", 0x17))
    text = impressum.extract_text(html)
    assert "info@acme.de" in text and "kontakt@acme.de" in text and "protected" not in text

def test_page_text_falls_back_to_footer_when_main_has_no_data():
    html = "<main>Willkommen</main><footer>ACME GmbH, Tel. +49 30 1234567, USt-IdNr. DE123456789</footer>"
    assert "DE123456789" in impressum.page_text(html)

# --- Signals ---

def kinds(text):
    return [kind for _, _, kind in impressum.find_signals(text)]

def test_signals():
    assert kinds("USt-IdNr.: DE 217 733 235") == ["vat"]
    assert kinds("DE123456789") == ["vat"]
    assert kinds("Tel: +49 (0) 30 123 45-67") == ["phone"]
    assert kinds("Tel: 0049 30 1234567") == ["phone"]
    assert kinds("IBAN: DE03 6105 0000 0049 0838 82") == []  # neither VAT nor phone
    assert kinds("HRB 6160") == ["register"]
    assert kinds("Mail: info@acme.de") == ["email"]
    assert kinds("Inhaltlich Verantwortlicher: Max") == ["responsible"]
    assert kinds("sind wir für eigene Inhalte verantwortlich") == []  # disclaimer prose

# --- Token optimization ---

def test_short_text_is_sent_unchanged():
    out, info = impressum.optimize_text(LEGAL)
    assert out == LEGAL and info["strategy"] == "unchanged"
    assert info["before_chars"] == info["after_chars"] == len(LEGAL)

def test_sandwich_cut_keeps_legal_block_only():
    out, info = impressum.optimize_text(LONG_PAGE)
    assert info["strategy"] == "sandwich"
    assert out == LEGAL
    assert info["before_chars"] == len(LONG_PAGE) and info["after_chars"] == len(LEGAL)
    assert info["after_tokens"] == len(LEGAL) // 4 < info["before_tokens"] // 5

def test_tail_keeps_short_lines_after_last_data_point():
    page = MENU + "\n" + LEGAL + "\nBankverbindung: Sparkasse Berlin\nWebdesign: Agentur X\n" + DISCLAIMER
    out, _ = impressum.optimize_text(page)
    assert out.endswith("Bankverbindung: Sparkasse Berlin")

def test_tail_is_capped():
    page = MENU + "\n" + LEGAL + "\n" + "\n".join("Filiale {} in Stadt".format(i) for i in range(100))
    out, _ = impressum.optimize_text(page)
    assert len(out) <= len(LEGAL) + impressum.TAIL_CHARS + 1

def test_data_outside_the_block_is_added_as_snippet():
    legal = LEGAL.replace("Telefon: +49 30 1234567\n", "")
    page = MENU + "\n" + legal + "\n" + DISCLAIMER + "\nRufen Sie uns an:\n+49 30 7654321\nWir freuen uns."
    out, info = impressum.optimize_text(page)
    assert info["strategy"] == "sandwich+snippets"
    assert out.startswith("Impressum\nAngaben gemäß") and out.endswith("...\nRufen Sie uns an:\n+49 30 7654321")
    assert "Haftung" not in out

def test_head_uses_heading_nearest_to_the_data():
    page = "Impressum\n" + "\n".join("Weingut {}".format(i) for i in range(400)) + "\n" + LEGAL + "\n" + DISCLAIMER
    out, _ = impressum.optimize_text(page)
    assert out == LEGAL

def test_without_heading_keeps_context_before_data():
    body = "\n".join(["ACME GmbH", "Hauptstraße 12", "10115 Berlin", "Telefon: +49 30 1234567"])
    page = "\n".join("Artikel {} im Sortiment".format(i) for i in range(300)) + "\n" + body + "\n" + DISCLAIMER
    out, info = impressum.optimize_text(page)
    assert body in out and len(out) < len(body) + impressum.HEAD_CONTEXT + 60

def test_text_without_signals_is_capped_by_window():
    page = "\n".join("Zeile {} ohne Daten, nur Text".format(i) for i in range(1000))
    out, info = impressum.optimize_text(page, max_chars=2000)
    assert info["strategy"] == "no-signals+window"
    assert len(out) <= 2000 and out.startswith("Zeile 0 ") and out.endswith("Zeile 999 ohne Daten, nur Text")

def test_boilerplate_lines_are_removed():
    text = "Impressum\nCookie-Einstellungen\nDatenschutz\n®\nImpressum\nACME GmbH\nDeutschland\nAGB"
    assert impressum.strip_boilerplate(text) == "Impressum\nACME GmbH\nDeutschland"

# --- DeepSeek client ---

class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self):
        if isinstance(self._body, str):
            raise ValueError("not json")
        return self._body

def completion(content, prompt_tokens=100):
    return FakeResponse(200, {
        "choices": [{"message": {"content": content}}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 20, "prompt_cache_hit_tokens": 64},
    })

class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

GOOD = {"company_name": "ACME GmbH", "postal_address": {"street": "Hauptstraße", "house_no": "12",
        "postcode": "10115", "city": "Berlin", "country": "Deutschland"}, "phone": "+49 30 1234567"}

def test_request_format():
    session = FakeSession(completion(json.dumps(GOOD)))
    data, usage = impressum.extract_impressum("TEXT", api_key="k", model="m", session=session)
    assert data == GOOD
    assert usage == {"prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_hit_tokens": 64, "calls": 1}
    url, kwargs = session.calls[0]
    assert url == "https://api.deepseek.com/chat/completions"
    assert kwargs["headers"]["Authorization"] == "Bearer k"
    payload = kwargs["json"]
    assert payload["model"] == "m" and payload["response_format"] == {"type": "json_object"}
    assert payload["max_tokens"] == 1024 and payload["temperature"] == 0
    assert "JSON" in payload["messages"][0]["content"] and '"postal_address"' in payload["messages"][0]["content"]
    assert payload["messages"][1]["content"].endswith("return JSON:\n\nTEXT")

def test_blank_output_is_retried():
    session = FakeSession(completion("   "), completion("```json\n" + json.dumps(GOOD) + "\n```"))
    data, usage = impressum.extract_impressum("T", api_key="k", session=session, backoff=0)
    assert data == GOOD and usage["calls"] == 2 and usage["prompt_tokens"] == 200

def test_unparseable_after_retries_returns_none():
    session = FakeSession(completion(""), completion("not json"), completion("[1, 2]"))
    data, usage = impressum.extract_impressum("T", api_key="k", session=session, backoff=0)
    assert data is None and usage["calls"] == 3

def test_api_error_raises():
    session = FakeSession(FakeResponse(401, {"error": {"message": "Authentication Fails"}}))
    with pytest.raises(impressum.DeepSeekError, match="401.*Authentication Fails"):
        impressum.extract_impressum("T", api_key="bad", session=session)

def test_server_errors_are_retried_then_raise():
    session = FakeSession(FakeResponse(503, "busy"), requests.ConnectionError("down"), FakeResponse(429, "slow"))
    with pytest.raises(impressum.DeepSeekError, match="429"):
        impressum.extract_impressum("T", api_key="k", session=session, backoff=0)
    assert len(session.calls) == 3

def test_server_error_then_success():
    session = FakeSession(FakeResponse(500, "oops"), completion(json.dumps(GOOD)))
    data, _ = impressum.extract_impressum("T", api_key="k", session=session, backoff=0)
    assert data == GOOD

def test_missing_api_key(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(impressum.DeepSeekError, match="DEEPSEEK_API_KEY"):
        impressum.extract_impressum("T", session=FakeSession())

# --- Result -> status ---

def test_normalize_result_tolerates_missing_keys_and_junk():
    result = impressum.normalize_result({"email": " INFO@ACME.DE ", "phone": "null", "vat_number": "",
                                         "postal_address": "Hauptstraße 12, Berlin", "extra": 1})
    assert result["email"] == "info@acme.de" and result["phone"] is None and result["vat_number"] is None
    assert result["company_name"] is None and result["postal_address"]["city"] is None
    assert impressum.normalize_result(None)["postal_address"] == dict.fromkeys(impressum.ADDRESS_FIELDS)

@pytest.mark.parametrize("data, status", [
    (GOOD, Status.OK),
    ({}, Status.PARSING_FAILED),
    (None, Status.PARSING_FAILED),
    ({"company_name": None, "postal_address": {"street": None}}, Status.PARSING_FAILED),
    ({"email": "info@acme.de"}, Status.ADDRESS_INCOMPLETE),
    (dict(GOOD, postal_address=dict(GOOD["postal_address"], house_no=None)), Status.ADDRESS_INCOMPLETE),
    (dict(GOOD, postal_address=dict(GOOD["postal_address"], country=None)), Status.OK),
])
def test_decide_status(data, status):
    assert impressum.decide_status(impressum.normalize_result(data)) == status

def test_db_fields():
    fields = impressum.db_fields(impressum.normalize_result(GOOD), "CSV Name")
    assert fields["legal_name"] == "ACME GmbH"
    assert fields["postal_address"] == "Hauptstraße 12, 10115 Berlin, Deutschland"
    assert fields["phone"] == "+49 30 1234567" and fields["vat_number"] is None
    assert impressum.db_fields(impressum.normalize_result({"email": "a@b.de"}), "CSV Name")["legal_name"] == "CSV Name"
    assert impressum.format_address({"postcode": "10115", "city": "Berlin"}) == "10115 Berlin"
    assert impressum.format_address({}) is None

def test_status_names():
    assert impressum.status_name(None) == "PENDING"
    assert impressum.status_name(1) == "NO_IMPRESSUM_LINK_FOUND"
    assert impressum.status_name(99) == "UNKNOWN"
    assert [int(s) for s in Status] == [0, 1, 2, 3, 4, 5]

def test_load_dotenv(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# c\nT3_A=1\nexport T3_B="two words"\nT3_C=already\nbroken line\n', encoding="utf-8")
    monkeypatch.setenv("T3_C", "kept")
    for name in ("T3_A", "T3_B"):
        monkeypatch.delenv(name, raising=False)
    impressum.load_dotenv(str(env))
    assert os.environ["T3_A"] == "1" and os.environ["T3_B"] == "two words" and os.environ["T3_C"] == "kept"
    for name in ("T3_A", "T3_B"):
        monkeypatch.delenv(name)

# --- enrich_companies.enrich (no DB, no network) ---

class Page:
    def __init__(self, url, html, status=200):
        self.url = url
        self.content = html.encode("utf-8")
        self.text = html
        self.status_code = status
        self.headers = {"Content-Type": "text/html; charset=utf-8"}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError("{} Error for url: {}".format(self.status_code, self.url))

class Site:
    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    def get(self, url, timeout=None):
        self.requested.append(url)
        if url not in self.pages:
            raise requests.ConnectionError("cannot connect to " + url)
        return self.pages[url]

HOME = '<html><body><a href="/">Start</a><footer><a href="/impressum">Impressum</a></footer></body></html>'
IMPRESSUM = "<html><body><main><pre>{}</pre></main></body></html>".format(LONG_PAGE)

def site(**overrides):
    pages = {
        "https://acme.de": Page("https://acme.de/", HOME),
        "https://acme.de/impressum": Page("https://acme.de/impressum", IMPRESSUM),
    }
    pages.update(overrides)
    return Site(pages)

def company(web="acme.de"):
    return {"id": 1, "company_name": "ACME (CSV)", "web": web, "status": None}

@pytest.fixture
def deepseek(monkeypatch):
    """Replace the DeepSeek call; records the text that would be sent."""
    calls = []

    def fake(text, api_key=None, **kwargs):
        calls.append(text)
        return fake.result, {"prompt_tokens": 1, "completion_tokens": 1, "prompt_cache_hit_tokens": 0, "calls": 1}
    fake.result = GOOD
    fake.calls = calls
    monkeypatch.setattr(impressum, "extract_impressum", fake)
    return fake

def test_enrich_ok(deepseek):
    outcome = enrich_companies.enrich(company(), site(), "key")
    assert outcome.status == Status.OK
    assert outcome.impressum_url == "https://acme.de/impressum"
    assert outcome.fields["legal_name"] == "ACME GmbH" and outcome.raw_json == GOOD
    assert deepseek.calls == [LEGAL]  # optimized visible text, not HTML
    assert outcome.text_info["strategy"] == "sandwich"

def test_enrich_no_website(deepseek):
    s = site()
    assert enrich_companies.enrich(company(web="  "), s, "key").status == Status.NO_WEBSITE
    assert s.requested == [] and deepseek.calls == []

def test_enrich_no_link(deepseek):
    s = site(**{"https://acme.de": Page("https://acme.de/", "<a href='/kontakt'>Kontakt</a>")})
    outcome = enrich_companies.enrich(company(), s, "key")
    assert outcome.status == Status.NO_IMPRESSUM_LINK_FOUND and "https://acme.de/" in outcome.reason
    assert deepseek.calls == []

def test_enrich_parsing_failed_and_incomplete(deepseek):
    deepseek.result = None
    outcome = enrich_companies.enrich(company(), site(), "key")
    assert outcome.status == Status.PARSING_FAILED and outcome.fields["legal_name"] == "ACME (CSV)"
    deepseek.result = {"email": "info@acme.de", "postal_address": {"city": "Berlin"}}
    outcome = enrich_companies.enrich(company(), site(), "key")
    assert outcome.status == Status.ADDRESS_INCOMPLETE and "street" in outcome.reason

def test_enrich_transport_errors_propagate(deepseek):
    with pytest.raises(requests.ConnectionError):
        enrich_companies.enrich(company(web="https://down.example"), site(), "key")
    s = site(**{"https://acme.de/impressum": Page("https://acme.de/impressum", "gone", status=404)})
    with pytest.raises(requests.HTTPError):
        enrich_companies.enrich(company(), s, "key")

def test_parse_args():
    args = enrich_companies.parse_args(["--company", "ACME", "--limit", "3", "--status", "0"])
    assert (args.company, args.limit, args.status) == ("ACME", 3, "0")
    assert enrich_companies.parse_args(["--status", "Pending"]).status == "pending"
    with pytest.raises(SystemExit):
        enrich_companies.parse_args(["--status", "ok"])
    with pytest.raises(SystemExit):
        enrich_companies.parse_args(["--limit", "0"])

def test_company_details_are_a_fallback_for_impressum():
    details = '<a href="/unsere-wichtigsten-daten">Unsere wichtigsten Daten</a>'
    assert impressum.find_impressum_link(details, "https://shop.de/") == "https://shop.de/unsere-wichtigsten-daten"
    explicit = '<a href="/impressum">Rechtliche Hinweise</a>'
    assert impressum.find_impressum_link(details + explicit, "https://shop.de/") == "https://shop.de/impressum"
