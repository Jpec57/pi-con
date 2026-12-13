# Optional local Pi-Con UI stylesheet

The application supports an administrator-managed stylesheet at
`/etc/pi-con/ui-overrides.css`. The file is outside the Python package and is
not created, copied, or packaged by a normal source install. When it is absent,
the HTML response and `/static/local-overrides.css` behavior remain the stock
UI and a 404, respectively.

When present, the service reads only a regular, non-symlink file from the fixed
path. The parent directory and file must be root-owned and not writable by
group or others; the stylesheet is limited to 64 KiB. The link is inserted in
the HTML response in memory, after the built-in stylesheet. The tracked
`static/index.html` is not edited. Unsafe, missing, or oversized files are
ignored, leaving the stock UI in place.

## Keeping personal styling local

Personal CSS content belongs in `/etc/pi-con/ui-overrides.css` on the intended
device and must not be copied into this repository. A standard install without
that local file serves the stock UI. For a production migration, preserve the
exact current `ui.py`, the packaged CSS, and the previous external-path state.
Copy and verify the external CSS before activating the common UI code; leave the
packaged CSS untouched until the rollback window has passed. Then install the
common UI code atomically, restart the service once, and verify `/`,
`/healthz`, the external stylesheet response, and the intended device display.
On failure, restore the saved module and prior external-path state, restart,
and verify the old CSS route and HTTP health. This document does not authorize
or perform production changes.

Do not use `scripts/deploy.sh` for this targeted transition: it overwrites
application configuration and has no transactional rollback. The production
module must be hash-checked against the audited source before applying a
targeted patch; unexpected source stops the operation for review.

To return to the stock interface, retain a backup of the local stylesheet and
remove it from the fixed path; the next Pi-Con service start will serve the
stock UI without a repository change.

## Local checks

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 tests/test_local_ui_css_override.py
```
