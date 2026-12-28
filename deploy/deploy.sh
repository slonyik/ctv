#!/bin/sh
# Deploy a commit to the live CTV service, which runs from its own checkout, apart from this working tree.
#
#   deploy/deploy.sh            deploy the committed `main`
#   deploy/deploy.sh <ref>      deploy any commit, branch or tag (also to go back to an older one)
#
# Edits in this working tree are never live until you deploy them. Each deploy:
#   1. backs up the database (data/backups/, the newest 10 are kept)
#   2. checks out <ref> in the live checkout (a git worktree, default ../ctv-live)
#   3. reinstalls the Python package only when pyproject.toml changed
#   4. installs the systemd unit if it changed, restarts ctv.service and waits until it answers
# The first run creates the live checkout and its own venv (with the same package versions as this one).
#
# Environment: CTV_LIVE_DIR (live checkout), CTV_DATA_DIR (library data, default <this repo>/data),
# CTV_PORT (default 8000).
set -eu
cd "$(dirname "$0")/.."
REPO=$(pwd)
LIVE=${CTV_LIVE_DIR:-$(dirname "$REPO")/$(basename "$REPO")-live}
DATA=${CTV_DATA_DIR:-$REPO/data}
PORT=${CTV_PORT:-8000}
REF=${1:-main}
USER_NAME=$(id -un)

say() { printf '\033[1m==> %s\033[0m\n' "$*"; }
die() { printf 'deploy: %s\n' "$*" >&2; exit 1; }
# run a noisy command (pip): show its output only when it fails
quiet() { out=$(mktemp); if "$@" >"$out" 2>&1; then rm -f "$out"; else cat "$out"; rm -f "$out"; die "failed: $*"; fi; }

COMMIT=$(git rev-parse --verify --quiet "$REF^{commit}") || die "unknown ref: $REF"
SHORT=$(git rev-parse --short "$COMMIT")
[ -n "$(git status --porcelain --untracked-files=no)" ] && \
  echo "note: this working tree has uncommitted changes; they are NOT deployed (only $REF = $SHORT is)"

# -- 1. live checkout ------------------------------------------------------------------------------------
FRESH=0
if [ ! -d "$LIVE" ]; then
  say "Creating the live checkout $LIVE"
  git worktree add --detach --quiet "$LIVE" "$COMMIT"
  FRESH=1
else
  git -C "$LIVE" rev-parse --git-dir >/dev/null 2>&1 || die "$LIVE exists but is not a git checkout"
  [ -n "$(git -C "$LIVE" status --porcelain --untracked-files=no)" ] && \
    die "the live checkout $LIVE has local edits (someone changed live code directly). Commit them here or run: git -C $LIVE checkout -- ."
fi
OLD=$(git -C "$LIVE" rev-parse HEAD)

# -- 2. database backup ----------------------------------------------------------------------------------
if [ -f "$DATA/ctv.db" ]; then
  mkdir -p "$DATA/backups"
  BACKUP="$DATA/backups/ctv-deploy-$(date +%Y%m%d-%H%M%S)-$(git rev-parse --short "$OLD")-to-$SHORT.db"
  say "Backing up the database to $BACKUP"
  python3 - "$DATA/ctv.db" "$BACKUP" <<'EOF'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)   # consistent online snapshot, safe while CTV runs
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.execute("PRAGMA journal_mode=DELETE")
dst.close(); src.close()
EOF
  ls -1t "$DATA"/backups/ctv-deploy-*.db | tail -n +11 | while read -r f; do rm -f "$f"; done
fi

# -- 3. code + packages ----------------------------------------------------------------------------------
if [ "$FRESH" = 0 ]; then
  say "Live code: $(git -C "$LIVE" log -1 --format='%h %s' "$OLD")"
  git -C "$LIVE" checkout --detach --quiet "$COMMIT"
fi
say "Deploying:  $(git log -1 --format='%h %s' "$COMMIT")"

if [ ! -x "$LIVE/.venv/bin/python" ]; then
  say "Creating the live venv (same package versions as $REPO/.venv)"
  python3 -m venv "$LIVE/.venv"
  quiet "$LIVE/.venv/bin/pip" install --upgrade pip
  if [ -x "$REPO/.venv/bin/pip" ]; then
    PINS=$(mktemp)
    "$REPO/.venv/bin/pip" freeze --exclude-editable | grep -vi '^ctv[ =]' > "$PINS" || true
    quiet "$LIVE/.venv/bin/pip" install -r "$PINS"
    rm -f "$PINS"
  fi
  quiet "$LIVE/.venv/bin/pip" install -e "$LIVE"
elif ! git diff --quiet "$OLD" "$COMMIT" -- pyproject.toml; then
  say "pyproject.toml changed: reinstalling the package"
  quiet "$LIVE/.venv/bin/pip" install -e "$LIVE"   # no --upgrade: CTV updates yt-dlp & co. itself, self-tested
fi

# -- 4. systemd unit + restart ---------------------------------------------------------------------------
UNIT=$(mktemp)
sed -e "s|@APP_DIR@|$LIVE|g" -e "s|@DATA_DIR@|$DATA|g" -e "s|@USER@|$USER_NAME|g" "$LIVE/deploy/ctv.service" > "$UNIT"
if ! cmp -s "$UNIT" /etc/systemd/system/ctv.service; then
  say "Installing the systemd unit (runs $LIVE)"
  sudo cp "$UNIT" /etc/systemd/system/ctv.service
  sudo systemctl daemon-reload
  sudo systemctl enable --quiet ctv.service
fi
rm -f "$UNIT"

say "Restarting ctv.service"
sudo systemctl restart ctv.service
i=0
until curl -fs -o /dev/null "http://127.0.0.1:$PORT/api/health"; do
  i=$((i + 1))
  GIVE_UP=0
  [ "$i" -ge 60 ] && GIVE_UP=1                                                  # no answer within a minute
  [ "$i" -ge 10 ] && ! systemctl is-active --quiet ctv.service && GIVE_UP=1    # or it keeps crashing
  if [ "$GIVE_UP" = 1 ]; then
    journalctl -u ctv.service -n 30 --no-pager || true
    echo
    echo "deploy: CTV did not come up with $SHORT. To go back to the previous code:"
    echo "  deploy/deploy.sh $(git rev-parse --short "$OLD")"
    [ -n "${BACKUP:-}" ] && echo "If it changed the database, restore it first (service stopped): cp $BACKUP $DATA/ctv.db; rm -f $DATA/ctv.db-wal $DATA/ctv.db-shm"
    exit 1
  fi
  sleep 1
done
say "Live: $SHORT (port $PORT, logs: journalctl -u ctv -f)"
