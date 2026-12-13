#!/usr/bin/env bash
# Sign the Pi in with your ChatGPT plan: ./scripts/chatgpt-login.sh   (--logout to disconnect)
# The sign-in runs on the Pi; the SSH tunnel brings your browser's answer (http://127.0.0.1:1455) back to it,
# so the tokens are only ever stored on the Pi.
set -euo pipefail
cd "$(dirname "$0")/.."

env_host="${PI_HOST:-}"
if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi
[ -z "$env_host" ] || PI_HOST="$env_host"
: "${PI_HOST:?Set PI_HOST in .env (see .env.example)}"
PI_USER="${PI_USER:-pi}"
PI_TARGET_DIR="${PI_TARGET_DIR:-/home/$PI_USER/pi-con}"

SSH_OPTS=(-p "${PI_PORT:-22}" -o StrictHostKeyChecking=accept-new -o ExitOnForwardFailure=yes)
if [ -n "${PI_SSH_KEY_PATH:-}" ]; then
  SSH_OPTS+=(-i "${PI_SSH_KEY_PATH/#\~/$HOME}" -o IdentitiesOnly=yes)
fi

action=--chatgpt-login
[ "${1:-}" = "--logout" ] && action=--chatgpt-logout
exec ssh -t "${SSH_OPTS[@]}" -L 1455:127.0.0.1:1455 "$PI_USER@$PI_HOST" "cd '$PI_TARGET_DIR' && .venv/bin/pi-con $action"
