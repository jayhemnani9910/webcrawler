import argparse
import json
import logging
import os
import re
import sqlite3
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse

from .crawler import SiteWatcher
from . import db, utils

# configure root logger with rotating file handler
LOGDIR = Path(os.getenv("WPS_LOG_DIR", "./logs"))
LOGDIR.mkdir(parents=True, exist_ok=True)
LOGFILE = str(LOGDIR / 'website-watcher.log')
handler = RotatingFileHandler(LOGFILE, maxBytes=5_000_000, backupCount=5)
handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
root = logging.getLogger()
root.setLevel(logging.INFO)
root.addHandler(handler)
# Its warnings show whole addresses, the secret token of a webhook included.
logging.getLogger('urllib3').setLevel(logging.ERROR)
CYCLE_SECONDS = 2 * 3600


def wait_until(due):
    """Sleep until time.time() is due, in short naps: a machine that slept past it goes
    on when it wakes up, and a clock set back does not add to the wait."""
    while 0 < due - time.time() <= CYCLE_SECONDS:
        time.sleep(min(30, max(0, due - time.time())))


def printable(text):
    """One line without control characters: a page could send the terminal commands, or
    add a line that looks like ours."""
    return re.sub(r'[\x00-\x08\x0a-\x1f\x7f-\x9f]', '', text)


def format_search_hit(row):
    """One line per hit: version id, time, page url, snippet without the FTS
    <b> markers or line breaks."""
    snippet = (row['snippet'] or '').replace('<b>', '').replace('</b>', '')
    snippet = ' '.join(snippet.split())
    return printable(f"{row['page_version_id']}  {row['archived_at']}  {row['url'] or '?'}  {snippet}")


def format_change(row):
    """A change as a header line and its removed (-) and added (+) lines."""
    lines = [f"{(row['detected_at'] or '')[:16].replace('T', ' ')} UTC  {row['url'] or '?'}"]
    lines += ['  - ' + line for line in (row['removed_text'] or '').splitlines()]
    lines += ['  + ' + line for line in (row['added_text'] or '').splitlines()]
    lines += ['  + image ' + url for url in json.loads(row['new_image_urls'] or '[]')]
    return '\n'.join(map(printable, lines))


def say(line):
    """print for `run`. At once: into a file or `docker logs` nothing came out until
    the buffer was full. And with nobody left to read it, the crawls go on."""
    try:
        print(line, flush=True)
    except OSError:
        pass


def unread_pages(cur, site_id):
    """How many pages of a site were not read, a line for each reason."""
    return [printable(f"     {r['n']} {r['status']}") for r in cur.execute("SELECT CASE status WHEN 'pending' THEN 'not read yet' ELSE status END AS status, COUNT(*) AS n FROM Pages"
                         " WHERE site_id=? AND status!='archived' GROUP BY 1 ORDER BY n DESC", (site_id,)).fetchall()]


def number(low, high):
    """An argparse type: a whole number from low to high."""
    def parse(text):
        value = int(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f'{text} is not between {low} and {high}')
        return value
    parse.__name__ = 'number'  # argparse says "invalid number value" for "x"
    return parse


