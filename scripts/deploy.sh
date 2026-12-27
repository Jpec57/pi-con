#!/usr/bin/env bash
# Update Pi-Con on the Raspberry Pi. Run: ./scripts/deploy.sh
set -euo pipefail
cd "$(dirname "$0")/.."

UPDATE_MAIN=0
MAKE_BACKUP=0
for option in "$@"; do
  case "$option" in
    --main) UPDATE_MAIN=1 ;;
    --backup) MAKE_BACKUP=1 ;;
    *) echo "Usage: ./scripts/deploy.sh [--main] [--backup]" >&2; exit 2 ;;
  esac
done

REPO_ROOT="$PWD"
TEMP_SOURCE=""
cleanup() { [ -z "$TEMP_SOURCE" ] || rm -rf -- "$TEMP_SOURCE"; }
trap cleanup EXIT

env_host="${PI_HOST:-}"
if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi
[ -z "$env_host" ] || PI_HOST="$env_host"
: "${PI_HOST:=pi-con}"
[[ $PI_HOST == pi-con ]] || {
  echo "PI_HOST must use the SSH config alias 'pi-con'" >&2
  exit 2
}
PI_TARGET_DIR=/home/pi-con/pi-con
SERVICE=pi-con
PI_USER=pi-con

APP_SOURCE="$REPO_ROOT"
if [ "$UPDATE_MAIN" -eq 1 ]; then
  echo "==> Fetching origin/main without changing the local worktree"
  git -C "$REPO_ROOT" fetch --quiet origin main
  TEMP_SOURCE="$(mktemp -d "${TMPDIR:-/tmp}/picon-main.XXXXXXXX")"
  git -C "$REPO_ROOT" archive --format=tar origin/main | tar -xf - -C "$TEMP_SOURCE"
  APP_SOURCE="$TEMP_SOURCE"
fi

SSH_OPTS=(-o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10)
pi() { ssh "${SSH_OPTS[@]}" "$PI_HOST" "$@"; }

echo "==> Checking SSH alias, sudo and Raspberry Pi runtime"
pi "id -un && uname -m && python3 --version && sudo -n true"
pi "mkdir -p '$PI_TARGET_DIR'"

if [ "$MAKE_BACKUP" -eq 1 ]; then
echo "==> Backing up the installed application before updating"
pi "bash -s" <<'BACKUP'
set -euo pipefail
cd /home/pi-con/pi-con
if [ ! -e src ] && [ ! -e .venv ]; then
  echo 'No existing application to back up.'
  exit 0
fi
for item in pyproject.toml README.md requirements-pi.txt src .venv; do
  [ -e "$item" ] || { echo "Incomplete installation: missing $item" >&2; exit 1; }
done
backup_dir=/home/pi-con/.local/state/pi-con/backups
umask 077
mkdir -p "$backup_dir"
archive=$(mktemp "$backup_dir/application-XXXXXXXX.tar.gz")
trap 'rm -f -- "$archive"' EXIT
tar -czf "$archive" pyproject.toml README.md requirements-pi.txt src .venv
tar -tzf "$archive" >/dev/null
trap - EXIT
echo "Application backup verified: $archive"
BACKUP
fi

echo "==> Updating application code (personal config and data are excluded)"
COPYFILE_DISABLE=1 tar --no-xattrs -czf - -C "$APP_SOURCE" pyproject.toml README.md requirements-pi.txt src \
  | pi "tar xzf - -C '$PI_TARGET_DIR'"

# Seed defaults only for a new installation. Existing personal settings and skills remain untouched.
seed_config() {
  local name="$1" source="$APP_SOURCE/config/$1" destination="$PI_TARGET_DIR/config/$1"
  [ -f "$source" ] || return 0
  pi "mkdir -p '$PI_TARGET_DIR/config'; if [ -e '$destination' ] || [ -L '$destination' ]; then cat >/dev/null; else umask 077; tmp='$PI_TARGET_DIR/config/.$name.default.'\$\$; cat > \"\$tmp\"; chmod 0644 \"\$tmp\"; if ln \"\$tmp\" '$destination' 2>/dev/null; then :; elif [ -e '$destination' ] || [ -L '$destination' ]; then :; else rm -f \"\$tmp\"; exit 1; fi; rm -f \"\$tmp\"; fi" < "$source"
}
seed_config settings.json
seed_config skills.json

echo "==> Installing only missing system packages"
pi "bash -s" <<REMOTE
set -euo pipefail
missing=0
dpkg -s libportaudio2 >/dev/null 2>&1 || missing=1
if [ ! -x '$PI_TARGET_DIR/.venv/bin/python' ]; then
  dpkg -s python3-venv >/dev/null 2>&1 || missing=1
fi
if [ "\$missing" -eq 1 ]; then
  sudo -n apt-get update -qq
  sudo -n apt-get install -y --no-install-recommends libportaudio2 python3-venv
fi
if [ ! -x '$PI_TARGET_DIR/.venv/bin/python' ]; then
  python3 -m venv '$PI_TARGET_DIR/.venv'
fi
cd '$PI_TARGET_DIR'
.venv/bin/python -m pip install --quiet --disable-pip-version-check -r requirements-pi.txt
.venv/bin/python -m pip install --quiet --disable-pip-version-check --no-deps 'openwakeword>=0.6,<0.7'
.venv/bin/python -m pip install --quiet --disable-pip-version-check --no-deps --force-reinstall .
.venv/bin/pi-con --download-models

fragment=\$(systemctl show -p FragmentPath --value '$SERVICE')
if [ -z "\$fragment" ]; then
  uid=\$(id -u '$PI_USER')
  sudo -n tee /etc/systemd/system/$SERVICE.service >/dev/null <<UNIT
[Unit]
Description=Pi-Con voice assistant
After=network-online.target sound.target user@\$uid.service
Wants=user@\$uid.service

[Service]
User=$PI_USER
SupplementaryGroups=audio
Environment=XDG_RUNTIME_DIR=/run/user/\$uid
WorkingDirectory=$PI_TARGET_DIR
ExecStart=$PI_TARGET_DIR/.venv/bin/pi-con
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT
  sudo -n systemctl daemon-reload
  sudo -n systemctl enable $SERVICE
elif [ "\$fragment" = /dev/null ]; then
  echo 'pi-con.service is masked; refusing to replace it' >&2
  exit 1
else
  echo "Keeping existing service unit: \$fragment"
fi

sudo -n systemctl restart $SERVICE
echo 'DEPLOY=PASS application updated and service restart requested. HTTP diagnostics are optional.'

REMOTE

PI_URL_HOST=$(ssh "${SSH_OPTS[@]}" -G "$PI_HOST" | awk '$1 == "hostname" { print $2; exit }')
echo "==> Pi-Con updated at http://${PI_URL_HOST:-$PI_HOST}:8080"
