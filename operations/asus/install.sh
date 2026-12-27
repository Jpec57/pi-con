#!/bin/bash
set -Eeuo pipefail
if (( $# != 0 )); then echo 'This installer accepts no arguments' >&2; exit 2; fi
[[ $(id -u) == 1000 && $(id -un) == don_julius ]] || { echo 'Run as don_julius on ASUS' >&2; exit 1; }
cd /home/don_julius/Development/pi-con-main-review/operations/asus
sha256sum --check --status <<'SUMS' || { echo 'Launcher checksum mismatch' >&2; exit 1; }
bccecfcbc6dc4fa94a3bee6c1c3e20147c5cfbcc2255bf342327dfd032547af2  picon-health
711f2b7e4891e033096f02f9e351c7a7a2435b53395b689760829661b293bd37  picon-deploy
f7b02ad1a7367172531c6d0890295f07a77cb86d2117e7fec56a4a5dece8c035  picon.rules
SUMS
for name in picon-health picon-deploy; do bash -n "$name"; done
awk '/^set -euo pipefail$/ {capture=1} /^PICON_DEPLOY_BODY$/ {capture=0} capture' picon-deploy | bash -n
rules_dir=/home/don_julius/.codex/rules
rules_file="$rules_dir/picon.rules"
if [[ -L "$rules_file" ]] || { [[ -e "$rules_file" ]] && ! cmp -s picon.rules "$rules_file"; }; then
  echo "Existing different rules file: $rules_file" >&2
  exit 1
fi
for name in picon-health picon-deploy; do
  destination="/usr/local/bin/$name"
  if sudo test -L "$destination"; then
    echo "Refusing launcher symlink: $destination" >&2
    exit 1
  fi
  if sudo test -e "$destination" && ! sudo cmp -s "$name" "$destination"; then
    # Only the previously installed Pi-Con deploy launcher may be replaced.
    current=$(sudo sha256sum "$destination" | cut -d' ' -f1)
    if [[ $name != picon-deploy || $current != 75385cba263b84c42ae95a569869cb514cff7377df6b2720fd487f18791b55c3 ]]; then
      echo "Existing different launcher: $destination" >&2
      exit 1
    fi
  fi
done
root_stage=$(sudo mktemp -d /usr/local/bin/.picon-install.XXXXXXXX)
cleanup_install() {
  sudo -n rm -f -- "$root_stage/picon-health" "$root_stage/picon-deploy" || return
  sudo -n rmdir -- "$root_stage" || true
}
trap cleanup_install EXIT
for name in picon-health picon-deploy; do
  sudo install -o root -g root -m 0755 "$name" "$root_stage/$name"
done
[[ $(sudo sha256sum "$root_stage/picon-health" | cut -d' ' -f1) == bccecfcbc6dc4fa94a3bee6c1c3e20147c5cfbcc2255bf342327dfd032547af2 ]] || { echo 'Health launcher checksum mismatch' >&2; exit 1; }
[[ $(sudo sha256sum "$root_stage/picon-deploy" | cut -d' ' -f1) == 711f2b7e4891e033096f02f9e351c7a7a2435b53395b689760829661b293bd37 ]] || { echo 'Deploy launcher checksum mismatch' >&2; exit 1; }
for name in picon-health picon-deploy; do
  sudo install -o root -g root -m 0755 "$root_stage/$name" "/usr/local/bin/$name"
done
mkdir -p "$rules_dir"
install -m 0644 picon.rules "$rules_file"
printf '%s  %s\n' f7b02ad1a7367172531c6d0890295f07a77cb86d2117e7fec56a4a5dece8c035 "$rules_file" | sha256sum --check --status || { echo 'Installed rules checksum mismatch' >&2; exit 1; }
echo 'Pi-Con launchers and Codex rules installed. No Raspberry connection was made.'
