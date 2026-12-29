import shutil
import subprocess
import json
from typing import Optional
import os
from pathlib import Path
import time
import logging

logger = logging.getLogger(__name__)

# Seconds before an archivebox subprocess is abandoned, so one hung archive cannot stall a crawl.
ARCHIVEBOX_TIMEOUT = 300

def archivebox_available() -> bool:
    return shutil.which("archivebox") is not None


def archive_url(url: str, archivebox_args: Optional[list]=None) -> dict:
    """Call ArchiveBox CLI to archive a single URL. Returns parsed JSON if available, else a minimal dict.

    Requires `archivebox` on PATH. This function uses `archivebox add --json <url>` when available.
    """
    if not archivebox_available():
        # Not installed: retrying a missing binary only slept 6 seconds per page
        # before the crawler fell back to a direct fetch anyway.
        return {}
    cmd = ["archivebox", "add", "--json", url]
    if archivebox_args:
        cmd = ["archivebox", "add", "--json"] + archivebox_args + [url]
    # run with simple retries to handle transient failures
    last_exc = None
    for attempt in range(3):
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=ARCHIVEBOX_TIMEOUT)
            out = p.stdout.strip()
            try:
                return json.loads(out)
            except Exception:
                return {"raw_output": out}
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError) as e:
            last_exc = e
            # try without --json as fallback on first failure
            if attempt == 0:
                try:
                    p = subprocess.run(
                        ["archivebox", "add", url], capture_output=True, text=True, check=True, timeout=ARCHIVEBOX_TIMEOUT
                    )
                    return {"raw_output": p.stdout}
                except Exception as e2:
                    last_exc = e2
            # wait briefly before retrying
            time.sleep(1 + attempt)
            continue
    # Empty, not an error dict: callers treat any non-empty dict as a successful archive.
    logger.warning('archivebox add failed for %s: %s %s', url, last_exc, getattr(last_exc, 'stderr', ''))
    return {}


def read_archived_html_from_meta(meta: dict, url: str) -> str:
    """Best-effort: given ArchiveBox JSON metadata, try to locate the archived HTML file and return its contents."""
    # Never 'path': ArchiveBox fills it with the path of the URL, so a link to
    # /etc/passwd on a watched site had this machine's own file stored as the page.
    possible_keys = ['outfile', 'out_path', 'output_path', 'file', 'output']
    for k in possible_keys:
        v = meta.get(k)
        if not v:
            continue
        p = Path(v)
        if p.is_file():
            try:
                return p.read_text(encoding='utf-8', errors='replace')
            except Exception:
                continue
    return ''


def list_archives_json() -> list:
    """Return the list of archive entries as parsed JSON from `archivebox list --json`."""
    # allow user to point to a pre-generated index JSON via env var for deterministic parsing
    # allow config file to provide an index path as well
    idx_path = os.environ.get('ARCHIVEBOX_INDEX_JSON')
    if not idx_path:
        try:
            from .config import get_archive_index
            idx_path = get_archive_index()
        except Exception:
            idx_path = None
    if idx_path:
        try:
            p = Path(idx_path)
            if p.is_file():
                return json.loads(p.read_text(encoding='utf-8'))
            logger.warning('archivebox index configured at %s but the file does not exist', idx_path)
        except Exception as e:
            logger.warning('archivebox index at %s could not be read: %s', idx_path, e)
    try:
        p = subprocess.run(
            ["archivebox", "list", "--json"], capture_output=True, text=True, check=True, timeout=ARCHIVEBOX_TIMEOUT
        )
        out = p.stdout.strip()
        try:
            return json.loads(out)
        except Exception:
            return []
    except Exception as e:
        logger.warning('archivebox list --json fallback failed: %s', e)
        return []


def find_archive_entry_for_url(url: str) -> dict:
    """Try to find the best matching archive entry for `url` in ArchiveBox's index."""
    entries = list_archives_json()
    # entries are typically dicts with 'url', 'out_path', 'timestamp' etc.
    # Exact matches only (ignoring a trailing slash). A substring match handed a
    # subpage the site root's snapshot, which was then stored as that page.
    # A URL archived on several crawls has several entries. Take the newest:
    # the first match could be an old snapshot, which hid the change just archived.
    best, best_ts = {}, None
    for e in entries:
        try:
            u = e.get('url') or e.get('source_url') or ''
            if not (u and u.rstrip('/') == url.rstrip('/')):
                continue
            try:
                ts = float(e.get('timestamp') or 0)
            except (TypeError, ValueError):
                ts = 0.0
            if best_ts is None or ts > best_ts:
                best, best_ts = e, ts
        except Exception:
            continue
    return best


def get_archived_html(url: str) -> (str, dict):
    """High-level: find an archive entry for url and read its archived HTML if possible.

    Returns (html_text, entry_dict) — entry_dict may be empty if none found.
    """
    entry = find_archive_entry_for_url(url)
    if not entry:
        return '', {}
    # try common fields
    for k in ['outfile', 'out_path', 'output_path', 'file']:  # not 'path', see above
        v = entry.get(k)
        if v:
            p = Path(v)
            if p.is_file():
                try:
                    return p.read_text(encoding='utf-8', errors='replace'), entry
                except Exception:
                    pass
    # try to get snapshot dir and look for index.html
    out_dir = entry.get('out_dir') or entry.get('output') or entry.get('dir')
    if out_dir:
        pdir = Path(out_dir)
        for candidate in ['index.html', 'out.html', 'snapshot.html']:
            p = pdir / candidate
            if p.is_file():
                try:
                    return p.read_text(encoding='utf-8', errors='replace'), entry
                except Exception:
                    pass
    html = read_archived_html_from_meta(entry, url)
    return (html, entry) if html else ('', entry)


def archive_and_wait(url: str, timeout: int = 300, poll_interval: int = 5, archivebox_args: Optional[list]=None) -> dict:
    """Request ArchiveBox to archive `url` (best-effort) and poll the ArchiveBox index until an entry appears or timeout.

    Returns the matched archive entry dict on success, or an empty dict on failure/timeout. This function will call
    `archive_url` to request archiving and then repeatedly call `find_archive_entry_for_url` / `list_archives_json` to wait
    for the produced snapshot.
    """
    start = time.time()
    # Attempt to trigger archive (best-effort)
    try:
        archive_url(url, archivebox_args=archivebox_args)
    except Exception:
        # ignore errors from triggering archive; we'll still poll the index in case another process produced it
        pass

    # Poll index until we find an entry or timeout
    while True:
        entry = find_archive_entry_for_url(url)
        if entry:
            return entry
        if time.time() - start > timeout:
            return {}
        time.sleep(poll_interval)
