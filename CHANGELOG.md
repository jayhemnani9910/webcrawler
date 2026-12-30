# Changelog

All notable changes to this project are written down here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
There are no tagged releases yet.

## [Unreleased]

### Added
- MIT license file. The README already said MIT.
- `.env.example` listing every environment variable the code reads.
- `ruff check .` in CI, and a test run on Python 3.10 to 3.14.
- CONTRIBUTING.md, issue templates and a pull request template.
- Demo GIF of the web UI.
- `/version/<id>` shows one saved version; `/page/<id>` lists every version of a page. Search hits link to both.
- Sitemap index files, gzipped sitemaps and the ones robots.txt names are read (up to 20 sitemaps, 500 pages).
- `WPS_WEBHOOK_URL`: each detected change is POSTed there as JSON.
- Each site shows how its last crawl went: ok, partial or error.
- `run --once` crawls one time and exits. The systemd unit and the cron line use it.
- `/changes` and `/site/<id>/changes` list the detected changes in the web UI, and `/feed.atom` has them as a feed.
- `changes` shows what changed, and `run` lists the changed pages after each cycle.
- Webhook calls that failed are sent again at the next cycle.
- `/api/search` takes `site`, `date`, `limit` and `offset`, and returns the `total`.
- `verify` checks the hash, signature and chain of every stored version.
- The webhook body has an `event`: `changed`, or `gone` when a stored page answers 404 or 410.
- `docker-compose.yml` has a `crawler` service next to the web UI; before, nothing crawled in Docker.
- `add-site --only-page` watches one page instead of the whole site.
- `add-site --selector` and the edit page take a CSS selector, to watch one part of a page.
- `add-site --browser` and the edit page load a site in a headless browser, for text drawn by JavaScript (optional, needs playwright).
- `remove-site` deletes a site and everything stored for it, also from the free space of the database file.
- `status` and the site page say why a page was not read: gone, failed, no text, not a web page, blocked by robots.txt.
- Per-site ignore patterns: matching text does not count as a change.

### Changed
- APScheduler dropped: `run` waits by itself, and Ctrl-C ends a crawl at once.
- The optional reppy package (last released in 2019) is no longer used for robots.txt.
- **Before upgrading a Docker setup:** the signing key used to live inside the container and is lost with it, and then older versions no longer verify. Copy it out first with `docker compose cp watcher:/app/keys ./old-keys`. Then start the web UI alone, `docker compose up -d --build watcher`: a crawl before the key is back would sign with a new one, and those versions never verify. Put the key back with `docker compose cp ./old-keys/. watcher:/var/lib/website-watcher/keys/` and `docker compose exec -u root watcher chown -R watcher /var/lib/website-watcher/keys`, then start the rest with `docker compose up -d`.
- Upgrading an old database merges two entries for one site (`https://a.com` and `https://a.com/menu`): the first gets the pages and versions of the second, which is turned off. Left alone, every change would be reported twice.
- The web UI only answers to IP addresses, localhost, names without a dot and .local names. Behind a domain name, set `WPS_ALLOWED_HOSTS`. Any web page could read it through a domain pointed at 127.0.0.1.
- A robots.txt that answers 401 or 403 means no rules, as RFC 9309 says. It used to block the whole site.
- New versions are signed over their URL, time, text, images and previous version, not the text alone. Older versions stay valid.
- New sites watch the text of the whole page. Before, tables and short boxes could be skipped and their changes missed. Existing sites keep the main article until switched on the edit page.
- A dead link or a page without text no longer makes a site `partial`, and a blank page is not stored as a version.
- One site gets at most 30 minutes per crawl cycle, and only one crawl runs at a time.
- Compose publishes the web UI on 127.0.0.1 only; it has no login.
- In the prod compose file the OpenTimestamps simulator needs `--profile experimental`.
- `web` serves with waitress instead of Flask's development server.
- Pages are unique per site. Databases from before are rebuilt on the first start.
- README rewritten around what the code does today.
- `.gitignore` covers all `.env*` files, `anchors/` and `archivebox_data/`.
- Search pages in SQL, best match first, with totals and facets counted in SQL. `page` and `per_page` are checked.
- Pages store their own ETag and Last-Modified, so conditional GETs use what the server sent.
- robots.txt is read again on every crawl; its Crawl-delay is used when larger than the site's.
- The smallest crawl delay of a site is 1 second, not 0.
- `watcher_config.json` removed; nothing reads it.
- HTTP bodies are streamed and capped at 5 MB; 429 and 502 to 504 are retried, honoring Retry-After up to 60 seconds.
- Non-HTML responses are not saved as versions.
- Crawls without ArchiveBox installed no longer wait on it (about 50 s to 7 s on the test site).
- pynacl 1.6.2, Flask 3.1.3 in otsd-sim, Docker images on Python 3.14. python-dateutil dropped.

