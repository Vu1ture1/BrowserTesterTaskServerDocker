# Video Upload Web Service in Docker

Stores recorded videos, looks them up by company name and serves them for playback in a browser. Videos uploaded with zoom events are post-processed in the background into a copy with a **Camtasia-style zoom** (smooth zoom-in → hold → zoom-out around the mouse position).

It also keeps a **company list** imported from CSV. A separate script, `enrich_companies.py`, opens each company's website, finds its **Impressum / Imprint** page and extracts the legal data (name, address, register number, VAT id, phone, e-mail, responsible person) with the **DeepSeek API**. Only the legally relevant part of the page is sent, about 90–96% fewer tokens than the whole page text. See [Companies and Impressum extraction](#companies-and-impressum-extraction).

- **web**: Flask behind Apache (mod_wsgi)
- **worker**: renders the zoom with ffmpeg
- **db**: PostgreSQL 16
- **enrich**: one-off job that runs `enrich_companies.py`

The first three are started together with Docker Compose; `enrich` runs on demand.

The client that records videos, marks zoom events (F5 or `window.__zoomAt`) and uploads them is in [BrowserTesterTask](https://github.com/Vu1ture1/BrowserTesterTask).

## Architecture

```
client ──► http://127.0.0.1:8000 ──► web container (port 80)
  POST /upload                          Apache
  file + zoom sidecar                    ├─ /media/*  → files in /app/uploads (served by Apache)
                                         └─ /*        → mod_wsgi → Flask (web_service.py)
                                                                     │ psycopg2
                                                                     ▼
                                                       db container: PostgreSQL 16
                                                                     ▲ zoom_status = 'pending'
                                                                     │
                                         worker container (worker.py) ┘
                                           apply_zoom.py + ffmpeg
                                           → /app/uploads/zoomed/<file>.webm
```

| Service | Image | Purpose |
|---|---|---|
| `web` | built from `Dockerfile` | Apache + mod_wsgi + Flask, host port `8000` → container port `80` |
| `worker` | same image, `python worker.py` | Picks up pending videos and renders the zoom with ffmpeg |
| `db` | `postgres:16` | Database; `web` and `worker` start only after `db` passes its healthcheck |
| `enrich` | same image, `python enrich_companies.py` | Impressum extraction; profile `tools`, started only with `docker compose run --rm enrich` |

| Volume | Mounted at | Contents |
|---|---|---|
| `db_data` | `/var/lib/postgresql/data` (db) | PostgreSQL data |
| `uploads` | `/app/uploads` (web, worker) | Uploaded videos; zoomed copies in `zoomed/` |

Both volumes survive `docker compose down` / `up`.

## Requirements

- Docker Desktop (Windows / macOS) or Docker Engine with the Compose plugin (Linux)
- For running the unit tests or `apply_zoom.py` outside Docker: Python 3.9+, and ffmpeg for actual rendering

## Setup

Copy the environment template and set your database password and video link secret.

```bash
# Windows
copy .env.example .env
# macOS / Linux
cp .env.example .env
```

```
DB_NAME=videos
DB_USER=video_user
DB_PASSWORD=change_me
VIDEO_LINK_SECRET=<your randomly generated secret>
VIDEO_BASE_URL=http://localhost:8000

DEEPSEEK_API_KEY=
DEEPSEEK_MODEL=deepseek-chat
```

Generate the link secret with `python -c "import secrets; print(secrets.token_hex(32))"`
and put the generated value into `.env`. Docker Compose reads the environment
file and requires both `DB_PASSWORD` and `VIDEO_LINK_SECRET`.

`DEEPSEEK_API_KEY` is needed only by `enrich_companies.py`. Put the key you were given into `.env`, never into the code. `.env` is listed in `.gitignore` and `.dockerignore`, so it is neither committed nor copied into the image.

## Usage

```bash
docker compose up --build
```

The first build takes a few minutes. The service is ready when the log shows:

```
web-1     | ... AH00489: Apache/2.4.x (Debian) mod_wsgi/x.x Python/3.12 configured -- resuming normal operations
worker-1  | ... worker INFO Worker started (uploads: /app/uploads, ffmpeg: ffmpeg)
```

### Record and upload with the client

From the [client repository](https://github.com/Vu1ture1/BrowserTesterTask):

```bash
python capture_video.py --server http://127.0.0.1:8000
```

```
C:\BrowserTesterTask\video\Acme GmbH.webm
Uploaded: http://127.0.0.1:8000/media/Acme_GmbH.webm
Zoomed: http://127.0.0.1:8000/media/zoomed/Acme_GmbH.webm
```

The client uploads `Acme GmbH.zoom.json` together with the video, waits for the worker and previews the zoomed copy.

### Upload manually

On Windows PowerShell use `curl.exe`:

```bash
# Plain upload
curl -F "file=@Acme GmbH.webm" -F "company_name=ACME GmbH" http://127.0.0.1:8000/upload

# Upload with zoom events: the worker renders a zoomed copy
curl -F "file=@Acme GmbH.webm" -F "zoom=@Acme GmbH.zoom.json" -F "company_name=ACME GmbH" http://127.0.0.1:8000/upload

# Poll until zoom_status is "done"
curl "http://127.0.0.1:8000/get_video_url?company_name=ACME%20GmbH"
```

### Useful commands

| Command | Action |
|---|---|
| `docker compose up -d --build` | Start in the background |
| `docker compose logs -f web` | Apache access log and application messages |
| `docker compose logs -f worker` | Zoom jobs: `Processing #id`, `Done #id ... -> url`, `Failed #id ...` |
| `docker compose ps` | Container status (`db` should be `healthy`) |
| `docker compose exec web curl http://localhost/` | Check the service from inside the container |
| `docker compose exec worker ffmpeg -version` | Check that ffmpeg is installed in the image |
| `docker compose down` | Stop and remove containers; data and videos are kept |
| `docker compose down -v` | Stop and also delete all data and videos |

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/upload` | UploadVideo: multipart form with `file`, `company_name` and optional `zoom` (the `<video>.zoom.json` sidecar) |
| `GET` | `/get_video_url?company_name=<name>` | GetVideoURL, plus zoom status and the zoomed video URL |
| `POST` | `/jobs/<id>/process` | Queues the zoom processing of video `<id>` again (e.g. after a failure) |
| `GET`, `HEAD` | `/media/<filename>` | Serves an uploaded video (supports seeking) |
| `GET`, `HEAD` | `/media/zoomed/<filename>` | Serves a zoomed video |
| `GET` | `/videos` | Lists all records |
| `GET` | `/watch?id=<token>` | HTML5 player for the requested company |
| `POST` | `/watch_progress` | Record view time using JSON `token` and `seconds` |
| `GET` | `/upload_companies` | HTML form for uploading a companies CSV |
| `POST` | `/upload_companies` | Imports / upserts a companies CSV (multipart field `file`) |
| `GET` | `/companies[?status=N\|pending]` | All companies as JSON, optionally filtered by status |
| `GET` | `/companies/<company_name>` | One company with the extracted fields, 404 if unknown |

The company endpoints are described in [Companies and Impressum extraction](#companies-and-impressum-extraction).

`/upload` and `/get_video_url` return:

```json
{
  "company_name": "ACME GmbH",
  "video_url": "http://127.0.0.1:8000/media/ACME_GmbH.webm",
  "zoom_status": "done",
  "processed_video_url": "http://127.0.0.1:8000/media/zoomed/ACME_GmbH.webm"
}
```

| `zoom_status` | Meaning |
|---|---|
| `none` | Uploaded without a `zoom` sidecar; nothing to process |
| `pending` | Waiting for the worker |
| `processing` | The worker is rendering it |
| `done` | `processed_video_url` is ready |
| `failed` | Rendering failed; the reason is in `zoom_error` (retry with `POST /jobs/<id>/process`) |

Errors return `{"error": "..."}` with one of these statuses:

- `400`: a field is missing or empty, or the `zoom` sidecar is invalid;
- `404`: unknown company or video id;
- `409`: `/jobs/<id>/process` on a video without zoom events, or one that is already being processed.

Re-uploading the same `company_name` replaces the file and updates the existing record; no duplicate rows are created. The old zoomed copy is deleted, and the video is processed again if the new upload has a `zoom` sidecar.

## Zoom post-processing

### Sidecar format

The client writes `<video>.zoom.json` next to the recording when at least one zoom event was marked:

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

- `t`: seconds since the video start;
- `x`, `y`: mouse position in viewport pixels;
- `type`: `in` starts the zoom-in, `out` starts the zoom-out.

Missing settings fall back to the values above. Events without `type` (old sidecars) alternate `in` / `out` in time order, like F5 presses.

### apply_zoom.py

Renders the sidecar into a new `.webm` (VP9, same resolution as the input). It is used by the worker and also works as a standalone tool:

```bash
python apply_zoom.py --video video/ACME_GmbH.webm            # -> video/ACME_GmbH.zoomed.webm
python apply_zoom.py --video video/ACME_GmbH.webm --dry-run  # print the ffmpeg command, don't encode
```

| Option | Meaning |
|---|---|
| `--video PATH` | Input video (required) |
| `--sidecar PATH` | Zoom events; default `<video>.zoom.json` |
| `--output PATH` | Output video; default `<video>.zoomed.webm` |
| `--ffmpeg PATH` | ffmpeg binary if it is not on `PATH` (`ffprobe` is looked up next to it) |
| `--dry-run` | Print the ffmpeg command without encoding |

How the zoom is computed:

1. **Pairs.** Each `in` is paired with the next `out`: zoom-in (ramp) → hold until `out` → zoom-out (ramp).
   - Several pairs are supported.
   - An `in` without an `out` holds the zoom to the end of the video.
   - A repeated `in` while zoomed and an `out` without an `in` are ignored.
   - A pair that would overlap the previous zoom-out is moved after it.
2. **Easing.** The zoom level goes 1 → `zoom_factor` → 1 along a cosine ease-in/ease-out curve over `ramp_sec`, so it starts and stops smoothly instead of linearly.
3. **Coordinates.** Mouse pixels map to video pixels as `x * video_width / viewport_width`. The client records with `record_video_size == viewport`, so this is 1:1.
4. **Crop.** The visible region is `iw/zoom × ih/zoom`, centred on the mouse point and kept inside the frame: `x = clip(px − iw/(2·zoom), 0, iw − iw/zoom)`, and the same for `y`.
5. **ffmpeg.** The filter chain is `fps=25` → `scale` ×4 → `zoompan` → `format=yuv420p`.
   - `fps=25`: Playwright records with a variable frame rate.
   - `scale` ×4: `zoompan` crops at whole pixels; the upscale removes the jitter this causes during slow zooms.
   - `zoompan`: evaluates the same zoom and crop formulas per frame and outputs the input resolution.
6. **No events.** The video is copied unchanged and ffmpeg is not called.

The output is written to `<output>.part` and renamed when ffmpeg finishes, so a half-written file is never served (Apache returns 404 for `*.part`).

### Worker

`worker.py` runs in its own container from the same image (as `www-data`) and shares the `uploads` volume with `web`:

1. Every 2 seconds it takes the oldest `pending` video with `UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1)`, so several workers never take the same job.
2. It writes `zoom_events` to a temporary sidecar and calls `apply_zoom.apply_zoom()`. The result goes to `/app/uploads/zoomed/<same file name>`.
3. It stores `processed_video_url`, `processed_file_path`, `processed_at` and `zoom_status = 'done'`, or `failed` with `zoom_error`.

It also handles these cases:
- **Re-upload during processing.** If the video was re-uploaded, the stale result is not saved; the new upload is already `pending`.
- **Stop.** On `docker compose stop` (SIGTERM) the current job goes back to `pending`.
- **Stuck jobs.** A job left in `processing` for more than 15 minutes (worker killed) is taken again.

| Environment variable | Default | Meaning |
|---|---|---|
| `WORKER_POLL_SECONDS` | `2` | Pause between queue checks when it is empty |
| `WORKER_STALE_MINUTES` | `15` | When a `processing` job counts as abandoned |
| `FFMPEG` | `ffmpeg` | ffmpeg binary |

## Companies and Impressum extraction

Two separate steps:

```
1. Import (web service, any time, free)
   companies.csv ──► POST /upload_companies ──► companies table (status = NULL)
   Only copies the CSV into PostgreSQL; no website is opened, DeepSeek is not called.

2. Enrichment (run manually: docker compose run --rm enrich)
   for each company in the table that is not OK yet:
     web ──► home page ──► Impressum link ──► visible text ──► cut to the legal block
         ──► DeepSeek ──► JSON ──► extracted columns + status
```

Enrichment **never starts by itself**: not after an upload and not on a schedule. It is a standalone program, as the task requires. It runs when you start it, processes the selected companies and exits. Uploading a CSV therefore costs no tokens. You decide when to spend them, and re-running skips companies that are already OK.

```bash
docker compose up -d --build                                        # web, worker, db
curl -F "file=@companies.csv" http://127.0.0.1:8000/upload_companies  # or the form in a browser
docker compose run --rm enrich                                      # sites + DeepSeek -> database
curl http://127.0.0.1:8000/companies                                # results
```

### 1. Import the CSV

The format is UTF-8 (with or without BOM), delimiter `;`, field qualifier `"`. It is the recorder input format plus a `Web` column; `Company Name` and `Web` are required columns. See [companies.csv](companies.csv):

```
URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web
https://duckduckgo.com;nutrimmun GmbH;German;Germany;48155;Münster;Am Mittelhafen;56;nutrimmun.de
```

Open http://127.0.0.1:8000/upload_companies in a browser, choose the file and press **Upload**, or use curl:

```bash
curl -F "file=@companies.csv" http://127.0.0.1:8000/upload_companies
# {"imported": 5, "updated": 0, "total_rows": 5, "skipped": 0}
```

- **Upsert.** Each row is upserted by `company_name` with `INSERT ... ON CONFLICT (company_name) DO UPDATE`. `imported` counts new rows and `updated` counts existing ones (`RETURNING xmax = 0`). Rows without a company name are counted in `skipped`.
- **Re-import is safe.** It updates only the CSV columns (`language`, `country`, `postcode`, `city`, `street`, `house_no`, `web`). `status` and all extracted fields are left untouched, and no duplicate rows are created.
- **`Web` is stored as given.** A value like `www.example.de` is normalized only when the enrichment script fetches it.
- **Errors return `400`:** a missing file, an empty or non-UTF-8 file, or a header without `Company Name` / `Web`.

Read the data back:

```bash
curl http://127.0.0.1:8000/companies              # all companies
curl http://127.0.0.1:8000/companies?status=0     # only OK; ?status=pending = not processed yet
curl "http://127.0.0.1:8000/companies/Barolo%20%26%20Champagne%20GbR"
```

Each row contains all table columns (`raw_json` as an object) plus `status_name`.

### 2. Run the enrichment

```bash
docker compose run --rm enrich                          # all companies that are not OK yet
docker compose run --rm enrich --company "nutrimmun GmbH"
docker compose run --rm enrich --limit 10 --status 4    # retry up to 10 companies that had an ERROR
```

| Option | Meaning |
|---|---|
| `--company NAME` | Only this company, whatever its status |
| `--limit N` | At most N companies |
| `--status N` | Only rows with this status (`pending` = not processed yet). Default: `status IS NULL OR status <> 0`, so OK rows are skipped and the script can be re-run safely |

The script connects with the same `DB_*` variables as the web service and creates the `companies` table if needed. It reads `DEEPSEEK_API_KEY` from the environment, falling back to `.env`. It processes the companies in `id` order, with a 1 s pause between them (`REQUEST_DELAY`).

Output from a run of the sample CSV:

```
INFO [1] nutrimmun GmbH (nutrimmun.de)
INFO   Impressum: https://nutrimmun.de/impressum/
INFO   Text: 4954 chars (~1238 tokens) -> 491 chars (~122 tokens), -91% [sandwich+snippets]
INFO   DeepSeek: 517 prompt tokens (128 cached), 116 completion tokens, 1 call(s)
INFO   -> OK (0)
INFO [2] Barolo & Champagne GbR (baroloandchampagne.com)
INFO   Impressum: https://www.baroloandchampagne.com/impressum
INFO   Text: 8990 chars (~2247 tokens) -> 383 chars (~95 tokens), -96% [sandwich]
INFO   DeepSeek: 490 prompt tokens (128 cached), 100 completion tokens, 1 call(s)
INFO   -> OK (0)
WARNING   -> NO_IMPRESSUM_LINK_FOUND (1): no Impressum/Imprint link on https://example.com/
INFO   -> NO_WEBSITE (5): web is empty
WARNING   -> ERROR (4): ConnectionError: ... Failed to resolve 'unreachable.invalid' ...
INFO Done: 2 OK, 1 NO_IMPRESSUM_LINK_FOUND, 1 ERROR, 1 NO_WEBSITE
INFO Impressum text: ~3485 tokens -> ~217 tokens sent (-94%); DeepSeek used 1007 prompt + 216 completion tokens
```

The `prompt tokens` reported by DeepSeek include the fixed system prompt, about 390 tokens. DeepSeek caches its start (`cached`), and cached tokens are cheaper.

The resulting rows:

| | nutrimmun GmbH | Barolo & Champagne GbR |
|---|---|---|
| `legal_name` | nutrimmun GmbH | Barolo & Champagne GbR |
| `postal_address` | Am Mittelhafen 56, 48155 Münster, Deutschland | Diegelsbergerstr. 24, 73061 Ebersbach, Deutschland |
| `handelsregister` | HRB 6160 | — |
| `vat_number` | DE 217 733 235 | DE316472128 |
| `phone` | +49 251 135 66-0 | +49 151 52700170 |
| `email` | info@nutrimmun.de | ce@baroloandchampagne.com |
| `responsible_person` | Sabine Harders | Claus Esslinger, Fabian Kehle |

### Status codes

Defined once as `impressum.Status` (`IntEnum`):

| `status` | Name | Meaning |
|---|---|---|
| `NULL` | (pending) | Imported, not processed yet |
| `0` | `OK` | Fields detected and the address is complete |
| `1` | `NO_IMPRESSUM_LINK_FOUND` | The home page has no Impressum/Imprint link (the home page URL is logged) |
| `2` | `PARSING_FAILED` | No field detected: empty JSON, all values null, or no JSON even after retries |
| `3` | `ADDRESS_INCOMPLETE` | Some fields detected, but street / house_no / postcode / city are not all filled (country is optional) |
| `4` | `ERROR` | Network error, HTTP 4xx/5xx or DeepSeek API error; logged, and the batch continues |
| `5` | `NO_WEBSITE` | `web` is empty |

For statuses 0, 2 and 3 all extracted columns, `impressum_url` and `raw_json` are written. For 1, 4 and 5 only `status` (and `impressum_url`, if it was already found) changes, so data from an earlier successful run is not wiped by a temporary network error.

### How a company is processed

1. **URL.** An empty `web` gives status 5. A URL without a scheme gets `https://`.
2. **Impressum link.** The home page is fetched with `requests`, a browser `User-Agent` and a 20 s timeout. The script looks for an `<a>` whose visible text is `impressum` / `imprint`, ignoring case, spaces and punctuation. If there is none, it takes an `<a>` whose `href` contains one of these words. Relative links are resolved with `urljoin` (and `<base href>`). No link gives status 1.
3. **Visible text.** The script removes `script`, `style`, `noscript`, `svg`, `nav`, `header`, `footer` and `form`, then calls `get_text` and normalizes whitespace, one line per block element. Two extras:
   - **Hidden e-mails.** E-mails hidden by Cloudflare (`[email protected]`) are decoded, so the real address is not lost. nutrimmun.de uses this.
   - **Footer fallback.** If the text without header/footer has no legal data at all, the text including them is used (some sites put the Impressum data into the footer).
4. **Token optimization:** see below.
5. **DeepSeek.** The request goes to `POST https://api.deepseek.com/chat/completions` with:
   - the system prompt from the task, which says "JSON" and contains the exact schema;
   - `response_format: {"type": "json_object"}`, `max_tokens: 1024`, `temperature: 0`.

   Retries:
   - blank or non-JSON content is retried up to 3 times with backoff (2 s, 4 s);
   - HTTP 429/5xx and network errors are retried too;
   - other HTTP errors (401, 402 …) fail immediately.

   The JSON is validated with `json.loads`. Missing keys and junk values (`""`, `"null"`, `"n/a"`) are tolerated and become `null`.
6. **Saving.** The status is decided as listed above. The JSON maps to the columns like this:
   - `legal_name` ← `company_name` (falls back to the CSV name);
   - `postal_address` ← the address joined into one string: `street house_no, postcode city, country`;
   - `handelsregister`, `vat_number`, `phone`, `email`, `responsible_person` ← the JSON fields of the same name;
   - `raw_json` ← the whole parsed JSON object.

### Token optimization

An Impressum page is mostly noise. On baroloandchampagne.com, 150 of the 229 text lines are the shop menu, and the legal data is followed by about 5 000 characters of disclaimer. The legal data itself is a short, contiguous block of short lines. The optimizer (`impressum.optimize_text`) keeps only that block.

| Setting | Default | Meaning |
|---|---|---|
| `MIN_OPTIMIZE_CHARS` | `1500` | Text up to this length is sent unchanged |
| `MAX_TEXT_CHARS` | `8000` (≈ 2000 tokens) | Hard budget: nothing longer is ever sent |
| `TAIL_CHARS` (M) | `400` | At most this much is kept after the last data point |

Both thresholds can be changed with environment variables of the same name. The task's example uses one 8000-character threshold. Here it is split in two, because a typical legal block is 300–1000 characters: even a 5 000-character page (nutrimmun.de) is about 90% noise and worth cutting. Tokens are estimated as `len(text) // 4`.

How the cut points are found:

1. **Boilerplate lines are dropped.** These are short lines with cookie / Datenschutz / AGB / Warenkorb / Menü / © / "springen" / language names, and symbol-only lines (`®`, `|`). Repeated `Impressum` lines are dropped too; the last one is kept, because menu items come first and the page heading comes right before the data. Lines that contain legal data are never dropped.
2. **Strong data points are located.** Each has a regex:
   - **phone:** `+49` / `0049` followed by digits. The `0049` inside an IBAN is ignored.
   - **VAT:** `DE` + 9 digits, also when written with spaces (`DE 217 733 235`, as on nutrimmun.de; the plain `DE\s?\d{9}` would miss it).
   - **e-mail.**
   - **register:** `HRB`/`HRA` + number, `Registergericht`, `Amtsgericht`, `Handelsregister`.
   - **responsibility:** `Verantwortlich`, `Inhaltlich verantwortlich`, `Vertreten durch`, `Geschäftsführer`, `Gesellschafter`, `Inhaber`, `Vorstand`, `V.i.S.d.P.`. Lower-case "verantwortlich" in disclaimer prose ("sind wir … verantwortlich") deliberately does not match.
3. **The legal block is the densest group of data points.** Points less than 600 characters apart form a group. The group with the most different kinds of data wins. This also handles pages where the disclaimer mentions an e-mail address again far below.
4. **Head cut:** the last heading before the block that starts a line: `Impressum`, `Imprint`, `Angaben gemäß § 5 TMG/DDG`, `Anbieter`, `Diensteanbieter`. A heading line right above it, such as `Impressum` above `Anbieter`, is kept too. The company name and address usually sit between the heading and the first data point, so they are kept. Without a heading within 1500 characters, 300 characters before the first data point are kept instead.
5. **Tail cut:** the end of the line with the last data point. After it, the script keeps short lines (bank details, a second address) until it reaches one of these:
   - a prose line (≥ 120 characters);
   - a section heading (`Haftung`, `Urheberrecht`, `Datenschutz`, `Streitbeilegung`, `Bildnachweis`, …);
   - `TAIL_CHARS` characters.

   Legal data is short key/value lines, while disclaimers are long prose. So the cut usually lands exactly where the disclaimer starts, earlier than the fixed +400.
6. **Snippets.** If a kind of data occurs only outside the block, its line is appended after `...`. On nutrimmun.de the only `+49` number is in a contact sentence at the very end of the page.
7. **Verification.** If the page has a heading before the block but the cut lost it, the cut is extended to the heading, or the whole text is used if that would exceed the budget. A cut without any data point falls back to the whole text.
8. **Budget.** A result longer than `MAX_TEXT_CHARS` is reduced in two steps:
   - first to lines with a known key (Straße, Tel, E-Mail, USt, HRB, GmbH, a postcode, …) ±1 line;
   - then, as a last resort, to the first and last 4000 characters.

The strategy that was used is logged per company, for example `sandwich`, `sandwich+snippets`, `fallback-whole` or `no-signals+window`.

What DeepSeek receives for baroloandchampagne.com (383 of 8990 characters):

```
Impressum
Anbieter
Barolo & Champagne GbR
Gesellschafter: Claus Esslinger, Fabian Kehle
Diegelsbergerstr. 24 | 73061 Ebersbach | Deutschland
Mobil: 0151 - 5270 0170
Kontakt: ce@baroloandchampagne.com
USt-IDNr.: DE316472128
Bankverbindungen:
Barolo & Champagne GbR
IBAN: DE03 6105 0000 0049 0838 82
BIC: GOPSDE6GXXX
Kreissparkasse Göppingen
Paypal ME:
www.paypal.me/baroloandchampagne
```

| Environment variable | Default | Meaning |
|---|---|---|
| `DEEPSEEK_API_KEY` | — | Required |
| `DEEPSEEK_MODEL` | `deepseek-chat` | Model (stable alias; `GET /models` also lists `deepseek-flash` and `deepseek-v4-pro`) |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | API base URL |
| `MIN_OPTIMIZE_CHARS`, `MAX_TEXT_CHARS` | `1500`, `8000` | Optimizer thresholds |
| `HTTP_TIMEOUT` | `20` | Timeout for fetching web pages, seconds |
| `REQUEST_DELAY` | `1` | Pause between companies, seconds |

Pages that build their footer with JavaScript are not supported, so their Impressum link is not found (status 1). The task allows Playwright as a fallback for this case, but it is not included here, to keep the image small.

## Desktop recorder

Run `docker compose up -d --build` to start the upload service and database. PostgreSQL is published on `127.0.0.1:5433` for the host-side Python recorder. Set `DB_HOST_PORT` in this project's `.env` to choose a different host port, and use that value as `DB_PORT` in the client. The containers use `db:5432`.

The client reads companies and writes missing address details through PostgreSQL. `POST /upload` stores the WebM and its URL in `videos`. See the [client setup and sample run](../BrowserTesterTask/README.md#task-5-record-qwfv-on-magento-checkout).

## Task 6 - Shareable video player

Set `VIDEO_LINK_SECRET` in `.env` to a long random value generated once with
`python -c "import secrets; print(secrets.token_hex(32))"`. Keep the secret
private. Set `VIDEO_BASE_URL` to the public address where recipients can reach
this service (use `http://localhost:8000` for local testing).

Rebuild and start the existing stack. PostgreSQL adds `link_token` and
`video_opened` to existing companies automatically.

```powershell
docker compose up -d --build
docker compose exec web python make_video_links.py --company "Rupp Landhandel"
docker compose exec web python make_video_links.py
docker compose exec web python make_video_links.py --base-url http://localhost:8000 --force
```

The generator issues HMAC-SHA256 links for companies whose `company_name`
also has a non-empty `videos.video_url`. Existing tokens are skipped on
ordinary runs. Use `--force` to print and regenerate links with the current
secret. After rotating the secret, run `--force` for all companies to replace
their previous tokens.

Open a printed `/watch?id=...` link in the browser. It selects the company's
uploaded video and provides native play, pause and seek controls. The page
measures real playback time and reports it on playback completion or tab close.
The server ignores views of five seconds or less. Longer views are stored as
completed whole seconds in `companies.video_opened`, and PostgreSQL keeps the
maximum (the value is capped at 24 hours). At the end, the page displays
**Try our Demo Shop** linking to the QAddress demo site.

The existing `/companies` endpoints expose `video_opened` for inspection.
Share tokens are only printed by the generator. `/watch` returns HTTP 400 when
the token is missing and HTTP 404 for an unknown link or unavailable video.
Stored local media URLs can also be played from the public watch host.
The existing Apache media alias supports Range requests, including seeking.

Run the Task 6 integration tests against the running Compose stack with
`python -m pytest tests/test_watch_integration.py -q`. To run the browser
test too, install Playwright and its Chromium browser in the test environment
(`pip install playwright` and `python -m playwright install chromium`).

The share links protect against guessing neighbouring company IDs. A deployment
that exposes the original administrative endpoints and direct media URLs also
makes that older functionality available to visitors.

## Batch orchestration

The [desktop orchestrator](../BrowserTesterTask/README.md#task-7---company-to-watch-link)
uses the existing upload, enrichment and link tools. Run it in the client project
with the same database configuration and local access to both repositories.
The migration in `schema.sql` adds `pipeline_state` for the latest company/stage
status, timestamps, failure and JSON details, and `pipeline_runs` for batch history.
A dependency failure is stored as `skipped` with `detail.reason = 'blocked'`.
The original `companies.status` codes still describe address extraction.

```sql
SELECT c.company_name, s.stage, s.status, s.detail, s.error
FROM pipeline_state s JOIN companies c ON c.id = s.company_id
ORDER BY c.id, s.id;

SELECT id, started_at, finished_at, status, total, summary
FROM pipeline_runs ORDER BY id DESC LIMIT 10;
```

## How the web service works

- **Apache + mod_wsgi.** `apache/video_service.conf` defines the VirtualHost.
  - Requests to `/media/` (including `/media/zoomed/`) are served by Apache directly from `/app/uploads`, with Range support. Half-written `*.part` files return 404.
  - Everything else goes through `WSGIScriptAlias` to `web_service.wsgi`, which exposes the Flask app as `application`. The app runs in two mod_wsgi daemon processes as `www-data`.
- **mod_wsgi build.** The Dockerfile installs `mod-wsgi` with pip and registers it with `mod_wsgi-express module-config`, so the module always matches the image's Python.
- **ffmpeg.** Installed from Debian packages in the same image; only the worker uses it.
- **Waiting for the database.** Compose starts `web` and `worker` only when `db` is healthy (`pg_isready`). In addition, `init_db()` retries the connection up to 30 times, 2 seconds apart, so the services do not crash if the database is restarted or slow.
- **Configuration.** Connection settings come only from the environment: `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`.

## Storage

Videos are stored as files in the `uploads` volume; the database keeps the paths, URLs and zoom state. The table is created on first start. The zoom columns are added with `ADD COLUMN IF NOT EXISTS`, so a database from the previous version is upgraded in place.

```sql
CREATE TABLE IF NOT EXISTS videos (
    id                  SERIAL      PRIMARY KEY,
    company_name        TEXT        NOT NULL UNIQUE,
    file_path           TEXT        NOT NULL,  -- absolute path to the original video
    video_url           TEXT        NOT NULL,  -- public URL to the original video
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    zoom_events         JSONB,                 -- uploaded sidecar (NULL = no zoom)
    zoom_status         TEXT        NOT NULL DEFAULT 'none',
    zoom_error          TEXT,
    zoom_started_at     TIMESTAMPTZ,
    processed_file_path TEXT,                  -- /app/uploads/zoomed/<file>
    processed_video_url TEXT,                  -- public URL to the zoomed video
    processed_at        TIMESTAMPTZ
);
```

The `companies` table is defined in [schema.sql](schema.sql) (`CREATE TABLE IF NOT EXISTS`, plus an index on `status`). Both `web_service.py` and `enrich_companies.py` run it on start.

File names are derived from the company name: characters other than `A-Z a-z 0-9 . _ -` become `_`, so `ACME GmbH` is saved as `ACME_GmbH.webm` and its zoomed copy as `zoomed/ACME_GmbH.webm`. If two different companies map to the same name, the second one gets a short hash suffix.

The video URL is built from the address of the incoming request, so it works both locally and from other machines on the network.

## Tests

Unit tests for the zoom logic don't need ffmpeg or Docker. They cover:
- ramp frames and easing;
- in/out pairing, multiple pairs, and an open-ended zoom held to the end;
- centring on the mouse point and clamping to the frame;
- viewport → video mapping;
- sidecar parsing, including old sidecars without `type`;
- the "no events → copy unchanged" path, `--dry-run`, and a missing ffmpeg.

The ffmpeg `z`, `x` and `y` expressions are evaluated in Python and compared frame by frame with the reference math.

```bash
pip install pytest
python -m pytest -v tests/test_apply_zoom.py
```

Integration tests (`tests/test_docker_integration.py`) run against the running Docker stack. They check:
- ffmpeg with `libvpx-vp9` and `zoompan` is installed in the `web` and `worker` containers, and the worker runs as `www-data`;
- an upload with a sidecar goes `pending` → `done`, and the row in PostgreSQL holds the events and `processed_video_url`;
- Apache serves the zoomed video with Range support; it is VP9 1280×720 with the original duration, and the original is unchanged;
- the zoomed frames match the original before the first zoom and differ while zoomed, including the open-ended zoom at the end (SSIM);
- empty events give an identical copy, and old sidecars without `type` work;
- an upload without zoom stays `none`, and a re-upload removes the old zoomed copy;
- an invalid sidecar gives 400, a broken video gives `failed` with an error, and `POST /jobs/<id>/process` re-runs a job.

The test video is generated by ffmpeg inside the image, so no media files are needed. Test rows and files are deleted afterwards. If the service is not running, these tests are skipped.

Unit tests for the Impressum extraction (`tests/test_impressum.py`) need no network, database or API key. HTTP and DeepSeek are replaced by fakes. They cover:
- URL normalization and link finding (text, href fallback, relative links, `<base>`);
- visible-text extraction and Cloudflare e-mail decoding;
- the data-point regexes;
- every optimizer path: unchanged, sandwich, tail cut, snippets, nearest heading, no heading, window;
- the DeepSeek request format, retries on blank/non-JSON output and on 429/5xx, and API errors;
- status decisions and DB mapping;
- `enrich()` for statuses 0–5.

Integration tests for companies (`tests/test_companies_integration.py`) use the running stack:
- the upload form;
- import and idempotent re-import, which does not overwrite status or extracted fields;
- list, filter and 404/400 errors;
- `docker compose run enrich` for a company without a website (5) and an unreachable one (4).

These cases never reach DeepSeek, so the tests use no tokens.

```bash
docker compose up -d --build
pip install pytest requests beautifulsoup4 lxml psycopg2
python -m pytest -v tests              # unit + integration (~1 min)
```

Set `ZOOM_TEST_SERVER` to test a service at another address (default `http://127.0.0.1:8000`).

## Project files

| File | Purpose |
|---|---|
| `Dockerfile` | Builds the Apache + mod_wsgi + Flask + ffmpeg image |
| `docker-compose.yml` | Services `web`, `worker` and `db`, volumes, healthcheck |
| `web_service.py` | Flask application (PostgreSQL via psycopg2) |
| `web_service.wsgi` | mod_wsgi entry point |
| `make_video_links.py` | Generate and store shareable company links |
| `templates/watch.html` | HTML5 player, view tracking and end screen |
| `worker.py` | Background zoom worker |
| `apply_zoom.py` | Zoom post-processing with ffmpeg `zoompan` (also a CLI tool) |
| `schema.sql` | `companies` table |
| `impressum.py` | Status codes, link finding, text extraction, token optimization, DeepSeek client |
| `enrich_companies.py` | Enrichment script (CLI) |
| `companies.csv` | Sample companies CSV |
| `tests/test_apply_zoom.py` | pytest unit tests for the zoom logic |
| `tests/test_docker_integration.py` | pytest integration tests for the Docker stack |
| `tests/test_impressum.py` | pytest unit tests for the Impressum extraction |
| `tests/test_companies_integration.py` | pytest integration tests for the company endpoints and the enrichment script |
| `tests/test_watch_integration.py` | Task 6 link, progress and playback tests (browser test uses Playwright) |
| `apache/video_service.conf` | Apache VirtualHost |
| `requirements.txt` | Python dependencies (`mod-wsgi` is installed only on Linux) |
| `.env.example` | Template for `.env` with database settings and the DeepSeek key |

## Running without Docker (development)

With a local PostgreSQL, the app can also run on Flask's development server:

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
$env:DB_NAME = "videos"; $env:DB_USER = "video_user"; $env:DB_PASSWORD = "..."
python web_service.py      # web service on 0.0.0.0:8000 (FLASK_HOST / FLASK_PORT to change)
python worker.py           # in a second terminal; needs ffmpeg on PATH or FFMPEG=<path>
python enrich_companies.py # Impressum extraction; reads DEEPSEEK_API_KEY from the environment or .env
```

The Compose stack publishes PostgreSQL on localhost at `DB_HOST_PORT` (5433 by default).
Run the enrichment job inside Docker with `docker compose run --rm enrich`.
