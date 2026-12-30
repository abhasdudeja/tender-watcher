# TenderWatch

Crawls government procurement portals on a schedule, stores every tender it has ever seen as
Parquet in git, and serves a fast client-side search as a static site. No database, no server:
GitHub Actions runs the crawlers (one job per portal, in parallel), GitHub Pages hosts the site.

```
sources.yaml                      which portals to crawl (base URL + parser type)
crawler/                          Python crawler  (python -m crawler.run)
data/<slug>/<org>-<hash>.parquet  every tender ever seen, one shard per organisation  <- source of truth
data/<slug>/_meta.json            storage format version of that source
data/<slug>/_status.json          outcome of that source's last crawl
data/_legacy/<slug>.jsonl         pre-Parquet data, kept after a verified migration
docs/                             the static site (GitHub Pages serves this folder)
docs/data/index.json              manifest: per source its counts, state, stats and chunk files (+ orgs.json and presets/, see "The site")
docs/data/index/<slug>-live-N.json    active tenders, loaded lazily by the site
docs/data/index/<slug>-closed-N.json  closed / removed tenders, loaded only on "Show closed"
docs/data/status.json             last crawl status per source (shown on docs/status.html, linked from the site)
docs/map/india-states.json        state boundaries for the map panel (see "The map")
tools/build_map.py                regenerates that file from a boundary GeoJSON
tests/                            parser, storage, migration, index, map-build and crawl-flow tests
```

## Run it locally first

```bash
pip install -r requirements.txt
python -m crawler.run --limit-orgs 3            # smoke test: 3 organisations, with details
python -m crawler.run --org "ANERT" --org "Kerala State Road Transport Corporation"
python -m crawler.run                            # all enabled sources, in parallel (Kerala alone: ~7k tenders, ~2h with details)
python -m crawler.run --no-details               # listing only (~6 min for Kerala)
python -m crawler.run --parallel 2               # at most 2 sources at once (default: all)
python -m crawler.run --force-refresh            # ignore the freshness rules below
python -m crawler.run --show-progress            # live per-source progress of a crawl running in another terminal
python -m crawler.run --index-only               # rebuild docs/data/ from data/, no crawling
python -m http.server -d docs 8000               # open http://localhost:8000
```

If an org parses to 0 rows, re-run with `--dump-html debug/` and look at the saved page: GePNIC
markup varies slightly between portal versions, and `parse_tender_list` in `crawler/gepnic.py`
is header-driven so it is usually a one-line fix.

Tests: `python -m pytest tests`.

## Deploy (zero servers)

1. Push this folder to a new GitHub repo.
2. Settings → Pages → Source: **Deploy from a branch**, branch `main`, folder `/docs`.
3. Settings → Actions → General → Workflow permissions: **Read and write**.
4. Actions → "Crawl tenders" → Run workflow (tick *no_details* for the first run so it finishes
   in minutes). Each source crawls in its own job; a final *publish* job rebuilds the index and
   commits `data/` and `docs/data/` once; Pages redeploys.
5. It then runs once a day (cron 16:30 UTC = 22:00 IST; GitHub often starts it later) by itself. Change the cron in `.github/workflows/crawl.yml`.

**Check after the first Actions run:** portals sometimes block non-Indian IPs. If the log shows
timeouts or "organisation list parsed empty" (but since November 2026 some NIC portals answer "Unauthorised Access" from
anywhere, because they moved to NIC's new interface), run the crawler on a machine in India (your laptop,
a small Indian VPS) and have *it* push to the repo; the site stays on Pages. Nothing else changes.

## Adding a source

GePNIC (NIC) portals — eprocure.gov.in and most state eTenders sites — need only a new block in
`sources.yaml`:

```yaml
  - slug: tamilnadu
    name: Tamil Nadu eTenders
    type: gepnic
    base_url: https://tntenders.gov.in/nicgep/app
    enabled: true
    fetch_details: true
    max_detail_fetches: 8000
    refresh_after_hours: 48
    detail_max_age_days: 14
    delay_seconds: 1.0
```

Other platforms need a small adapter for the shared crawl loop (`crawler/engine.py` documents the
interface: list organisations, walk one, fetch a detail) plus a `crawl_source` and a line in
`crawler/run.py:CRAWLERS`. `crawler/gepnic.py`, `crawler/nprocure.py` and `crawler/epsv2.py` are the examples; the
refresh policy, retention, checkpoints and progress all come from the engine, identically for every
portal type.

### How the GePNIC crawl works

Tenders by Organisation → each org's tender list → each tender's detail page. The portal sends a
whole organisation's tenders in **one response** (paging is client-side only; Local Self
Government Department's ~5,000 tenders are a ~10 MB, ~2 minute response), so listing requests get a
long timeout. All links are tied to a server session (`sp=` tokens); they stay valid for minutes,
and a *Stale Session* page triggers a restart and a re-list of that org. The CAPTCHA only guards the
filter form, which is never used.

The portal's WAF stalls clients whose **TLS fingerprint** is not a browser's (plain `requests`
and curl time out whatever the User-Agent), so HTTP goes through `curl_cffi` impersonating Chrome.