### Removed
- The ArchiveBox container in both compose files. The watcher runs the `archivebox` command and never talked to that container. Its snapshots stay in `archivebox_data`; add `--remove-orphans` once to stop the old container.
- The experimental multi-node sync (Merkle deltas, gossip, P2P, DID, the libp2p relay, IPFS): a node only ever accepted its own key, so two nodes could not talk. `/api/merkle/*` went with it.
- `/admin/crisis_mode` and `/admin/global_preservation_health`: nothing wrote or read what they showed. Old tables stay in existing databases, unused.

### Fixed
- A change or gone page found just before a crash or restart still reaches the webhook, and a few events it always refuses no longer hold up the rest.
- When the signing key cannot be read, a new version waits for the next crawl instead of being stored unsigned.
- A failed database write no longer leaves the database locked.
- Sites added by the first versions, stored without `http://`, were never crawled. Upgrading repairs them.
- On pages of 200 lines or more that repeat lines such as "In stock", a change listed unchanged lines as removed and added.
- Search finds words inside Chinese, Japanese and Thai sentences.
- `/caf%c3%a9` and `/café` are one page.
- A watched site could get files or services of this machine and its network stored as pages, through links that only look like its own, subdomains pointing inside, or scripts in browser mode.
- A server that never finishes its answer, or sends a small one that unpacks to gigabytes, no longer holds up or crashes the crawl.
- `verify` skipped versions with an id below 1.
- With ArchiveBox installed, the text could come from its snapshot: a page that was gone or redirected counted as changed, and a link such as `/etc/passwd` on a watched site could have a file of this machine stored as the page's text. The text is now always the live page's. `archive-index`, `archive-index-set` and `ARCHIVEBOX_INDEX_JSON` are gone with that.
- Addresses with a password were handed to ArchiveBox, which passes them on to archive.org by default.
- `run` catches up on a crawl that came due while the machine slept, and carries on after a failed or locked one.
- A page that starts to redirect to a login form or to another watched page counts as gone, not as changed into that page.
- robots.txt rules follow RFC 9309: the longest rule wins, and `*` and `$` work.
- Changing the selector or the text mode no longer shows up as a change of the page.
- `run` says which sites and pages could not be read; `add-site` says when the homepage does not answer, and no longer resets the crawl delay of a site you add again.
- A picture whose `?v=` changed is not listed as a new image.
- Running `install_service.sh` again keeps the settings in `/etc/default/website-watcher` and adds the ones an older version did not write.
- `scripts/backup_db.sh` fails when the database is missing, locked or damaged, instead of calling an empty or broken backup complete.
- A page stuck in a script loop no longer hangs a crawl that uses the browser.
- Pictures listed in a sitemap are not taken for pages.
- `http://` and `https://` links to one page no longer store it twice.
- A page whose address gains or loses its last `/` is read on, not lost.
- Characters nobody sees, such as soft hyphens, no longer count as a change.
- A page that never stops sending, or a price list of thousands of rows, no longer holds up the crawl.
- A webhook address that redirects no longer loses the change without a word.
- A broken image address no longer stops the crawl of a whole site.
- Pages that name their encoding only in a `<meta>` tag, and UTF-8 pages that name none, are read right (with `--browser`: as Chrome shows them); UTF-8 letters could turn into garbage and show up as a change.
- A site removed or edited while it is being crawled: its pages no longer end up in the next site, and new settings are used at once.
- One webhook call that is refused no longer blocks the ones behind it.
- Links on a homepage that redirects, or that has a `<base>`, lead to the right pages.
- `docker compose up` on a fresh clone no longer dies on `/app/logs`; keys, anchors and logs live on the data volume.
- The prod compose stack starts: it named an image that does not exist and needed a password its example file did not mention.
- A public site can no longer redirect the crawler to a private address.
- Prometheus scrapes port 1212, where the app listens.
- The systemd service can write its logs, keys and anchors, and exits after each crawl so the timer can start the next one.
- `add-site example.com` works without `https://`; anything that is not a web address is refused.
- The same site added with or without a trailing slash or `www.` is one site, and `www.` is no longer cut from the address that gets crawled.
- A homepage that robots.txt disallows no longer stops the site's other pages.
- Two watches that cover the same page both keep it.
- Unused imports and other hits from ruff's default rules.
- The proof upgrader checks the stamp on the OTSD server, not the local copy, so proofs can finally verify.
- A version and its change record are written in one transaction.
- A user agent with control or non-Latin-1 characters is refused (400) instead of breaking every fetch.
- Saved robots rules are kept when robots.txt answers 429 or 5xx.
- Search with FTS5 syntax characters retries the words as plain terms.
- `datetime.utcnow()` replaced; the test suite no longer writes keys into the checkout.

