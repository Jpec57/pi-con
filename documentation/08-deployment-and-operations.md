# 08 Deployment and operations

## Development and deployment

The owner confirmed that V3 retirement succeeded. Pi-Con was active, the installed HTML was unchanged and the archive was verified. Do not rerun retirement. The experimental sudoers profiles and transactions are retired.

The reference checkout is `/home/don_julius/Development/pi-con-main-review`. Use Codex Desktop and retain the managed permissions. The runtime can restrict the GCR socket or LAN access even when an execpolicy rule allows a launcher. Do not bypass these restrictions. The ASUS terminal remains available to the owner.

## Closeout — 2026-12-27

The owner reported `DEPLOY=PASS` for commit
`ba8064f6e6dc5af571befd5df4042bd24a758051` at 20:48 on ASUS.
This is the production confirmation; no additional deployment is required.

| Objective | Outcome |
|---|---|
| 1. Codex | Desktop and managed permissions retained. Runtime access to LAN/GCR can still be restricted; use the ASUS terminal for deployment. |
| 2. HTTP delay | No mandatory readiness wait during deployment. |
| 3. SSH | Existing dedicated configuration and GCR agent retained. |
| 4. V3 | Retirement previously confirmed by the owner; no V3 operation repeated. |
| 5. Sudoers | Experimental profile removal previously confirmed; no privilege changes. |
| 6. Transactions | Historical cleanup previously confirmed; no transaction framework added. |
| 7. Tests | Existing tests remain available for targeted development checks. |
| 8. HTTP validation | `picon-health` remains an independent diagnostic and cannot trigger rollback. |
| 9. Display | Installation has no automatic backup or verification; explicit backup, verification and restoration remain available. |

The functional roadmap resumes in `PROJECT.md`. The next priority is the
intermittent local STT worker timeout reported in the functional log.

## Standard deployment

The installed `picon-deploy` resolves the reference checkout's committed HEAD once and archives that exact commit. It prints the SHA before transfer and never deploys uncommitted changes. Review the SHA before approving deployment. No push is required. The installed launcher is a root-owned snapshot; when its source changes, review and install the matching snapshot first with `operations/asus/install.sh` from the reference checkout. The installer does not contact the Pi. It accepts replacement of the known previous Pi-Con launcher and refuses unknown replacements.

The launcher uses the dedicated SSH configuration, GCR agent and strict host-key checking. It updates the application, including packaged HTML, and requests one service restart. It preserves existing personal settings, secrets, data and models. A successful command means the deployment commands completed and the restart was requested. It does not certify HTTP readiness.

For a normal direct deployment, `./scripts/deploy.sh --main` fetches and archives `origin/main`; without `--main` it uses the current checkout. Add `--backup` to either command only when an application backup is desired. Backups go to `/home/pi-con/.local/state/pi-con/backups/` and are verified before the update. Existing backups are never removed by deployment.

Run `/usr/local/bin/picon-health` independently for the service and HTTP diagnostic. Its failure does not roll back or invalidate a completed deployment. Tests such as `pytest` are available for targeted development checks and are not a deployment prerequisite.

## Display installation

`scripts/install-display.sh` installs the display, touch, LXDE and Chromium kiosk configuration. Installation does not run the optional verification or create a backup automatically. Run `--backup` separately to capture the managed files before installation, `--verify` to diagnose the configuration, and `--restore` to restore an explicitly captured backup. Historical backups remain available. No reboot is performed by the installer.

## Recovery

Resolve a failed transfer or package installation before retrying. If an application backup was explicitly created, inspect it with `tar -tzf` before restoring its application files on the Pi. Personal configuration and data are outside that archive. Recovery is manual; HTTP errors do not trigger rollback. The current installed HTML path is `/home/pi-con/pi-con/.venv/lib/python3.13/site-packages/pi_con/static/index.html`.

## The systemd unit

```
[Unit]   After=network-online.target sound.target user@<uid>.service   Wants=user@<uid>.service
[Service] User=<service user>   SupplementaryGroups=audio
          Environment=XDG_RUNTIME_DIR=/run/user/<uid>
          WorkingDirectory=~/pi-con   ExecStart=~/pi-con/.venv/bin/pi-con
          Restart=always   RestartSec=3
```

`<uid>` is computed on the Pi at deploy time. `XDG_RUNTIME_DIR` is what gives the service the `pulse` audio device (doc 06). The service runs as the normal user, not root, and starts at boot.

## State on the Pi (`~/pi-con`)

| Path | Content | Safe to delete? |
|---|---|---|
| `.env` | Secrets and Home Assistant token (mode 600) | No |
| `.state/secrets.json`, `ai.json`, `tts.json` | Keys saved from the UI, AI and voice choices | Yes (back to `.env` and settings defaults) |
| `.state/recordings/` | The last 5 sentences (WAV + JSON) | Yes |
| `models/` | Wake word, French STT, Piper voice, Needle | Yes, re-downloaded by the next deploy (slowly: see below) |
| `.venv/` | Python environment | No; reused and updated only to satisfy declared requirements |
| `~/homeassistant` | Home Assistant Core, its own venv | No |

## Running day to day

- Logs: `ssh <pi> journalctl -fu pi-con`; the last lines are also in the UI (gear, Recent logs).
- Restart: `ssh <pi> sudo systemctl restart pi-con`, or the "Restart app" button.
- Which devices exist: `ssh <pi> ~/pi-con/.venv/bin/pi-con --list-devices`. Set `audio_device` (microphone) and `tts.output_device` (speaker) by index or by name substring.
- The microphone and the stream watchdog: doc 02.

## Home Assistant

HA Core runs natively on the Pi (`scripts/install-ha.sh`, about 730 MB, systemd unit `homeassistant`, port 8123), no Docker. A camera is the "generic" integration with its RTSP URL. The long-lived HA token and the RTSP credentials live only in `.env` files, never in git or the browser. `scripts/ha_setup.py` creates the admin user and the token.

## Known operational traps (all hit at least once)

| Symptom | Cause | Fix |
|---|---|---|
| Deploy "stuck" on `pip` | A stalled IPv6 download from PyPI; `pip` never noticed the dead connection | Retries and timeout are now in `deploy.sh`; kill the hung `pip` and rerun |
| Deploy "stuck" on the voice or model download | Hugging Face reaches the Pi at about 80 KB/s | Copy the file from the Mac (`scp models/tts-fr/* pi:pi-con/models/tts-fr/`) and redeploy |
| `raspberrypi.local` does not resolve | mDNS dropped on the Mac | `PI_HOST=<ip> ./scripts/deploy.sh` |
| AI answer understood but nothing shown or heard | A browser tab older than the deploy (fixed: pages reload themselves) | Reload the tab |
| AI answers are silent | No audio device for the service (fixed), or nothing connected to HDMI | Doc 06 |
| `CERTIFICATE_VERIFY_FAILED` downloading on the Mac | python.org Python has no CA bundle | Run "Install Certificates.command" or set `SSL_CERT_FILE` to certifi's bundle |
| `input overflow` warnings | About one per second on the Pi; cause not found | Try another USB port or a powered hub |
| Native `recursive_mutex lock failed` at the end of a full `pytest` run | Not investigated; all tests pass | None |

## Testing

`pytest` (venv in `.venv`, `pip install -e ".[dev]"`). Tests use fakes for the microphone, the speaker, the network and the providers; none needs hardware or internet. There is **no CI workflow in the repository today** (the README and `PROJECT.md` still mention one). GitHub-hosted runners could never reach a Pi on a home network, so deployment stays a manual step from the Mac.