Each organisation is crawled in two phases: **listing** (one request, saved immediately), then
**details** (one request per tender, saved every 50 pages and after each org), so an interruption
loses little and a re-run carries on where it stopped.

Because deep links expire, the site cannot link straight to a tender. **Open portal** opens the
portal home and **Copy Tender ID** puts the ID on the clipboard; the portal's *Search with ID*
box takes it.

### GePNIC portals on NIC's new front end (`type: gepnic2`)

In November 2026 some state GePNIC portals (Meghalaya, Nagaland, Manipur, Arunachal Pradesh, Andaman & Nicobar,
DNH & DD) moved to NIC's new single-page front end; by 17-12-2026 every other GePNIC source had followed (CPPP and all
the state and UT portals except the retired Mizoram board). The old `FrontEnd*` pages now answer "Unauthorised Access", and
the new **Active Tenders** and **Tenders by Organisation** lists need a CAPTCHA. `crawler/gepnic2.py` does not use
those. It reads the CAPTCHA-free organisation-wise page that departments link to from their own websites
(`#/FrontEndLatestActiveTendersOrgwise?org=<name>`), through the same JSON calls that page makes under
`/nggepnic_home_service`: the organisation list, each organisation's tenders (50 a page), and each new tender's
detail. Tender IDs and organisation names are the same as before, so these sources carry on from the old crawl.
**Open portal** goes to the portal's Active Tenders page.

### How the nProcure crawl works (Gujarat state portal)

`tender.nprocure.com` is one portal for ~165 *clients* (departments, boards, municipal corporations,
all Nagarpalikas), ~4,000 active tenders. A client plays the role of a GePNIC organisation:

1. **Client list** — the state home page's dropdown carries, per client, its id, its tender count and
   its own subdomain (e.g. Surat → `smctender.nprocure.com`); clients with 0 tenders are skipped.
2. **Listing** — per client, on its own host: `POST /beforeLoginTenderTableList`, 150 rows per page.
   That page's total equals the dropdown count (the state-level table is ~35 tenders short, so it is
   not used). The request body is encrypted by the portal's own JavaScript with a key it sends in the
   same body (obfuscation, not access control); `crawler/nprocure.py` reproduces it exactly and a test
   pins it to a vector the portal's own CryptoJS decrypts and re-encrypts byte for byte.
3. **Detail** — `POST /view-nit-home` (`_csrf=token&tenderid=<id>`): a plain form, no session needed.

Since 29-12-2026 the detail page asks for a CAPTCHA. The crawler does not try to get past it: it stops asking for details at
the first one, keeps the lists going (they give title, dates and value) and tries again on the next run.