## 2026-10-07

### Changed
- Every web UI page has a viewport meta tag, a small stylesheet and a Sites / Search nav.
- Unused modules removed.

### Fixed
- otsd-sim only reads and writes files inside its data dir, and `/stamp` takes hex hashes only.
- `crawl_delay` set from the edit form is clamped to 0 to 3600 seconds.
- Each `archivebox` call times out after 300 seconds, and a failed one is no longer taken for a snapshot.
- The crawl delay applies before every page request. A 401 or 403 on `robots.txt` means stay out.
- Only `www.` folds into the root host. Other subdomains stay separate pages.
- Search filters by site and month in SQL before the 200-row cap, and facets count all results.
- An existing private key is never regenerated.
- Foreign keys are on for every database connection.

## 2026-08-28 to 2026-08-29

A long pass of fixes, one commit each. The main ones:

### Fixed
- Every crawl failed: `crawl_site` and the `search` command called `.get()` on a `sqlite3.Row`.
- CI never ran, because it triggered on a branch that did not exist.
- The two-hourly crawl job was added paused and never fired again.
- `WPS_DB_PATH` was documented but never read.
- Admin routes had no authentication. They now need `X-Admin-Token` matching `WPS_ADMIN_TOKEN`.
- The HMAC and Ed25519 key files were written world-readable.
- The crawler treated lookalike domains as internal links.
- Pages without a charset were decoded as latin-1.
- `If-Modified-Since` was sent in the wrong date format.
- The Docker image ran as root and baked in the signing keys and the live database.
- The containerised web UI listened on 127.0.0.1 and could not be reached.
- The systemd service could never start.
- The IPFS layer and the OpenTimestamps paths returned made-up results on failure.
- Tests that passed against an empty database now check what they get back.

### Removed
- README claims about anchoring that the code does not do.

## 2026-03-06

### Added
- HashiCorp Vault signing provider, with tests.

## 2025-12-12 to 2025-12-19

### Added
- First version: site discovery from sitemaps and homepage links, ArchiveBox snapshots, change detection, FTS5 search, Ed25519 signing, Flask web UI, Docker and systemd setup.
- GitHub Pages workflows.
