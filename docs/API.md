Website Watcher API
====================

Endpoints
---------

/ (GET)
- Web UI: lists watched sites with page counts, last-crawled time and the last
  crawl's status: ok, partial (some pages failed), error (no page could be read)
  or blocked (robots.txt disallows every page).

/site/<id> (GET)
- Web UI: lists pages for a site, and why a page was not read in the last crawl:
  gone (404), redirects to another watched page, failed (503), no text, not a web page, blocked by robots.txt.

/site/<id>/edit (GET, POST)
- Web UI: view/edit a site's active flag, user agent, crawl delay, text to watch
  (`whole_page`: 1 whole page, 0 main article only; `css_selector`: only the
  matching parts, a bad one gets a 400), how pages are loaded (`use_browser`: 0
  plain requests, 1 headless browser) and ignore patterns
  (`ignore_patterns`: regular expressions, one per line; a bad one gets a 400, and
  leaving the field out keeps the saved ones). A script must send `active`
  (`on`), `user_agent` and `crawl_delay` every time: left out, they are switched
  off or emptied, as in a form. POST mutates the Sites table. No authentication, but a POST whose Origin (or Referer) names
  another host gets 403, so a page on another site cannot submit the form. The
  user agent is trimmed; one with control or non-Latin-1 characters gets a 400.

/changes (GET), /site/<id>/changes (GET)
- Web UI: detected changes, newest first, 20 per page (`page`): page URL, time,
  removed and added lines, new images, and links to the version before and after.

/feed.atom (GET)
- The latest 50 changes as an Atom feed. `site=<id>` limits it to one site.

/search (GET)
- Web UI: full-text search form and results, with site/date facets and pagination.
  Each result names its page URL and links to `/version/<id>`. Paging keeps the
  `site` and `date` filters.
  Query params: `q` (blank means no search), `page` (1 to 10000), `per_page`
  (1 to 100, default 10), `site`, `date`.

/page/<id> (GET)
- Web UI: a page's stored versions, newest first, each linking to `/version/<id>`.
  The site page links each page here. 404 if the id does not exist.

/version/<id> (GET)
- Web UI: one stored version of a page: its URL, when it was stored, the extracted
  text, its SHA-256 and whether it was signed, with links to the older and newer
  version of the same page. 404 if the id does not exist.

/health (GET)
- Returns {"status": "ok"} if the database is reachable, else {"status": "error"}
  with HTTP 500.

/metrics (GET)
- Prometheus metrics in text exposition format. Returns HTTP 503 if
  `prometheus_client` is not installed.

/admin/metrics (GET)
- Returns aggregate counts: {"sites", "pages", "page_versions", "changes"}.
- Requires admin auth (see below).

/admin/global_preservation_health (GET)
- Returns {"avg_knowledge_survival_rate", "top_sites_by_cultural_significance", "merkle_forest_count"}.
- Requires admin auth (see below).

/admin/crisis_mode (GET, POST)
- GET returns the latest crisis status: {"active", "activated_at", "note"}.
- POST accepts form or JSON body {"action": "activate"|"deactivate", "note": "..."}
  and inserts a new CrisisStatus row. Returns {"status": "activated"|"deactivated"},
  or 400 for an unknown action.
- Requires admin auth (see below).

Admin auth
----------
The three `/admin/*` routes above require a `X-Admin-Token` header matching the
`WPS_ADMIN_TOKEN` environment variable. If `WPS_ADMIN_TOKEN` is not set, the routes
refuse every request with HTTP 503 (they do not default open). A header that does
not match the expected token gets HTTP 401.

/api/search (GET)
- Query params: `q` (required; missing or empty returns {"results": []}), and
  optionally `site`, `date` (yyyy-mm), `limit` (1 to 100, default 100), `offset`.
- Returns {"total": <all matches>, "results": [{"page_version_id", "content_hash", "site_id", "archived_at", "snippet", "page_id", "url"}, ...]}.
  `archived_at` is in UTC.
- No authentication.

/api/merkle/push (POST)
- Accepts JSON: {"delta": <delta_dict>, "signature": "<hex>"}
- Verifies signature (DID-aware if `delta.signer_did` present).
- Performs basic ordering guards (site-scoped):
  - If `delta.sequence` is present and <= max stored sequence for the site, the request is rejected with HTTP 409 and error `obsolete sequence`.
  - If `delta.lamport` is present and <= max stored lamport for the site, the request is rejected with HTTP 409 and error `obsolete lamport`.
- On success the delta is stored; the server will attempt to apply it to the local Merkle forest (best-effort) and return {"stored_id": <id>, "applied": true|false}.

/api/merkle/pull (GET)
- Query params: ?site=<site_id>
- Returns the latest stored Merkle forest for that site: {"site_id": <id>, "root": "<root>", "tree_blob": {...}}

Error codes
-----------
- 400: bad request / verification failed
- 409: obsolete sequence/lamport (client should reconcile and retry)

Notes
-----
- This is a prototype API. For robust multi-node synchronization you should:
  - Use DID-backed signatures and a stable resolver
  - Implement conflict resolution and delta replay strategies
  - Run integration tests with OTSD/IPFS/libp2p services to validate end-to-end flows
