import shutil
import subprocess
import json
from typing import Optional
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