Records match the GePNIC ones (`org` = client, `chain` = `Client||Department`, `value`, `emd`,
`category`, `pub`, `bid_end`, `documents`, …). The detail page also contains a bidder's digital-signature
certificate (a person's name); that table is never stored. The `*.nprocure.com` certificate's
intermediate is missing from the server's chain, so the source sets `extra_ca_certs` (`certs/README.md`).
Cost: ~88 requests for all listings plus one per tender (~4,100 at the 2 s delay ≈ 2.3 h the first time,
then only new/changed tenders). Needs the `cryptography` package for AES.

### How the Bihar crawl works (EPSV2 portal)

`eproc2.bihar.gov.in` runs Beltron/mjunction's "eProc 2.0" (EPSV2). Its open-area tender list is an
AngularJS page; the tenders come from the portal's own JSON API, called with the anonymous guest token that
the page embeds in itself (a ~15 minute JWT, no login). `crawler/epsv2.py` makes the same calls the page does:

1. **Page** — `GET /EPSV2Web/openarea/tenderListingPage.action`: the guest token and the portal's org id.
   The token is renewed automatically when it has under 2.5 minutes left.
2. **Listing** — one `POST /rest/openarea/getTenderList` returns *every* live tender (no paging; ~800 tenders,
   1.3 MB), plus the department and tender-type/category name tables. A **department** plays the role of a GePNIC
   organisation. The id shown on the site is `currentOrgTenderId`; the detail call needs the internal id.
3. **Detail** — `POST /rest/tender/previewTenderByTenderId`: estimated value, EMD, fees, bid/opening/pre-bid
   dates, attachment names (~200 KB of JSON per tender, of which only the useful fields are kept).

Officers' names, contact details and the digital-signature strings in the detail JSON are never stored (the
`authority` field holds the issuing authority's designation). The server omits its certificate's intermediate,
so the source sets `extra_ca_certs: certs/sectigo-ov-r36.pem` (the same one Gujarat uses). Not crawled (yet):
cancelled tenders, the corrigendum list and past tenders; a changed deadline in the listing already triggers a
detail refresh.

### How the Mizoram crawl works (state e-Tender notice board)

NIC's Mizoram portal (`mizoramtenders.gov.in`) puts a CAPTCHA in front of every tender list, so it is
disabled in `sources.yaml` and cannot be crawled. The state also runs its own e-Tender notice board,
`tender.mizoram.gov.in` (source `mizoram-etender`, type `mizoram`). Each notice has a reference, office, notice type,
description, attachment names and three dates (issue, opening, last date); there is no detail page and no value or EMD.

The site used to serve its notices as HTML cards. Since October 2026 `/home` is an empty JavaScript app shell, and the
notices come from the site's own public JSON API, which `crawler/mizoram.py` reads: `GET /api/public/tenders?status=open&order=latest&page=N`
(15 notices a page; only open ones, so usually a single request). Offices play the role of organisations. Notices that
close stay in the store, marked closed, like on every other source. **A board with no open notice answers `total: 0`;
that is a valid result** (`may_be_empty` in the adapter): whatever was open before is kept and marked closed. An answer
that is not the notices list (for example the empty app shell again) fails the run with a clear message and
deactivates nothing.

### How the Telangana and Andhra Pradesh crawls work (Tender Management System portals)

`tender.telangana.gov.in` and `tender.apeprocurement.gov.in` run the same Java platform (pages titled "eProcurement -
Tender Management System"), set up in `sources.yaml` as `type: tms` (`crawler/tms.py`). Their public "Live Tenders"
list needs no login and has no CAPTCHA. The crawler follows the page's own requests:

1. `GET /login.html` for a session cookie and the CSRF token, then `POST /TenderDetailsHome.html` (`hdnType=current`)
   for the list page: its token, the department `<select>`, the table headings and the hidden form every detail view
   posts.
2. `GET /TenderDetailsHomeJson.html?...` pages the list (DataTables parameters, 100 rows per request, sorted by tender
   id so paging is stable; about 2,000 live tenders is ~21 requests). Telangana answers JSON, Andhra Pradesh the same
   JSON Base64-encoded. The columns are found from the table headings (Telangana lists a published date, Andhra
   Pradesh does not). The listing already carries the estimated value, so it is stored without opening any detail page.
3. `POST /ViewTender.html` with the list form plus the three numbers inside the row's `viewBtn(...)` gives the detail
   page: fees, bid security (stored as `emd` when it is an amount), validity, document names and the rest as
   `details`. Contact details (officer, address, phone, e-mail) are never stored; `authority` is the circle / division.

A *department* is an organisation; the row's "Department Name" cell is `<department>-<circle>` and the circle becomes
the second half of `chain`. The portal administrator's own test tenders (department `Eprocadmin`) are skipped. The pages
can encrypt the form fields before posting; the portals accept them plain (the page has that call commented out), so
nothing is encrypted. Detail pages are fetched one at a time (one shared server session). If the session ends, the
crawler logs in again once.

### How the Karnataka crawl works (KPPP)

`kppp.karnataka.gov.in` is a single-page app. Its tender search sits behind a CAPTCHA in the page, but the portal's
owners (the Centre for e-Governance, Karnataka, and KPPP) agreed to the project reading the portal's JSON API
directly, so `type: kppp` (`crawler/kppp.py`) does that, politely (about one request a second). **Keep that
agreement in mind before changing the crawler**: it covers this API at this rate, not a way around the CAPTCHA for
any other portal. The calls (no login, no cookie):

1. `POST /supplier-registration-service/v1/api/portal-service/{,works/,services/}search-eproc-tenders?page=N&size=100`
   with a JSON body (`category`, `status: PUBLISHED`, `tenderType`: OPEN / RESERVED / RESTRICTED, other filters null).
   The answer is a JSON list; the total is in the `X-Total-Count` header. About 3,000 live tenders.
2. `GET .../{nitId}/goods-tender-full-view` (`works-tender-full-view`, `service-tender-full-view`) for the estimated
   value (the list has none), EMD, tender fee, dates and the document names (cut at 200 characters).

A department is an organisation and its office is the second half of `chain`. The row id is `G`/`W`/`S` plus the
internal id; the tender number shown on the site is `ref` (searchable). The officer's name, office and mobile
numbers in the detail JSON are never read or stored.

### How the Chhattisgarh crawl works (CHEPS)

`eproc.cgstate.gov.in/CHEPS` is a classic server-rendered portal. Its home page has a **LOAD LIVE DATA** button, which
the portal's owners (CHiPS) pointed the project to; `type: cheps` (`crawler/cheps.py`) does what that button does and
nothing else: `GET` the home page, take the `loadForm` fields (the page's own security token), `POST` it with
`loadAlldata=Y`. The answer is the same page with a table of every live tender grouped by department (about 570
tenders in one ~2 MB response, 2 requests in all). No login, no CAPTCHA. Each row gives the tender number (`id` and
`ref`), the bid start and due dates, the description (the portal cuts it at about 50 characters), the probable
amount of contract (`value`; "NA" when not stated) and a corrigendum flag. Opening a tender is a different page that
is not part of what the owners pointed to, so no detail pages are read (`fetch_details: false`).

### How the GeM CPPP crawls work (central and state lists) and the duplicate check

GeM republishes the tenders published on the central procurement portal (CPPP) as plain pages: `gem.gov.in/cppp` (about
24,000 live tenders from ~1,900 central organisations: mostly Indian Railways, also CPWD, Military Engineer Services,
BHEL, NTPC ...) and `gem.gov.in/cppp_state` (about 4,900, the tenders of the NIC state portals). Both are sources of
`type: gemcppp` (`crawler/gemcppp.py`): server-rendered tables, newest published first, **10 tenders per page and no page
size or export option** (so a pass is ~2,400 + ~490 requests, about an hour for the central list; the log prints a page
counter every 100 pages and a pass stopped by throttling resumes where it stopped). No login, no CAPTCHA, robots.txt
allows it. GitHub's cloud addresses cannot reach it, so both are `enabled: false` and crawled by `tools/local_crawl.ps1`
(the central list adds about an hour to a local run). **Since late October 2026 GeM has added no new tenders to either
list** (newest published 24-10-2026 central, 29-10-2026 state; checked 25-11-2026): the lists only shrink as tenders
close (1,080 central and 70 state entries), so a pass takes minutes and `local_crawl.ps1` warns about both until GeM
refreshes them. Listing only: closing, opening and published dates, title, reference, organisation, a corrigendum flag and (central)
GeM's availability report id; no value, EMD or detail page. The tender id is the last "/" part of the "Title/Ref.No./Tender Id"
cell: for GePNIC tenders (`2026_PRD_5080689_1`) and railway tenders (8 digits) it is the record id; some systems put `NIL`,
`NULL` or a small number there, so for anything else the id is a hash (organisation, reference, that value, published
date, title start) and tenders never overwrite each other.

**Duplicates.** The state list is ~85% tenders the state sources already hold (same GePNIC id), the central list ~6% (CPPP's own
tenders and a few nProcure ones). Both sources carry `prefer_others: true`: a tender that another source holds too is a
duplicate and is **left out of the site index** (the stored data is not changed; the manifest's `duplicates` says how many).
`crawler/dedupe.py` matches by exact id (for GePNIC ids that is the only rule, because the aggregator's reference is cut
short when it contains "/"; other ids must also agree on the closing day), and for other ids by reference or title plus closing
day. `python -m crawler.run --dedupe-report` prints the overlap per source with examples. The state list also shows gaps in
our own crawls: ~750 tenders only GeM has, mostly West Bengal organisations (Zilla Parishads, Health and Family Welfare ...).

### Parallel crawling

Sources are independent portals, so they run concurrently: one thread each locally, one matrix
job each in CI. Every portal is still hit at its own `delay_seconds` pace (1 request per second
by default); parallelism only overlaps *different* portals, so wall time is the slowest portal,
not the sum. Ctrl-C lets each crawl finish its current request and save.

## Storage

`data/<slug>/` holds one **Parquet** file per organisation (zstd, rows sorted by id), so a source
is split into many modest files and an unchanged organisation is never rewritten (a daily run only
touches shards whose content changed, which keeps git history small). Known fields have typed
columns; `details` is JSON text; anything unexpected goes in an `extra` JSON column, so a round
trip is lossless. `None` values are dropped.

Plain JSONL was human-readable and diffed line by line; Parquet is not. To look at data:

```python
import pyarrow.parquet as pq
pq.read_table("data/kerala/anert-a37c7b.parquet").to_pandas()      # or: .to_pylist()
```

### Migrations (formats never strand your data)

Storage is versioned (`data/<slug>/_meta.json`, `FORMAT_VERSION` in `crawler/store.py`). Older
layouts are migrated forward — currently `data/<slug>.jsonl` → Parquet shards:

```bash
python -m crawler.migrate --dry-run     # verify what would happen, change nothing
python -m crawler.migrate               # migrate every source that still has a .jsonl
```

Also happens automatically the first time a crawl or the index builder opens an old source. The
guarantees: **it never runs while a crawl is active** (a lock file `data/.crawl.lock`, or a legacy
file modified in the last 5 minutes → refused, exit code 2); every record is re-read from the new
files and compared with the original **before anything is replaced** (any difference aborts and
changes nothing); the old file is **moved to `data/_legacy/`, never deleted**. Future formats add a
step in `store.migrate_if_needed`; data written by a *newer* format than the code knows is refused.

## Refresh policy

- **Detail pages** are fetched for a tender when it is **new**, when its **listing changed** since
  we last saw it (closing date, opening date, title, ref, publish date — flagged `needs_details`, so
  an interrupted run still picks it up), or, as a safety net, when its details are older than
  `detail_max_age_days` (default 14, `0` = never). They are *not* re-fetched on a timer.
- An **organisation is re-listed** at most every `refresh_after_hours` (default 48) and is **skipped
  with no request at all** when its listing is fresh, the portal's tender count equals our stored
  active count, and no tender needs details. A count mismatch forces a re-list even inside the window.
- `--force-refresh` ignores all of it.

### Parallel detail fetching

The first crawl of a big source is dominated by detail pages (nProcure answers each one in about 3 s, so
one at a time is ~17 tenders a minute). `detail_workers: N` in a source of `sources.yaml` fetches N detail
pages at once (1 = off, the default; at most 8; every portal type supports it). Safety:

* The session's `delay_seconds` still caps the **start rate** across all workers (1.0 = at most one new
  request a second), so workers only overlap the waiting; they never make the portal see a faster request rate.
* All workers share one cool-down: the first throttled worker stops the others from starting new requests,
  the source waits once (see below), then only the pages that were not fetched are retried.
* Results are applied in order on the main thread, in rounds of 50 pages that are checkpointed as before.

On the GePNIC portals' new front end the tender lists are fetched the same way (`list_workers`, by default the same number).
Uttar Pradesh, which sets the length of a run, also has `refetch_on_date_change: false`: a tender whose dates alone moved
gets them from the list, without a detail request. A document added along with an extension is then only seen at the 14-day refresh.

Start with 2 or 3 and watch for `cooling down` in `--show-progress`; more workers than the portal tolerates
just means more cool-downs.

### Throttling: slow down, back off, probe, retry

If a portal pushes back, the crawler adapts instead of hammering it or failing the run. Three layers:

1. **Slow down.** On every HTTP 429/503 the minimum gap between request starts becomes 1.5x the pace we
   were really keeping (never below `delay_seconds`, at most once a minute, capped at 12 s), and it relaxes
   one step after every 10 quiet minutes. The point is to stay under the portal's limit so it never
   escalates to a hard block.
2. **Back off and probe.** After the short retries in `PortalSession` (3 attempts, 5 s then 10 s apart),
   these count as **throttling**: HTTP 429/503, a timeout after we connected ("Operation timed out ... 0 bytes
   received", the symptom Kerala showed) and a dropped connection. The source then waits **1 minute** and
   retries the same operation (the organisation list, one organisation's listing, or one detail page).
   Still throttled: **2, 4, 8, then 15 minutes** (the cap). If the portal sends `Retry-After` that is
   obeyed instead. After about an hour of waiting in total (`throttle_max_cooldowns` x the cap) the source
   gives up for this run, **keeps everything saved so far** (nothing is deactivated) and the next run resumes.
3. **Learn.** Every 429/503 is recorded with the rate-limit headers and body the portal sent, how many
   requests and seconds passed since the previous one, and the spacing in force; every wait and every
   recovery ("answers again after 3 min") too. They go to `data/<slug>/_throttle.json` (last 3 runs, not
   published); the status keeps `throttle_recoveries` (seconds the portal really needed), `throttled` (waits)
   and `gave_up`. Use them to tune `delay_seconds` and the cap.

Other sources keep crawling meanwhile, and a source in a wait shows as `cooling down until HH:MM (throttled)`
in `--show-progress` (the wait writes a progress heartbeat every 30 s, so it is never flagged `STALE`).

A **host that does not exist** (DNS failure; nProcure still lists clients whose subdomain was removed) is
not a crawl failure: that organisation is skipped with a warning, counted in the status as `orgs_unreachable`,
the run stays `ok`, and the tenders already stored for it stay active (we cannot tell they were removed).
Connection refused or timed out while connecting, a 404 or a 500 are ordinary errors with **no** cool-down.
On nProcure each client is its own host, so a client that stays throttled
is skipped after its cool-downs and the crawl continues; three in a row end the source for this run.
Tune per source in `sources.yaml`: `throttle_probe_minutes` (first wait, default 1), `throttle_cooldown_minutes`
(longest wait, default 15; set both equal for a flat cool-down) and `throttle_max_cooldowns` (default 4;
total patience = this x the longest wait).

### Nothing is ever deleted

A tender missing from a complete, error-free full crawl stays in the data with `active: false`,
`inactive_since`, `last_seen_active` and a `status`:

| status | meaning |
|---|---|
| `active` | on the portal's current listing |
| `closed` | dropped from the listing on/after its closing date (normal expiry) |
| `removed` | dropped *before* its closing date (cancelled, scrapped or moved) |

If it reappears it is reactivated. `--limit-orgs` / `--org` runs and runs with any organisation-level
error never deactivate anything. A failed *detail* page does not count as an error for this purpose:
the listing is intact. The site hides closed tenders by default; **Show closed** loads and shows them.

## The site: lazy loading

The first paint needs about 200 KB (gzipped) instead of every tender. The crawler's last step
(`crawler/index.py`, also `python -m crawler.run --index-only`) writes, under `docs/data/`:

| file | what it is |
|---|---|
| `index.json` | manifest: per source its counts, `stats` (full counts of new / closing soon / recently closed) and chunk files; where the presets and `orgs.json` are |
| `orgs.json` | every organisation (~1,200) with its active / closed counts and the chunk files holding its rows, and the category counts: all filters can be drawn without any tender data |
| `presets/new.json`, `closing.json`, `closed-recent.json` | the landing views, at most 2,000 rows each, most relevant first: published in the last 2 days, deadline in the next 3 days, dropped off the portal in the last 7 days (`truncated` holds the full count when a file was cut) |
| `index/<slug>-live-<n>.json`, `-closed-<n>.json` | the tenders, ≤ 3,000 rows per chunk, organisations kept together so a new tender only changes its own organisation's chunk |
| `status.json` | last crawl status per source |

The site has two tabs. **Map** is the landing tab and needs only the manifest and `status.json` (plus the map
outline): no tender rows are fetched until someone opens **Tenders** (a click on a state opens it, filtered to
that state's source; the list then has a heading with the state, its portal and a "Back to map" button). The address says which tab: `?tab=tenders&...` for the list, a clean address for the map;
links with list filters but no `tab=` still open the list. Crawl status is its own page, `docs/status.html` (one
row per source: result, last crawl, active, listed, new, details fetched, details stored, notes), linked from the tab bar; the main
page only shows a banner when a source's last crawl failed. *Active* and *Details stored* describe the data on the site
now (the index manifest's `active` and `with_details`: active tenders whose detail page is saved; a dash for portals read
from the listing only); *Listed*, *New* and *Details fetched* describe the last crawl only, so *Details fetched* is
normally far below *Active*: a crawl opens a detail page only for new or changed tenders (or details older than
`detail_max_age_days`, 14 by default).

**Searching.** The list opens on *New* (published in the last 2 days), a capped sample of the newest 2,000 rows. Typing
two or more characters of search words widens the view to *All tenders* by itself (the notice above the list says
so, with an *Only new tenders* button to stay inside the view), and clearing the words returns to the view it came from.
Choosing a view button yourself keeps the search inside that view; a notice then says what is being searched and
offers *Search all tenders*. The whole index is about 6 MB gzipped (41 MB raw), fetched in pieces and cached.

The Tenders tab loads `orgs.json`, paints a preset, and fetches chunks only when a view needs
them: an organisation's files, a source's live chunks, or every live chunk for *All tenders* or a search
(with a loading percentage). Closed chunks load only when *Show closed* is on. Search is client-side over
the rows that are loaded. The windows and caps are constants at the top of `crawler/index.py`.

## The map

The site has a map of India: each state or UT is coloured by its active tenders (or new tenders, or those
closing within 48 hours); hovering shows active, new (2 days), closing within 48 hours, the number of
organisations and when it was last crawled; clicking opens the Tenders tab filtered to that state. Small places (Delhi,
Chandigarh, Goa, Puducherry, Dadra & Nagar Haveli and Daman & Diu, Lakshadweep) get round markers so they can
be clicked, and a tile-grid style is the phone, keyboard and screen-reader alternative.

* **Which source is which state** comes from the `state:` key of each block in `sources.yaml` (an ISO 3166-2 code
  such as `IN-KL`, or `central` for the all-India source). The index carries it, so the page hard-codes no slugs;
  a new state source only needs its `state:`. Several sources may share one state (their numbers are summed).
  States without a source are drawn as "not on TenderWatch yet". A portal that cannot be crawled can be hatched as
  "blocked" through the `BLOCKED` table in `docs/app.js` (empty now).
* **Numbers** are in `docs/data/index.json` (`sources[].stats`: `new`, `closing`, `closing48`, `orgs`; `closing48` is
  the deadline within 48 hours, `orgs` the organisations with an active tender).
* **Boundaries** are `docs/map/india-states.json`: simplified SVG paths, 36 units, about 72 KB (25 KB gzipped),
  fetched only when the map is shown. They come from **geoBoundaries India ADM1** (data from DataMeet / the Election
  Commission of India, **CC BY 2.5 India**; the page shows the attribution). Some state lines may predate the latest
  delimitation. Regenerate with the stdlib-only tool, from a downloaded copy of the "simplified" GeoJSON:

  ```bash
  python -I -X utf8 tools/build_map.py geoBoundaries-IND-ADM1_simplified.geojson docs/map/india-states.json
  ```

  India requires the official depiction of its external boundary: check the north and north-east of the map
  (J&K, Ladakh, Arunachal Pradesh) against the official map whenever the boundary file is replaced.

## Crawling from an Indian IP (local runs)

Some portals refuse GitHub's cloud addresses: **Gujarat**, **Andhra Pradesh** and **Chhattisgarh** (the connection
times out), the **Mizoram notice board** (HTTP 403) and the two **GeM CPPP lists** (`gem.gov.in`: the connection
fails). Since 26-11-2026 the NIC GePNIC portals (every state and UT on `nicgep`, plus CPPP) reset the connection and
Karnataka's KPPP times out as well, so only **Bihar** and **Telangana** are still crawled by Actions. They are set to `enabled: false` in `sources.yaml` (with a "local only" comment), so the Actions crawl skips them and keeps their last good data. `enabled: false` does not stop a
local run: a source named with `--source` always runs. Crawl them from a machine on an Indian connection with
`tools/local_crawl.ps1` (a Windows Task Scheduler task named "TenderWatch local crawl" runs it daily at 11:11 through `tools\scheduled_crawl.ps1`, without a Claude session; its output goes to `logs\scheduler.log`; a plain `python -m crawler.run` skips disabled
sources, so name them: `--source gujarat --source andhrapradesh ...`). To move a source back to the cloud, set it to
`enabled: true` and (optionally) remove it from the script's default list.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools\local_crawl.ps1                 # every local-only source
powershell -NoProfile -ExecutionPolicy Bypass -File tools\local_crawl.ps1 -Slugs sikkim -NoPush
```

To stop **one** source of a running crawl and keep what it has gathered, create an empty `.stop` file in its data folder,
for example `New-Item data\uttarpradesh\.stop`. That source finishes its current request, saves and ends, and the crawler
deletes the file. The other sources carry on, and `local_crawl.ps1` publishes everything as usual (the stopped source shows a
`WARN:` line). Its tenders are not marked closed, and the next run picks up where it stopped: organisations finished in
the last 48 hours are skipped and detail pages already fetched are not fetched again. A `.stop` file left from before a run
is removed when that source starts, so it never blocks a later crawl. It is ignored by git.

To follow a running crawl live (the crawler writes to `logs\local-crawl-<time>.log`, so a scheduled run shows nothing on screen),
run `powershell -NoProfile -ExecutionPolicy Bypass -File tools\watch_crawl.ps1`: it redraws every few seconds with the lock and
process state, the progress of each unfinished source, the crawler's log tail and the last lines of `logs\scheduler.log`. It only
reads, and exits when no crawl is running (`-Every`, `-Lines`, `-Once`).

It refuses to start unless the working tree is clean, you are on `master` and nothing is unpushed, then
fast-forwards to `origin/master`, crawls the sources, rebuilds `docs/data/`, commits `data/` and `docs/data/`
(`crawl (local): ...`) and pushes - plain pushes only, never forced. If the Actions crawl pushed in the
meantime, the script puts its own sources' data on top of the new `origin/master` (keeping origin's copy of a
source if that is newer), rebuilds the index and retries. Its last output line says what happened
(`DONE: ...` or `ABORT: ...`). The crawler's log is `logs/local-crawl-<time>.log`. It needs the machine's own git
login (Git Credential Manager); it never asks for a password and never changes credentials.

If an earlier run committed but could not push, the next run does not stop on that commit: it carries that commit's
sources' data on top of `origin/master` and publishes it together with its own crawl (any other unpushed commit still
stops it). A run that was cut off at any point before it published (a shutdown, the task's time limit) is handled the same way:
it leaves `logs\local-crawl.running` or `data\.crawl.lock` naming a process that is gone, so the data it had saved is
published with the next run. If a saved file is damaged,
that source goes back to its last published data; if anything outside `data/` and `docs/data/` was edited too, the script
stops and changes nothing. After the crawl it prints one line per source, appends it to `logs\local-crawl-history.csv`, and prints a
`WARN:` line for a source that reported problems, found no new tenders in its last 3 runs (when it lists 50 or more),
or lists over 30% fewer tenders than the median of its last 5 runs (`-StaleRuns`, `-StaleMinListed`, `-DropShare`);
the `DONE:` line then says how many warnings there were.

The scheduled task runs `tools\scheduled_crawl.ps1`, which runs `local_crawl.ps1`, timestamps its output into
`logs\scheduler.log` and, when the run stopped on a git fetch/push failure (or another crawl held the data), tries again
after 30 minutes, at most twice (`-Retries`, `-WaitMinutes`). It exits with the crawl's exit code, so the task's
*Last Run Result* is 0 only when the run published (or had nothing to publish). The task does not wake the computer,
and it runs only while you are logged on (a missed run that Windows tries before you log on is dropped), so it has a
second trigger 5 minutes after logon; a run then stops at once if `logs\scheduler.log` already has a `DONE:` line from today
(`-Force` runs anyway). Its time limit is 6 hours, but
`local_crawl.ps1` stops waiting well before that: a source still running after 3 hours (`-MaxMinutes 180`; on 26-12-2026
Karnataka's portal kept answering HTTP 503) saves what it has and stops, the run publishes, and the next one carries on.

## Sharing a tender

Every tender card has a **Share** button. On a phone it opens the system share sheet (WhatsApp, mail ...); elsewhere it
copies the title, organisation, closing date, value and a link. The link looks like

```
https://<site>/?t=<source>:<tender id>&o=<organisation>&ref=share
```

and opens a page with that one tender (details expanded, an *Open portal* button, and *Browse all tenders* / the tabs to
leave). The page is built in the browser from the index: it fetches only the organisation's files (`o=`; without it,
the source's files) and nothing else, so it opens quickly. The link holds no personal data and nothing about the
sender. A tender that is no longer in the index (very old, or a duplicate left out in favour of another source) shows
a note and a button that searches for its id. Because the site is static, the preview card a chat app shows for the
link is the generic site card, not the tender's title; that would need a small server function.

### Merging a local crawl with the Actions crawl

If both crawled the same source, `git merge origin/master` conflicts on every Parquet shard and on the site index.
In the middle of that merge run

```powershell
python -I -X utf8 tools/merge_stores.py
git commit
```

It merges each shard tender by tender (a tender on one side only is kept; on both sides the newer `last_seen` wins,
a tie goes to the side that closed the tender), takes the `_status.json` of the later crawl, rebuilds `docs/data/` from
the merged stores and stages the result. It never commits, never deletes a tender, and stops if no merge is in
progress or a crawl holds `data/.crawl.lock`. Anything outside `data/` and `docs/data/` it leaves for you.

## Visit counting (GoatCounter)

`docs/analytics.js` counts visits and a few clicks with [GoatCounter](https://www.goatcounter.com): no cookies, no
personal data, no consent banner needed. It does nothing until you put your site code in the `SITE` line at the top
of that file (the part before `.goatcounter.com`; it is public, not a secret). Then the page loads GoatCounter's
`count.js` and shows a one-line privacy note in the footer. It stays off for browsers that send Do Not Track or
Global Privacy Control, on `localhost`, and when blocked by an ad blocker. A visitor can also opt out with
`localStorage.setItem("skipgc", "t")`.

Visits are counted against the page path only (not `?q=...`). Events have fixed names and never carry typed text:

| Event | When |
|---|---|
| `view/new`, `view/closing`, `view/all` | the view switcher |
| `source/<slug>` | the Source dropdown |
| `map/state/IN-KL` (`central` for the all-India chip) | a state, marker or tile clicked on the map (also for states not covered yet) |
| `map/metric/active`, `map/metric/new`, `map/metric/closing` | the map's number toggle |
| `map/style/map`, `map/style/tiles` | the Map / Tiles switch |
| `tab/map`, `tab/tenders` | the Map / Tenders tabs (also fired by a click on a state) |
| `search/all` | typing words in New / Closing soon widened the view to all tenders |
| `share/tender` | the Share button on a tender (the system share sheet or a copied link) |
| `share/open` | a shared-tender link was opened |
| `search` | the search box used, once per page load |

In GoatCounter these show up under *Events* (set a path/event filter). Add an event by calling `track("name")` in
`docs/app.js`; names may use letters, digits and `/ _ . -` only.

## Record fields

Listing (always): `id`, `source`, `ref`, `title`, `org`, `chain`, `pub`, `close`, `open`,
`first_seen`, `last_seen`, `active`, `status`, `inactive_since` / `last_seen_active` (once inactive),
`needs_details` (listing changed), `details_fetched_at`.
Detail (if `fetch_details`): `category`, `product_category`, `value`, `emd`, `location`, `pincode`,
`bid_end`, `contract_type`, `form_of_contract`, `tender_type`, `period`, `authority`,
`authority_address`, `description`, `documents`, plus `details` — every caption/value pair on the
page, raw. (`value` is absent when the portal says `NA`/`0`.)

## Roadmap

- **nProcure (Gujarat)**: the first full crawl of the `gujarat` source is still to be run (a single
  small client was crawled live and verified; see "How the nProcure crawl works"). Open items:
  whether to ask the operator for permission, and corrigenda (the listing shows a corrigendum link per
  tender but its format is not captured yet, so for now a revised closing date or estimate, or the
  14-day safety net, triggers the detail refresh). Other states on nProcure would be config only.
- CPPP (`eprocure.gov.in/eprocure/app`) and other state GePNIC portals: config only. Before adding
  many, read each portal's organisation-list page (one request, shows tender counts up front) to size
  the work: at ~1.2 s per detail page, lakhs of tenders only stay practical with change-driven detail
  fetching and per-portal parallelism, both of which are in place.
- Very large sources: an organisation file over ~50k rows should be split further (e.g. by publish year).
- Corrigenda: GePNIC has a *Latest Corrigendums* list; attach to tenders by ID.
- GeM CPPP details: the two GeM sources (`gemcppp`, `gemcppp-state`) are listing-only (title, reference, organisation and
  dates; no value, EMD, category or location), and about 22,500 central and 840 state tenders exist only there. Probed
  on 2026-10-19 (600 rows): every title links to the tender on its original portal, but those links are not usable for
  detail fetching. About 97% of the central list is Indian Railways, whose link is the tender notice PDF on
  `www.ireps.gov.in` (a document: the crawler does not download documents, and a PDF has no fixed fields). The
  state list and the other central links are GePNIC `FrontEndTenderDetailsExternal&tnid=` pages that answer
  "Unauthorized Page" without the portal's own session (so they can only be read through the organisation listing,
  as the native sources do). What is possible: keep the link in the record (about +2.5 MB of index for the central list)
  and use it for *Open portal* / *Open notice*; or add a source for an uncovered portal (state-only GeM tenders are
  mostly West Bengal organisations). `fetch_details` is `true` for both sources, but their adapter ignores it. The
  status page's *Details stored* column shows a dash for them.
- **Indian Railways tenders (parked, 18-12-2026)**: since GeM stopped adding to its CPPP lists (newest central entry
  published 26-10-2026, see `crawler/gemcppp.py`), no source carries new Railways tenders. IREPS (`www.ireps.gov.in`)
  cannot be crawled: its robots.txt is `Disallow: /`, and both its tender search (`epsn/guestLogin.do`) and the old
  login-free search (`epsn/anonymSearch.do`) now show a guest login that needs a mobile number, an OTP and a CAPTCHA.
  The routes left are to ask IREPS / CRIS for a data feed or permission (as KPPP agreed to API access), or to find
  another public source that republishes Railways tenders.
- Alerts: a saved search → email/Telegram on new matches (another scheduled workflow).

## Being a good citizen

One request per second per portal, one session, no CAPTCHA solving, no logins, no document
downloads. Everything collected is already public on the portal's front page. The crawler reads
`robots.txt` and refuses disallowed URLs unless a source explicitly sets `ignore_robots: true`, and
identifies itself with a `From` header (override with `TENDERWATCH_CONTACT`).
