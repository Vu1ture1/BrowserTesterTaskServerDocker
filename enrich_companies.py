import argparse
import logging
import os
import sys
import time
from collections import Counter

import psycopg2
import requests
from psycopg2.extras import Json, RealDictCursor

import impressum
from impressum import Status

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
REQUEST_DELAY = float(os.environ.get("REQUEST_DELAY") or 1.0)

log = logging.getLogger("enrich")

# --- Database ---

def db_params():
    missing = [name for name in ("DB_NAME", "DB_USER", "DB_PASSWORD") if not os.environ.get(name)]
    if missing:
        raise SystemExit("Environment variable(s) not set: {}".format(", ".join(missing)))
    return {
        "host": os.environ.get("DB_HOST") or "localhost",
        "port": int(os.environ.get("DB_PORT") or 5432),
        "dbname": os.environ["DB_NAME"],
        "user": os.environ["DB_USER"],
        "password": os.environ["DB_PASSWORD"],
        "connect_timeout": 5,
    }

def get_db():
    """A new connection per operation: the script spends most of its time on HTTP calls."""
    return psycopg2.connect(**db_params())

def ensure_schema():
    with open(os.path.join(BASE_DIR, "schema.sql"), encoding="utf-8") as f:
        schema = f.read()
    conn = get_db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('videos_schema'))")
            cur.execute(schema)
    finally:
        conn.close()

def select_companies(company=None, status=None, limit=None):
    """Default: rows not yet OK. --company alone processes that company whatever its status."""
    where, params = [], []
    if company is not None:
        where.append("company_name = %s")
        params.append(company)
    if status == "pending":
        where.append("status IS NULL")
    elif status is not None:
        where.append("status = %s")
        params.append(int(status))
    elif company is None:
        where.append("(status IS NULL OR status <> %s)")
        params.append(int(Status.OK))
    sql = "SELECT id, company_name, web, status FROM companies"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id"
    if limit is not None:
        sql += " LIMIT %s"
        params.append(limit)

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    finally:
        conn.close()

def save(company_id, status, impressum_url=None, fields=None, raw_json=None, *, address=None):
    """Save extraction metadata; Task 5 can also fill empty address columns in the same transaction."""
    assignments = ["updated_at = NOW()"]
    params = []
    if fields is None:
        assignments.append("impressum_url = COALESCE(%s, impressum_url)")
        params.append(impressum_url)
    else:
        assignments.append("impressum_url = %s")
        params.append(impressum_url)
        for column in ("legal_name", "postal_address", "handelsregister", "vat_number",
                       "phone", "email", "responsible_person"):
            assignments.append(f"{column} = %s")
            params.append(fields[column])
        assignments.append("raw_json = %s")
        params.append(Json(raw_json) if raw_json is not None else None)

    returning = ""
    if address is None:
        assignments.append("status = %s")
        params.append(int(status))
    else:
        columns = ("postcode", "city", "street", "house_no")
        has_text = "{column} ~ '[^[:space:]]'"
        resolved = [
            f"CASE WHEN {has_text.format(column=column)} THEN {column} ELSE %s END"
            for column in columns
        ]
        for column, expression in zip(columns, resolved):
            assignments.append(f"{column} = {expression}")
            params.append(address.get(column))
        checks = [has_text.format(column=f"({expression})") for expression in resolved]
        assignments.append(f"status = CASE WHEN {' AND '.join(checks)} THEN %s ELSE %s END")
        params.extend(address.get(column) for column in columns)
        params.extend((int(Status.OK), int(Status.ADDRESS_INCOMPLETE)))
        returning = " RETURNING " + ", ".join(columns)

    sql = "UPDATE companies SET " + ", ".join(assignments) + " WHERE id = %s" + returning
    conn = get_db()
    try:
        with conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, [*params, company_id])
            if address is not None:
                saved = cur.fetchone()
                if saved is None:
                    raise RuntimeError(f"Company {company_id} no longer exists")
                return saved
    finally:
        conn.close()

# --- One company ---

class Outcome:
    def __init__(self, status, reason="", impressum_url=None, fields=None, raw_json=None, text_info=None, usage=None):
        self.status = status
        self.reason = reason
        self.impressum_url = impressum_url
        self.fields = fields
        self.raw_json = raw_json
        self.text_info = text_info
        self.usage = usage