ROW_ID = number(1, 2**63 - 1)  # what SQLite can store


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest='cmd')
    addp = sub.add_parser('add-site')
    addp.add_argument('url')
    addp.add_argument('--agent', help='Override user-agent for this site')
    addp.add_argument('--only-page', action='store_true', help='watch just this page, not the whole site')
    addp.add_argument('--selector', help='watch only the parts of a page this CSS selector matches, e.g. "#price"')
    addp.add_argument('--browser', action='store_true', help='load its pages in a headless browser, for text drawn by JavaScript (needs playwright)')
    rmp = sub.add_parser('remove-site', help='delete a site and everything stored for it')
    rmp.add_argument('site_id', type=ROW_ID)
    rmp.add_argument('--yes', action='store_true', help='do not ask first')
    runp = sub.add_parser('run', help='crawl now, then every 2 hours')
    runp.add_argument('--once', action='store_true', help='crawl once and exit, for cron or a systemd timer')
    sub.add_parser('proof-worker')
    sub.add_parser('status')
    changesp = sub.add_parser('changes', help='show what changed, newest first')
    changesp.add_argument('--site', type=ROW_ID, help='only this site id')
    changesp.add_argument('--limit', type=number(1, 1_000_000), default=20, help='how many to show (default 20)')
    webp = sub.add_parser('web')
    webp.add_argument('--host', default='127.0.0.1')
    webp.add_argument('--port', type=number(1, 65535), default=1212)
    searchp = sub.add_parser('search')
    searchp.add_argument('query')
    searchp.add_argument('--limit', type=number(1, 1_000_000), default=20, help='how many to show (default 20)')
    verifyp = sub.add_parser('verify', help='check the hash, signature and chain of every stored version')
    verifyp.add_argument('--site', type=ROW_ID, help='only this site id')
    verifyp.add_argument('--allow-unsigned', action='store_true', help='accept versions that have no signature')
    args = parser.parse_args()
    if not args.cmd:
        parser.print_help()
        return
    sw = SiteWatcher()
    if args.cmd == 'add-site':
        try:
            sid = sw.add_site(args.url, user_agent=args.agent, only_page=args.only_page, css_selector=args.selector, use_browser=args.browser)
        except ValueError as e:
            sys.exit(f'add-site: {e}')
        print('site id', sid)
        conn = db.get_conn()
        site = conn.execute('SELECT * FROM Sites WHERE id=?', (sid,)).fetchone()
        pages = conn.execute('SELECT COUNT(*) FROM Pages WHERE site_id=?', (sid,)).fetchone()[0]
        conn.close()
        print(f"watching {db.site_name(site)}, {pages} page{'' if pages == 1 else 's'} found; `run` crawls them")
        for note in sw.notes:
            print('note:', note)
        if site['discover'] and urlparse(utils.clean_site_url(args.url)).path not in ('', '/'):
            print('that is the whole site; --only-page watches just the page you gave')
        return
    if args.cmd == 'remove-site':
        conn = db.get_conn()
        site = conn.execute('SELECT * FROM Sites WHERE id=?', (args.site_id,)).fetchone()
        versions = conn.execute('SELECT COUNT(*) FROM PageVersions WHERE site_id=?', (args.site_id,)).fetchone()[0]
        conn.close()
        if not site:
            sys.exit(f'remove-site: no site with id {args.site_id}')
        if not args.yes:
            try:
                answer = input(f'Delete {db.site_name(site)} and its {versions} stored versions for good? [y/N] ')
            except EOFError:
                answer = ''
            if answer.strip().lower() not in ('y', 'yes'):
                sys.exit('nothing deleted')
        removed = db.remove_site(args.site_id, site['root_url'])
        if not removed:
            sys.exit('nothing deleted: that site was removed meanwhile')
        print(f'removed {db.site_name(site)}: {removed[0]} pages, {removed[1]} versions')
        return
    if args.cmd == 'status':
        conn = db.get_conn()
        cur = conn.cursor()
        sites = cur.execute('SELECT * FROM Sites').fetchall()
        for s in sites:
            pages = cur.execute('SELECT COUNT(*) FROM Pages WHERE site_id=?', (s['id'],)).fetchone()[0]
            last = f"{s['last_crawled']} UTC" if s['last_crawled'] else 'never'
            off = '' if s['active'] else ' — turned off'
            print(f"{s['id']}: {db.site_name(s)} — pages={pages} — last_crawled={last} — status={s['status']}{off}")
            for line in unread_pages(cur, s['id']):
                print(line)
        if not sites:
            print('no sites yet; add one with: python -m src.main add-site https://example.com')
        conn.close()
        return
    if args.cmd == 'changes':
        if args.site and not db.is_site(args.site):
            sys.exit(f'changes: no site with id {args.site}')
        rows = db.recent_changes(args.site, args.limit + 1)
        if len(rows) > args.limit:
            rows = rows[:args.limit]
            print(f'the newest {len(rows)}; --limit shows more', file=sys.stderr)
        print('\n\n'.join(format_change(r) for r in rows) or 'no changes yet')
        return
    if args.cmd == 'proof-worker':
        from .workers.proof_upgrader import run_loop
        # run_loop runs a pass right away, then hourly
        try:
            run_loop(interval_seconds=3600)
        except (KeyboardInterrupt, SystemExit):
            print('Proof worker shutting down')
        return
    if args.cmd == 'web':
        from waitress import create_server
        from .ui import app
        host = f'[{args.host}]' if ':' in args.host else args.host
        try:
            # The feed reads X-Forwarded-Proto.
            server = create_server(app, host=args.host, port=args.port, clear_untrusted_proxy_headers=False)
        except (OSError, ValueError) as e:
            sys.exit(f'web: cannot listen on {host}:{args.port}: {e}')
        print(f'web UI on http://{host}:{args.port}', flush=True)
        server.run()
        return
    if args.cmd == 'search':
        if not args.query.strip():
            sys.exit('search: nothing to search for')
        rows = db.search_page_versions(args.query, limit=args.limit)
        if not rows:
            print('no results', file=sys.stderr)
        for r in rows:
            print(format_search_hit(r))
        if len(rows) == args.limit and (total := db.search_counts(args.query)[0]) > len(rows):
            print(f'the best {len(rows)} of {total}; --limit shows more', file=sys.stderr)
        return
    if args.cmd == 'verify':
        from .envelope import verify_all
        if args.site and not db.is_site(args.site):  # "0 failed" would read as a pass
            sys.exit(f'verify: no site with id {args.site}')
        try:
            counts, failures = verify_all(args.site, args.allow_unsigned)
        except (OSError, ValueError) as e:
            sys.exit(f'verify: the signing key cannot be used: {e}')
        for vid, url, problems in failures:
            print(printable(f"version {vid}  {url}  {'; '.join(problems)}"))
        print(f"{counts['checked']} versions checked, {len(failures)} failed, {counts['unsigned']} unsigned,"
              f" {counts['text_only']} signed over the text only (stored before signed records)")
        if failures:
            sys.exit(1)
        return
    if args.cmd == 'run':
        def job():
            say('Starting crawl cycle')
            conn = db.get_conn()
            if not conn.execute('SELECT 1 FROM Sites WHERE active=1').fetchone():
                say(f'No site to watch in {db.DB_PATH}; `add-site` adds one')
            conn.close()
            if sw.run_cycle() is False:
                say('Another crawl is still running, nothing done')
                return
            if not sw.not_stored:
                say('Crawl cycle completed')
            conn = db.get_conn()
            for s in conn.execute("SELECT * FROM Sites s WHERE active=1 AND (status!='ok'"
                                  " OR EXISTS (SELECT 1 FROM Pages WHERE site_id=s.id AND status='pending'))").fetchall():
                say(f"{db.site_name(s)}: {s['status']}")
                for line in unread_pages(conn, s['id']):
                    say(line)
            conn.close()
            if sw.changed:
                say(f"{len(sw.changed)} change{'' if len(sw.changed) == 1 else 's'}, `changes` shows them:")
                for url in sw.changed:
                    say(printable(f'  {url}'))
            if sw.not_stored:
                raise sqlite3.OperationalError(f'{sw.not_stored}. Not everything was stored')
        if args.once:
            try:
                job()
            except sqlite3.OperationalError as e:
                sys.exit(f'run: the database {db.DB_PATH} cannot be used: {e}')
            return
        # In this thread, so that Ctrl-C ends a crawl at once.
        while True:
            start = time.time()
            try:
                job()
            except Exception as e:
                logging.getLogger(__name__).exception('The crawl cycle failed; the next one is in 2 hours')
                say(f'The crawl cycle failed: {e}. The next one is in 2 hours')
            # After a cycle that took longer than that, the next full turn: never without a break.
            turns = max(0, time.time() - start) // CYCLE_SECONDS + 1
            wait_until(start + turns * CYCLE_SECONDS)

if __name__ == '__main__':
    try:
        db.init_db()
        main()
        print(end='', flush=True)
    except BrokenPipeError:  # `changes | head`
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(1)
    except KeyboardInterrupt:
        print('\nStopped')
        sys.exit(130)  # what a shell expects after Ctrl-C
