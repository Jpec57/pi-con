# Pi-Con photo display — stable release, 2026-12-13

## Production record

The photo-size correction is the hash-pinned CSS overlay served by `pi_con.ui`.
It links the stylesheet into the response in memory; the protected historical
HTML A and its backup remain unchanged.

- Production `ui.py` produced from the audited source: SHA-256
  `94976ee04d74ffd16a5f3a9ed7cb740310f298937905a43bd5a152dcb1615c02`.
- Stylesheet: `src/pi_con/static/photo-fullscreen.css`, SHA-256
  `930c2b2a135a8ab8502d1a6768691f89c015d878fae75848e344ecad5c68b375`.
- Historical HTML A and its backup: SHA-256
  `209a58508c64961d859ca44f75eae5101f1ff10377f8e56cc2c3e224c13e7bcc`.
- HTTP validation reported for production: `/` and `/healthz` returned 200.
- Physical validation reported by the owner: the corrected photos were checked
  on the Raspberry Pi 4's 480 × 320 display. Software tests and HTTP checks do
  not substitute for this physical observation.

The direct deployer patches only the three unique anchors of the audited
`ui.py`, checks its original SHA-256, serves the external CSS only when its
SHA-256 matches the pin, and leaves HTML A, its backup, V3 state, and journal
untouched. Its transaction stores a verified original `ui.py` snapshot and
supports rollback. The deployer tests use the exact audited production source
fixture and cover startup readiness and already-restored rollback behavior.

## Verification

Run the focused checks from the repository root:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 experiments/picon-ui-optimization-D/photo-fullscreen-css-overlay/test_direct_deploy.py
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src python3 tests/test_photo_css_extension.py
```

To verify that the exact audited production `ui.py` plus the patcher produces
the deployed module hash:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 - <<'PY'
import hashlib
import runpy
from pathlib import Path

pkg = Path("experiments/picon-ui-optimization-D/photo-fullscreen-css-overlay")
deployer = runpy.run_path(str(pkg / "deploy_photo_css_direct.py"))
source = (pkg / "tests/fixtures/ui-production-a9cb430f.py").read_bytes()
patched = deployer["patch_ui"](source)
print("production_ui_sha256=" + hashlib.sha256(patched).hexdigest())
print("css_sha256=" + hashlib.sha256((pkg / "photo-fullscreen.css").read_bytes()).hexdigest())
PY
```

Expected output:

```text
production_ui_sha256=94976ee04d74ffd16a5f3a9ed7cb740310f298937905a43bd5a152dcb1615c02
css_sha256=930c2b2a135a8ab8502d1a6768691f89c015d878fae75848e344ecad5c68b375
```
