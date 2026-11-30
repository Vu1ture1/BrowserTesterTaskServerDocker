"""Company import / read endpoints and enrich_companies.py against the running Docker stack.
No DeepSeek tokens are used: the enrichment test only covers companies that never reach the API."""
import urllib.parse
import uuid

import pytest

from test_docker_integration import compose, http, http_json, psql, stack  # noqa: F401  (stack is a fixture)

HEADER = "URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web"

@pytest.fixture
def prefix(stack):
    """Unique company-name prefix; the rows are deleted after the test."""
    value = "IT {} ".format(uuid.uuid4().hex[:8])
    yield value
    psql("DELETE FROM companies WHERE company_name LIKE '{}%'".format(value))

def csv_bytes(*rows):
    return ("﻿" + "\n".join((HEADER,) + rows) + "\n").encode("utf-8")

def import_csv(data):
    return http_json("POST", "/upload_companies", files={"file": ("companies.csv", data)})

def get_company(name):
    return http_json("GET", "/companies/" + urllib.parse.quote(name, safe=""))

def test_upload_form(stack):
    status, headers, body = http("GET", "/upload_companies")
    html = body.decode("utf-8")
    assert status == 200 and headers["Content-Type"].startswith("text/html")
    assert 'action="/upload_companies"' in html and 'enctype="multipart/form-data"' in html
    assert 'type="file" name="file"' in html and 'href="/companies"' in html

def test_import_is_idempotent_and_keeps_enrichment(prefix):
    a, b = prefix + "Alpha GmbH", prefix + 'Beta "&" Co; KG'
    data = csv_bytes(
        "https://duckduckgo.com;{};German;Germany;10115;Berlin;Hauptstraße;1;www.alpha.de".format(a),
        'https://duckduckgo.com;"{}";German;Germany;;;;;'.format(b.replace('"', '""')),
        "https://duckduckgo.com;;German;Germany;;;;;www.no-name.de",
    )
    assert import_csv(data) == (200, {"imported": 2, "updated": 0, "total_rows": 3, "skipped": 1})

    status, row = get_company(b)
    assert status == 200 and row["web"] is None and row["postcode"] is None
    status, row = get_company(a)
    assert status == 200
    assert (row["city"], row["street"], row["house_no"], row["web"]) == ("Berlin", "Hauptstraße", "1", "www.alpha.de")
    assert row["status"] is None and row["status_name"] == "PENDING"

    psql("UPDATE companies SET status = 0, legal_name = 'Alpha GmbH', vat_number = 'DE123456789', "
         "raw_json = '{{\"x\": 1}}' WHERE company_name = '{}'".format(a))

    changed = csv_bytes("https://duckduckgo.com;{};German;Germany;10117;Berlin;Neue Straße;2;https://alpha.de".format(a))
    assert import_csv(changed) == (200, {"imported": 0, "updated": 1, "total_rows": 1, "skipped": 0})
    status, row = get_company(a)
    assert (row["postcode"], row["street"], row["house_no"], row["web"]) == ("10117", "Neue Straße", "2", "https://alpha.de")
    assert (row["status"], row["legal_name"], row["vat_number"], row["raw_json"]) == (0, "Alpha GmbH", "DE123456789", {"x": 1})
    assert psql("SELECT COUNT(*) FROM companies WHERE company_name LIKE '{}%'".format(prefix)) == "2"

def test_list_and_filter(prefix):
    import_csv(csv_bytes(*("x;{}{};;;;;;;".format(prefix, i) for i in range(3))))
    psql("UPDATE companies SET status = 3 WHERE company_name = '{}1'".format(prefix))

    def names(query=""):
        status, rows = http_json("GET", "/companies" + query)
        assert status == 200
        return [r["company_name"] for r in rows if r["company_name"].startswith(prefix)]

    assert names() == [prefix + "0", prefix + "1", prefix + "2"]
    assert names("?status=3") == [prefix + "1"]
    assert names("?status=pending") == [prefix + "0", prefix + "2"]
    status, rows = http_json("GET", "/companies?status=3")
    row = [r for r in rows if r["company_name"] == prefix + "1"][0]
    assert row["status_name"] == "ADDRESS_INCOMPLETE"
    assert list(row)[:3] == ["id", "company_name", "language"] and "raw_json" in row

def test_errors(stack):
    assert http_json("GET", "/companies/does-not-exist-" + uuid.uuid4().hex)[0] == 404
    assert http_json("GET", "/companies?status=ok")[0] == 400
    assert http_json("POST", "/upload_companies")[0] == 400
    status, body = import_csv(b"A;B\n1;2\n")
    assert status == 400 and "Company Name" in body["error"]
    assert import_csv(b"\xff\xfe\x00bad")[0] == 400
    assert import_csv(b"")[0] == 400

def test_enrich_marks_no_website_and_errors(prefix):
    """Both rows fail before DeepSeek is called."""
    no_web, down = prefix + "NoWeb", prefix + "Down"
    import_csv(csv_bytes("x;{};;;;;;;".format(no_web), "x;{};;;;;;;https://unreachable.invalid".format(down)))

    for name in (no_web, down):
        compose("--profile", "tools", "run", "--rm", "-T", "enrich", "--company", name)
    assert get_company(no_web)[1]["status"] == 5
    row = get_company(down)[1]
    assert row["status"] == 4 and row["status_name"] == "ERROR"
