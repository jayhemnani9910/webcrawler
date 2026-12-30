# webcrawler

![The web UI: a watched site, its pages, and a search that finds both versions of a changed page](docs/demo.gif)

Watch the websites you pick, keep every version of every page, and search the whole history.

```bash
git clone https://github.com/jayhemnani9910/webcrawler.git && cd webcrawler
python3 -m venv .venv && . .venv/bin/activate   # on Ubuntu and Debian this needs the package python3-venv
pip install -r requirements.txt
```

In a new terminal, run `. .venv/bin/activate` again first.

[![CI](https://github.com/jayhemnani9910/webcrawler/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/jayhemnani9910/webcrawler/actions/workflows/ci.yml)

In the GIF I crawled a three-page test site on localhost, changed a price on the menu page from 4 to 6 dollars, and crawled again. The search for "sourdough" finds both versions.

## Usage

```bash
python -m src.main add-site https://example.com   # find pages from the sitemap and homepage links
python -m src.main add-site https://example.com/pricing --only-page   # watch just this page
python -m src.main add-site https://example.com/lamp --only-page --selector '#price'   # just one box on it; '#price, #stock' for two
python -m src.main run                            # crawl now, then every 2 hours (Ctrl-C to stop)
python -m src.main run --once                     # crawl one time and exit, for cron or a timer
python -m src.main status                         # sites, page counts, last crawl, and pages that could not be read
python -m src.main changes                        # what changed, newest first, with the added and removed lines
python -m src.main search "query"                 # full-text search over every stored version, one line per hit
python -m src.main verify                         # check the hash, signature and chain of every stored version
python -m src.main remove-site 1                  # delete site 1 and everything stored for it (asks first)
python -m src.main web                            # web UI on http://127.0.0.1:1212
```

Put an address with `&` or `?` in quotes: `add-site 'https://example.com/shop?color=red&size=2' --only-page`. Without them the shell cuts it at the `&`, and the options after it are lost. `add-site` prints the address it watches.

A site behind a password box can be added as `https://user:password@host`. That address is stored and shown as typed: in the database, the log, the web UI and webhooks. The password is also sent to links with or without `www.`, and to no other address. If the site redirects from one to the other, its pages say `failed (401)`: add the one it leads to, and turn the first off on its edit page. With a password the two count as two sites, so with both on a change can be told twice. Such a site is read a little less thoroughly than an open one: a page listed under the name that redirects stays `failed (401)`, sitemaps named with `http://` on an `https://` site are not read, and a homepage link written both as `/a` and in full counts twice towards the 30. Add a page you miss by its own address.

Data goes to `watcher.db` in the repo root. Set `WPS_DB_PATH` to put it somewhere else. `.env.example` lists every variable the code reads.

To run the web UI in Docker instead:

```bash
docker build -t webcrawler .
docker run --rm -p 127.0.0.1:1212:1212 -v webcrawler-data:/var/lib/website-watcher -e WPS_DB_PATH=/var/lib/website-watcher/watcher.db -e WPS_KEYS_DIR=/var/lib/website-watcher/keys -e WPS_ANCHOR_DIR=/var/lib/website-watcher/anchors webcrawler
```

Or run the web UI and a crawler that works every 2 hours, with the database, keys, anchors and logs on a named volume:

```bash
docker compose up -d --build watcher crawler
docker compose exec crawler python -m src.main add-site https://example.com
docker compose exec crawler python -m src.main run --once   # do not wait for the next cycle
```

The web UI has no login, so both publish it on 127.0.0.1 only.

## How it works

1. `add-site` reads `robots.txt`, `/sitemap.xml` and `/sitemap_index.xml` (following a sitemap index to its child sitemaps, up to 20 sitemaps and 500 pages; only XML ones, not plain text or RSS), and up to 30 same-site links from the homepage. Links to `/login`, `/admin`, `/signup` and `/search` are skipped.
2. Each crawl fetches the page, sending back the `ETag` and `Last-Modified` the server gave last time. If ArchiveBox is installed, it is asked first (`archivebox add`) to keep a snapshot of its own, except of addresses with a password. By default ArchiveBox hands every address on to archive.org: turn that off there (`SAVE_ARCHIVE_DOT_ORG=False`) if an address you watch is secret.
3. `robots.txt` is fetched again on every crawl. Pages it disallows are skipped (the longest rule wins, `*` and `$` work), and page fetches wait out the `Crawl-delay` its rules give this crawler (1 second if none, at most an hour; the one retry after a 429, 502, 503, 504 or a broken connection comes after a second or the seconds in `Retry-After`, at most 60), or the delay set on the edit page if that is longer. After 30 minutes no further page of a site is started; the next cycle goes on with the pages checked longest ago. Only one crawl runs at a time.
4. Responses that are not HTML or plain text (PDFs, images, archives) are skipped. The text of the whole page, menus aside, is hashed with SHA-256; a site can be set to the main article only (readability-lxml) on its edit page. Pages with no text in the HTML say `no text`; JavaScript usually draws those, see [Pages drawn by JavaScript](#pages-drawn-by-javascript). Same hash as last time means no new version. Text that matches the site's ignore patterns (set on the edit page, one regular expression per line) does not count as a change. Neither does the new text after you change the selector or the text mode, or switch the browser on or off. A "be right back" page sent with status 200 does: nothing tells it apart from new content.
5. A changed page gets a new row in `PageVersions`, and the added and removed lines go into `Changes`, with any new image URLs.
6. Each version gets a signed record: the page URL, the time, the hashes of the text and of the image list, and the hash of the previous version's record. It is signed with Ed25519 (PyNaCl, key in `keys/`), or with AWS KMS or Vault if configured. `verify` recomputes all of it and names every version that was edited, is not signed, or follows a removed one (`--allow-unsigned` accepts versions stored without a signature). It cannot tell when the newest versions of a page were deleted, and someone holding your key can re-sign anything. It covers the stored versions, not the list of changes: that is worked out from them when they are stored, so compare the versions if a listed change matters.
7. The record's hash is timestamped with OpenTimestamps if the `ots` CLI is installed (or by your own server, `OTSD_URL`). Otherwise a plain local anchor file, which proves nothing to others, is written to `anchors/`.
8. If `WPS_WEBHOOK_URL` is set, each change is POSTed there as JSON: `event` (`changed`, or `gone` once when a stored page answers 404 or 410, or starts to redirect to a login form or to another watched page), `site_id`, `page_url`, `old_version_id`, `new_version_id`, `archived_at`, `added`, `removed`, `new_image_urls`. `archived_at` is in UTC. A failing webhook is logged and never stops the crawl; what it missed (up to 1000 events) is sent again at the next cycle, maybe after a newer event of the same page. An event answered with 400, 413 or 422 is logged and dropped, as it would be refused every time; after a 429 the rest waits for the next cycle. A hook that needs more than 10 seconds to answer can get an event twice, one that needs more than 29, or hangs up without an answer, many times. Any answer below 400 counts as taken, also after a redirect: with a login portal in front of the hook, check once that events arrive.
9. Text goes into a SQLite FTS5 index. Search ranks with bm25 and returns highlighted snippets. In Hindi and other Indian scripts it leaves out the vowel signs, so it also finds similar words and parts of words. In Japanese, Chinese and Korean text, a Latin word, a number or a Korean noun that is written together with its neighbours is only found with them: `1200円`, not `1200`. All times shown, and the months to filter by, are in UTC.

## Pages drawn by JavaScript

```bash
pip install playwright && playwright install chromium
python -m src.main add-site https://example.com/jobs --only-page --browser
```

With `--browser`, or "Load pages with: a headless browser" on the edit page, a site's pages are loaded in headless Chromium (or an installed Chrome) and the text is taken once the page has asked for nothing for 1.5 seconds, or after 15 seconds. It is slower, and text inside iframes is not read. Nor is what a page loads only when you scroll down. Where a page's own request for its data fails, takes longer than that or starts only after a longer pause, what it shows until then ("Loading...") counts as its text: an answer that is late now and then looks like a change and back. Closed web components are not read either. The Docker image does not include a browser.

A public site cannot send the crawler into your own network. With `--browser`, a page that moves itself or a window it opens to an address there can send requests, as in any browser; the answers are not stored. ArchiveBox, if installed, follows redirects by its own rules, and keeps what it finds in its own archive. None of this holds against a hostile site that plays with what its name resolves to: do not watch sites you distrust from a network with open devices in it.

## What it does not see

- Showing or hiding a part of a page. Hidden text, in a closed tab say, is read like any other, so an edit in it does count.
- With a CSS selector: that the part appears for the first time (`status` says `no text in the watched part` until then), or goes and comes back with the same text. To hear of a notice that is not there yet, watch a box around it that already has some text, a heading say, or the whole page.
- With a selector copied from the browser: `tbody`, when the page's HTML leaves it out and the browser adds it. Take it out, and count with `nth-of-type`: `#main > table > tr:nth-of-type(2)` for the second row. The same can happen on pages with untidy HTML: a class or id (`.price`) is safer than the copied path.
- That two links lead to one page, where an old shop or forum puts a session number of its own naming (`osCsid=...`) into every link: its pages are new at each crawl, and one edit is told many times. `PHPSESSID`, `jsessionid` and long `sid`s are known. Watch single pages there with `--only-page`.
- Pages whose links carry a bare umlaut or Cyrillic letter after the `?` (`/list?cat=Bücher`), where the site is not in UTF-8: the letter goes out in UTF-8, and an old shop may answer with its empty page. Written as `%FC` it works.
- Every edit on a site too big for one crawl. Only the homepage is compared each time; the other pages take turns, the one checked longest ago first, and what changes twice in between is told once. Known pages are kept, deleted ones too, so a newspaper or a classifieds site grows by the day: with a long `Crawl-delay` a page may have its turn only every few weeks. `status` shows how many pages were not read yet. Watch single pages there with `--only-page`.
- That only spaces are new, such as the indentation of a line of code. In a plain text file, spaces within a line do count.
- Which line moved, on a page where old and new text together have more than 4,000 lines: if only the order changed, one pair of lines is shown for it; next to other changes a move is not shown.
- That only the formatting is new, where two tags stand right next to each other (a text pasted from Word, a link before a footnote in Wikipedia): they are read as separate words, so a word made bold or a link can bring a space, `Friday ,` or `rabbits [38]`, and its line counts as changed. So does a badge right behind a word, `Oak table<span>NEW</span>`, once the HTML is written with a line break between them. Raised cents right behind the digits, `$12<sup>99</sup>`, read `$1299`.
- The small readings above Japanese or Chinese characters (`<ruby>`): in the text they would tear the words apart for the search.
- Menus (`<nav>`), unless a selector names one. Pages inside an iframe, text drawn as a picture, and values that only stand in an attribute.
- With "main article only", which sites from older versions keep until switched on the edit page: whatever readability takes for no part of the article, hidden text mostly included. An edit can also move what it takes, and lines that did not change are then reported.
- The lines of a preformatted text (`<pre>`) after a list or table inside it, as on some old pages: they are read as one long line, and a change there shows all of it.
- Addresses that differ only after a `;` (`/news;art1`, `/news;art2`) are taken for one page.
- A picture that is swapped while the text stays the same. New images are listed with the next change of the text.
- Images that load later (`data-src`) are not listed as new images.
- A page that redirects to a watched page of the site or to a login counts as gone. One that redirects anywhere else is followed: its change shows the text found there. A page that moved to a new address is one page gone and one new: an edit made at the very time the new address first shows up is part of the new page, not a change.
- That a site moved. Its known pages are followed to a new domain, but new pages there are not found: add the new address. If `http://` stops answering without a redirect to `https://`, the site has to be removed and added again.
- The character set of a page that names none and is not UTF-8. It is guessed, and on a short page an edit can change the guess: other lines then count as changed too.
- That a link leads somewhere else on every visit. A wiki added whole (MediaWiki) has "Random page" and "Recent changes" in its menu, which are reported at every crawl: add its articles one by one with `--only-page`.
- Clocks, counters, random boxes and, with `--browser`, popups that open after a while are changes like any other, until an ignore pattern or a CSS selector leaves them out. Patterns are not tried on lines over 2,000 characters.
- That two addresses are one page (`/` and `/index.html`, `/x` and `/x/` with `--only-page`, the same page added again from a newsletter with `?utm_source=...` behind it, or an old address that redirects to a page found only later). Each is watched, so a change is reported for both. After an upgrade from a version before signed records that also goes for an address that redirected to a watched page before the first new crawl, say `/` to `/en/` or a deleted post to the homepage; removing the site and adding it again ends it, and starts its history anew.
- After an upgrade from a version before signed records, the first change of a page can list extra lines: older versions misread `£`, `é` and the like on some pages. If nothing else differs, the new text is stored and nothing is reported. Two cases are reported once per page: a `…` on a page in an old character set, which was not stored at all before, and pages in another old character set than the West European one (Polish, Czech, Turkish, Russian and the like) that name it only in the HTML; so do some Finnish, Icelandic and German ones, and pages with a `€` in ISO-8859-15.
- After such an upgrade, do not go back to the old version with the same database: it stores versions without a signed record, which `verify` then reports for good, and tells whole pages as changed. Make a backup before the upgrade, and go back to that.

## Web UI and API

The web UI answers to IP addresses, `localhost`, names without a dot and `.local` names. To reach it by another name (`nas.example.net`, or a domain on a reverse proxy), list that name in `WPS_ALLOWED_HOSTS`, or it answers 403.

| Route | What it does |
|-------|--------------|
| `/` | Watched sites with page counts and last crawl time |
| `/site/<id>` | Pages of a site and how many versions each has |
| `/site/<id>/edit` | Turn a site on or off, set its user agent, crawl delay, text to watch and ignore patterns |
| `/changes`, `/site/<id>/changes` | What changed, newest first, with the removed and added lines |
| `/feed.atom` | The latest 50 changes as an Atom feed; `?site=<id>` for one site |
| `/search` | Search with site and month facets, paginated; each hit names its page and links to the stored version |
| `/page/<id>` | A page's stored versions, newest first |
| `/version/<id>` | One stored version of a page, with links to the older and newer one |
| `/api/search?q=` | Same search as JSON |
| `/health` | `{"status": "ok"}` when the database answers |
| `/metrics` | Prometheus metrics (a search request counter) |
| `/admin/*` | Counts, behind the `X-Admin-Token` header. Off unless `WPS_ADMIN_TOKEN` is set |

[docs/API.md](docs/API.md) has every route in detail.

## Running it on a schedule

`systemd/` has a service and a timer that fires every 2 hours. `sudo ./install_service.sh` installs both, creates a `website-watcher` user and keeps data in `/var/lib/website-watcher`. That user must be able to read the checkout, so put it somewhere like `/opt/webcrawler`; a `.venv` in it is used when there is one. `CRON.md` has a crontab line if you'd rather use cron.

`scripts/backup_db.sh` writes a gzipped SQL dump of the database to `backups/`. It needs the `sqlite3` command (`sudo apt install sqlite3` on Debian and Ubuntu). Keep a copy of the `keys/` folder too, in a safe place: without it `verify` fails for everything in a restored database.

To restore, first put `keys/` back. The database file must not exist yet, and any command of the tool creates an empty one, so do this before running one. With `WPS_DB_PATH` set, write that path instead of `watcher.db`:

```bash
gunzip -c backups/watcher.db.<time>.sql.gz > restore.sql && sqlite3 watcher.db < restore.sql && python -m src.main verify
```

With Docker Compose, save the whole volume, keys included, and keep the file in a safe place:

```bash
docker compose stop
docker compose run --rm -T watcher tar cz -C /var/lib/website-watcher . > backup.tgz
docker compose start
```

To restore it on a new machine, before the first `docker compose up`:

```bash
docker compose build watcher
docker compose run --rm -T watcher tar xz -C /var/lib/website-watcher < backup.tgz
```

## Tests

```bash
pip install pytest ruff
ruff check .
pytest -q
```

CI runs the same on Python 3.10 to 3.14. Tests use a temporary database, never `watcher.db`.

## Project layout

```
src/
  main.py                  CLI and scheduler
  crawler.py               discovery, robots.txt, crawl loop, change detection
  archivebox_interface.py  calls the archivebox CLI
  browser.py               optional headless browser for JavaScript pages
  db.py                    SQLite schema and FTS5 search
  ui.py                    Flask web UI and API
  envelope.py              signed version records and the verify check
  crypto_asym.py           Ed25519 signing, KMS or local keys
  anchor.py, anchor_ots.py OpenTimestamps or local anchor files
  merkle.py                chain hashes of versions stored before signed records
systemd/                   service and timer
tests/
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT, see [LICENSE](LICENSE).
