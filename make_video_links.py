import argparse
import hashlib
import hmac
import os
from pathlib import Path
from urllib.parse import urlsplit
from enrich_companies import ensure_schema, get_db
from impressum import load_dotenv

def make_token(company_id, secret):
    return hmac.new(secret.encode("utf-8"), str(company_id).encode("ascii"),
                    hashlib.sha256).hexdigest()

def generate_links(secret, base_url, company=None, force=False):
    """Lock selected company rows and issue their links in a single transaction."""
    sql = """
        SELECT c.id, c.company_name
        FROM companies c
        JOIN videos v ON v.company_name = c.company_name
        WHERE v.video_url ~ '[^[:space:]]'
    """
    params = []
    if company is not None:
        sql += " AND c.company_name = %s"
        params.append(company)
    if not force:
        sql += " AND c.link_token IS NULL"
    sql += " ORDER BY c.id FOR UPDATE OF c"

    links = []
    conn = get_db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql, params)
            for company_id, name in cur.fetchall():
                token = make_token(company_id, secret)
                cur.execute("""
                    UPDATE companies
                    SET link_token = %s, updated_at = NOW()
                    WHERE id = %s
                """, (token, company_id))
                links.append((name, f"{base_url.rstrip('/')}/watch?id={token}"))
    finally:
        conn.close()
    return links

def main(argv=None):
    load_dotenv(str(Path(__file__).resolve().parent / ".env"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--company", help="Generate a link for this company only")
    parser.add_argument("--base-url", default=os.environ.get("VIDEO_BASE_URL") or "http://localhost:8000",
                        help="Externally reachable URL of the video service")
    parser.add_argument("--force", action="store_true", help="Regenerate existing company links")
    args = parser.parse_args(argv)
    secret = os.environ.get("VIDEO_LINK_SECRET")
    if not secret or not secret.strip():
        parser.error("VIDEO_LINK_SECRET must be set in the environment or .env")
    base = urlsplit(args.base_url)
    if base.scheme not in ("http", "https") or not base.netloc or base.query or base.fragment:
        parser.error("--base-url must be an absolute HTTP(S) URL without a query or fragment")
    if not os.environ.get("DB_PORT") and os.environ.get("DB_HOST_PORT"):
        os.environ["DB_PORT"] = os.environ["DB_HOST_PORT"]

    ensure_schema()
    links = generate_links(secret, args.base_url, args.company, args.force)
    for company, url in links:
        print(f"{company}: {url}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())