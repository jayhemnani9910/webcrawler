import json
import re
from pathlib import Path


def test_prometheus_targets_watcher_web_port():
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / 'Dockerfile').read_text()
    cmd_line = next(line for line in dockerfile.splitlines() if line.startswith('CMD '))
    cmd = json.loads(cmd_line.removeprefix('CMD '))
    port = cmd[cmd.index('--port') + 1]

    config = (root / 'docker' / 'prometheus.yml').read_text()
    assert re.findall(r'\bwatcher:(\d+)\b', config) == [port]
