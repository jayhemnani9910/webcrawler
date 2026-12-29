#!/usr/bin/env bash
#!/usr/bin/env bash
# Install systemd unit and timer for website-watcher (requires root)
set -euo pipefail
BASEDIR="$(cd "$(dirname "$0")" && pwd)"
SERVICE_SRC="$BASEDIR/systemd/website-watcher.service"
TIMER_SRC="$BASEDIR/systemd/website-watcher.timer"
ENV_FILE="/etc/default/website-watcher"
DATA_DIR="/var/lib/website-watcher"

if [ "$EUID" -ne 0 ]; then
  echo "This script must be run as root to install systemd units. Use sudo." >&2
  exit 1
fi

# create data dir and a dedicated user if it does not exist
if ! id -u website-watcher >/dev/null 2>&1; then
  useradd --system --home "$DATA_DIR" --shell /usr/sbin/nologin website-watcher || true
fi
mkdir -p "$DATA_DIR"
chown website-watcher:website-watcher "$DATA_DIR"

# The checkout's own virtualenv when there is one, else the system python3.
PYTHON="$BASEDIR/.venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"
# Try it as the service user: a checkout in a private home directory, or missing
# packages, would otherwise only show up as a failed unit in the journal.
if ! (cd "$BASEDIR" && runuser -u website-watcher -- "$PYTHON" -B -c 'import src.db, src.ui, src.crawler'); then
  echo "User website-watcher cannot run $PYTHON in $BASEDIR." >&2
  echo "Put the checkout somewhere it can read (for example /opt) and install requirements.txt there." >&2
  exit 1
fi

# write a simple env file for the service (can be edited by admin). One that is
# there stays: writing it again threw away the admin's edits, WPS_DB_PATH included.
[ -e "$ENV_FILE" ] || cat > "$ENV_FILE" <<EOF
# Environment for website-watcher service
WPS_DB_PATH=${WPS_DB_PATH:-$DATA_DIR/watcher.db}
WPS_LOG_DIR=${WPS_LOG_DIR:-$DATA_DIR/logs}
WPS_KEYS_DIR=${WPS_KEYS_DIR:-$DATA_DIR/keys}
WPS_ANCHOR_DIR=${WPS_ANCHOR_DIR:-$DATA_DIR/anchors}
ARCHIVEBOX_INDEX_JSON=${ARCHIVEBOX_INDEX_JSON:-}
PYTHONUNBUFFERED=1
EOF
# A file from an older version lacks these, and the service cannot write to the
# checkout, where logs, keys and anchors go without them.
for setting in "WPS_LOG_DIR=$DATA_DIR/logs" "WPS_KEYS_DIR=$DATA_DIR/keys" "WPS_ANCHOR_DIR=$DATA_DIR/anchors"; do
  grep -q "^${setting%%=*}=" "$ENV_FILE" || printf '\n%s\n' "$setting" >> "$ENV_FILE"
done
# A webhook address or the admin token goes in there; not for every user to read.
chown root:website-watcher "$ENV_FILE"
chmod 640 "$ENV_FILE"

# The unit ships with __BASEDIR__ and __PYTHON__ placeholders because it has to
# point at wherever this repo was installed, which only this script knows.
sed "s|__BASEDIR__|$BASEDIR|g; s|__PYTHON__|$PYTHON|g" "$SERVICE_SRC" > /etc/systemd/system/website-watcher.service
cp "$TIMER_SRC" /etc/systemd/system/website-watcher.timer
systemctl daemon-reload
systemctl enable --now website-watcher.timer
echo "Installed and enabled website-watcher.timer"
echo "Settings: $ENV_FILE (what was there already is kept)"
echo "The service has its own database. Add a site to it with:"
echo "  sudo runuser -u website-watcher -- sh -c 'cd $BASEDIR && set -a && . $ENV_FILE && $PYTHON -m src.main add-site https://example.com'"