def enrich(company, session, api_key):
    """Steps 4.1-4.6 for one company. Transport errors propagate (-> ERROR in the caller)."""
    name = company["company_name"]
    home_url = impressum.normalize_url(company["web"])
    if home_url is None:
        return Outcome(Status.NO_WEBSITE, "web is empty")

    home = impressum.fetch(session, home_url)
    impressum_url = impressum.find_impressum_link(impressum.html_of(home), home.url)
    if impressum_url is None:
        return Outcome(Status.NO_IMPRESSUM_LINK_FOUND, "no Impressum/Imprint link on {}".format(home.url))
    log.info("  Impressum: %s", impressum_url)

    page = impressum.fetch(session, impressum_url)
    text = impressum.page_text(impressum.html_of(page))
    optimized, info = impressum.optimize_text(text)
    saved = 100 - 100 * info["after_chars"] // max(1, info["before_chars"])
    log.info("  Text: %s chars (~%s tokens) -> %s chars (~%s tokens), -%s%% [%s]",
             info["before_chars"], info["before_tokens"], info["after_chars"], info["after_tokens"],
             saved, info["strategy"])

    data, usage = impressum.extract_impressum(optimized, api_key=api_key)
    log.info("  DeepSeek: %s prompt tokens (%s cached), %s completion tokens, %s call(s)",
             usage["prompt_tokens"], usage["prompt_cache_hit_tokens"], usage["completion_tokens"], usage["calls"])

    result = impressum.normalize_result(data)
    status = impressum.decide_status(result)
    reason = "blank / non-JSON DeepSeek output" if data is None else ""
    if status == Status.ADDRESS_INCOMPLETE:
        missing = [k for k in impressum.ADDRESS_REQUIRED if not result["postal_address"][k]]
        reason = "address lacks " + ", ".join(missing)
    return Outcome(status, reason, impressum_url, impressum.db_fields(result, name),
                   data if data is not None else {}, info, usage)

# --- Main ---

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Extract Impressum data for companies in PostgreSQL via DeepSeek.")
    parser.add_argument("--company", help="process only this company (whatever its status)")
    parser.add_argument("--limit", type=int, help="process at most N companies")
    parser.add_argument("--status", help="process only rows with this status code ('pending' = not processed yet); "
                                         "default: rows not yet OK (status IS NULL OR status <> 0)")
    args = parser.parse_args(argv)
    if args.status is not None:
        args.status = args.status.strip().lower()
        if args.status != "pending":
            try:
                int(args.status)
            except ValueError:
                parser.error("--status must be an integer or 'pending'")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    return args

def main(argv=None):
    args = parse_args(argv)
    impressum.load_dotenv(os.path.join(BASE_DIR, ".env"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        log.error("DEEPSEEK_API_KEY is not set (environment or .env)")
        return 2

    ensure_schema()
    companies = select_companies(args.company, args.status, args.limit)
    if not companies:
        log.info("No companies to process.")
        return 0
    log.info("Processing %s company(ies), model %s", len(companies), os.environ.get("DEEPSEEK_MODEL") or "deepseek-chat")

    session = impressum.new_session()
    counts = Counter()
    totals = Counter()
    for i, company in enumerate(companies):
        if i:
            time.sleep(REQUEST_DELAY)
        log.info("[%s] %s (%s)", company["id"], company["company_name"], company["web"] or "no web")
        try:
            outcome = enrich(company, session, api_key)
        except (requests.RequestException, impressum.DeepSeekError) as e:
            outcome = Outcome(Status.ERROR, "{}: {}".format(type(e).__name__, e))
        except Exception as e:  # a bug or an unparseable page must not stop the batch
            log.exception("  Unexpected error")
            outcome = Outcome(Status.ERROR, "{}: {}".format(type(e).__name__, e))

        save(company["id"], outcome.status, outcome.impressum_url, outcome.fields, outcome.raw_json)
        counts[outcome.status] += 1
        if outcome.text_info:
            totals["before"] += outcome.text_info["before_tokens"]
            totals["after"] += outcome.text_info["after_tokens"]
        if outcome.usage:
            totals["prompt"] += outcome.usage["prompt_tokens"]
            totals["completion"] += outcome.usage["completion_tokens"]

        line = "  -> {} ({})".format(outcome.status.name, int(outcome.status))
        if outcome.reason:
            line += ": " + outcome.reason
        (log.warning if outcome.status in (Status.ERROR, Status.NO_IMPRESSUM_LINK_FOUND) else log.info)(line)

    log.info("Done: %s", ", ".join("{} {}".format(n, s.name) for s, n in sorted(counts.items())))
    if totals["before"]:
        log.info("Impressum text: ~%s tokens -> ~%s tokens sent (-%s%%); DeepSeek used %s prompt + %s completion tokens",
                 totals["before"], totals["after"], 100 - 100 * totals["after"] // totals["before"],
                 totals["prompt"], totals["completion"])
    return 0

if __name__ == "__main__":
    sys.exit(main())