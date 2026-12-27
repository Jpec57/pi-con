# Pi-Con — project tracker

Living document. **Read this first, and update the requirements, decisions, status and log as the project moves.**

The detailed design (architecture, audio and speech to text, privacy and data flows, AI mode, skills, voice, UI, deployment) and the numbered decision log are in [`documentation/`](documentation/README.md); keep both in step.

## Goal

A French-speaking voice home assistant on a Raspberry Pi. Say a wake word, speak an order, and the Pi either performs a local action or forwards the request to an LLM. Develop on a Mac, deploy to the Pi natively over SSH (no Docker), and use as much of the Pi's hardware as is practical.

## Requirements (confirmed by the owner, 2026-09-20)

| Topic | Answer |
|---|---|
| Hardware | Raspberry Pi **4 or 5**, **64-bit** OS (`linux/arm64`). Only these are supported. |
| Network | Pi is on the owner's **home LAN** (not reachable from GitHub-hosted runners). |
| Language | Speech is in **French**. |
| Microphone | None yet, to be bought (see "Microphone buying guide"). |
| Speech to text | **Free / open source**, run locally as a separate service. The owner suggested sherpa (sherpa-onnx). |
| Orders | Varied: local actions on the Pi (shell, GPIO, ...) and requests to an **LLM through an API**. Exact actions and LLM provider: decide later. |
| Voice replies | **Yes**, the assistant answers aloud (needs French TTS + a speaker). Implemented with Piper, opt-in (see Decisions). |
| Cost | **No paid services** (no paid VPN/CI/cloud STT). The LLM API is the only expected external cost. |
| Interface | A **screen/web UI showing what was detected** (wake word now, transcripts once STT exists). |
| Dev environment | macOS, native Python. |

## Architecture

### Implemented (phase 1: wake word)

```
mic ──sounddevice──> frame queue ──> openwakeword ──score>=threshold──> run_command()
    16 kHz mono int16, 1280-sample frames (80 ms)        + cooldown, model.reset()
```

| Piece | File | Notes |
|---|---|---|
| Config | `src/pi_con/config.py`, `config/settings.json` | wakeword, threshold, audio_device, command, cooldown_seconds |
| Model loading | `src/pi_con/models.py` | downloads model if missing; `tflite` on Linux, `onnx` elsewhere |
| Listener | `src/pi_con/listener.py` | mic capture + detection loop |
| Command | `src/pi_con/commands.py` | runs the configured command, no shell |
| CLI | `src/pi_con/main.py` | `--list-devices`, `--download-models`, `--verbose`, `--config`, `--wav` (replay a WAV instead of the mic) |
| Event bus | `src/pi_con/events.py` | thread-safe pub/sub + short history; the listener publishes `status`, `score` (transient), `wake`; STT will publish `transcript` |
| Web UI | `src/pi_con/ui.py`, `src/pi_con/static/index.html` | stdlib HTTP server + Server-Sent Events, no extra dependencies; port `ui_port` (8080); `/`, `/events`, `/healthz`. Shows mic level, wake score vs threshold, last heard, history |
| WAV replay | `src/pi_con/audio.py` | lets the full pipeline run without a mic with `samples/hey_jarvis.wav` from `scripts/make-sample.sh` |
| Deploy | `scripts/deploy.sh`, `.github/workflows/test.yml` | `deploy.sh`: tar code over SSH, venv + pip install on the Pi, systemd service; CI only runs tests |

| Home Assistant + cameras | `src/pi_con/ha.py`, `skills.py`, `router.py`, `scripts/install-ha.sh`, `scripts/ha_setup.py` | HA Core runs natively on the Pi (venv in `~/homeassistant`, systemd `homeassistant`, port 8123). pi-con asks HA for a camera's HLS stream, proxies it at `/ha/api/hls/...` and the UI plays it with a vendored hls.js. `Router` matches each transcript against `config/skills.json` (see Skills below) and runs the action; the camera one emits a `camera` event. `GET /devices` + header grid button list HA entities (debug view); camera tiles open the stream |

### Skills (2026-10-18)

`config/skills.json`: list of `{name, phrases[], action}`; actions `camera`, `camera_hide`, `command`, `ha_service`. `skills.py` normalises (lower-case, no accents/punctuation) and scores each phrase with a character-level `SequenceMatcher` over windows of the utterance (extra words ignored, a mistranscribed letter lowers the score); the best skill at or above `skill_threshold` (0.8) runs. The router reloads the file when its mtime changes and keeps the previous skills (with a UI notice) if an edit is broken. `pi-con --test-skill "text"` shows scores offline. This is the deterministic half of the Phase 4 router. The sentences no skill matched go to the **Needle fallback** (`fallback.py`, cactus-needle 3.x, local, ~100 ms): tools are generated from the cameras and from skills marked `"fallback": true`; its output is validated (camera name fuzzy-matched to a real camera, plus a related word must appear in the sentence). A cloud LLM stays possible for open questions later.

### AI mode and MCP (2026-10-18)

- `ai/` (`state.py`, `providers.py`, `conversation.py`, `stt_cloud.py`): optional **AI mode**, off until an API key exists. Toggle from the UI (`GET /ai`, `POST /ai/mode|provider`) or by voice (control skills `ai_mode`, `ai_provider` in `config/skills.json`, always matched locally even in AI mode). In AI mode every other sentence goes to the active provider (Anthropic Messages API or OpenAI Chat Completions, streaming, tool loop, short history), which gets the allowlisted tools from `tools.py` (camera show/hide, `list_devices`, skills with `"ai": true`). `CloudUtterance` (`stt.py`) swaps the local transcript for an OpenAI transcription of the recorded utterance while AI mode is on; local sherpa still ends the utterance and is the fallback.
- `mcp.py`: minimal MCP server (JSON-RPC over HTTP POST, stateless) on **127.0.0.1:`mcp_port`**, path `/mcp/<MCP_TOKEN>`, 120 req/min, 64 KB bodies, same allowlist with `"mcp": true`. Meant to be reached only through a tunnel so the Claude app (subscription) can drive the Pi.

### Planned (target)

```
                 ┌──────────── pi-con process (owns the mic) ────────────┐
mic ─> wake word ─> record utterance until silence (VAD) ─> HTTP/WebSocket ─┼─> stt service (sherpa-onnx, French)
                 └─────────────────────────────────────────────────────────┘            │ text
                                                                                        v
                                                  intent router ─┬─> local action registry (shell/GPIO/...)
                                                                 └─> LLM API (tool calling) ─> actions / answer
                                                                                        │
                                                            optional: TTS reply (e.g. Piper, French voice)
```

- **One process owns the mic** (the wake word listener). After a detection it records the utterance and sends the audio to the STT service. STT is then a pure network service: the same service can run on the Pi, or on the Mac for development.
- **Services:** `pi-con` + `stt` (+ later `tts`) as systemd units.
- **Intent routing:** deterministic French matching for frequent local commands (fast, offline, no cost); LLM fallback for everything else, using tool calling so the LLM can trigger the same local actions.

## Technical notes and constraints

- **Wake word is English-only.** OpenWakeWord's pretrained models (`hey_jarvis`, `alexa`, `hey_mycroft`, `hey_rhasspy`, `timer`, `weather`) are English. Start with `hey_jarvis` and test with a French accent. If unreliable, train a custom French wake word with OpenWakeWord's training pipeline (synthetic speech from TTS). Picovoice Porcupine supports French but is a proprietary SDK that needs an account key; check its current terms before relying on it.
- **STT candidates for French** (all free; *not benchmarked yet, measure on the real Pi*):

  | Engine | Strength | Caveat |
  |---|---|---|
  | sherpa-onnx | ONNX, ARM-friendly, streaming and offline, several models incl. Whisper-based; owner's preference | verify the exact French models available and their size/latency before committing |
  | faster-whisper / whisper.cpp | best accuracy for French at `small`/`base` | slower; Pi 4 likely too slow for `small` |
  | Vosk | small French model, light, ready-made server | lower accuracy |

  Decision approach: record ~20 real French orders from the chosen microphone, then compare word error rate and latency across 2–3 engines on the Pi.
- **Pi 4 is the target.** No NPU and a Cortex-A72 CPU: STT is the heavy part and this is the tightest constraint in the project. Favour small/streaming engines (sherpa-onnx small French model, Vosk small) over Whisper `small`; Whisper `tiny`/`base` may be usable but must be measured. Use a heatsink/fan (throttling hurts latency), a good SD card or USB SSD, and keep the wake word on 1 thread so STT has the other cores. Ask about RAM (2 GB is tight with STT; 4 GB+ preferred). A Pi 5 would help, but is not required.
- **Hardware use in practice:** 64-bit OS, TFLite/ONNX Runtime CPU (NEON), tune thread counts (wake word uses 1 thread on purpose so STT keeps the other cores), fast storage (good A2 SD card or NVMe on Pi 5), cooling to avoid throttling.
- **Audio format:** OpenWakeWord needs 16 kHz mono. The mic must support 16 kHz (or go through ALSA `plughw`); check with `arecord -l` and `pi-con --list-devices` on the Pi. Prefer selecting the device by name rather than index on the Pi, since indexes can change.

## Microphone buying guide

The Pi has no analog input, so use **USB**. Avoid bare I2S MEMS boards and HAT-type mic arrays for a first build: they need kernel drivers/overlays and are awkward to set up.

| Option | Why | Notes |
|---|---|---|
| **ReSpeaker XVF3800 USB 4-mic array** (Seeed) | Best pick for a far-field assistant: 4 mics, on-chip beamforming, echo cancellation, noise suppression. Plug-and-play USB, also works on the Mac so the same mic is used for dev and prod | Check current availability and price |
| **Jabra Speak 410/510 or Anker PowerConf S330** | USB speakerphone: mic **and** speaker in one, good echo cancellation, works out of the box. Good if the assistant will answer aloud | Larger, less far-field than an array |
| PlayStation Eye (second-hand) | Cheap 4-mic USB array popular in DIY assistants | Old, quality varies |
| Cheap USB conference/omni mic | Lowest cost, fine for near-field (1–2 m) | No echo cancellation |

Recommendation: **ReSpeaker XVF3800** for the assistant itself; if spoken replies are wanted without a separate speaker, a **Jabra/Anker speakerphone** is the simplest single purchase. Prices and availability were not verified.

## Decisions

- **Models are downloaded, not bundled.** The `openwakeword` 0.6 wheel ships no model files. `pi-con --download-models` fetches them; `deploy.sh` runs it on the Pi.
- **Load only the configured model** (`Model()` with no args loads all 6) to save CPU on the Pi.
- **Cooldown + reset after a detection**, otherwise one utterance fires the command many times.
- **No Docker (2026-10-04).** Dropped to keep things simple: `scripts/deploy.sh` ships the code over SSH, builds a venv on the Pi and runs a systemd service. Pi 4 and Pi 5 only (both arm64, so one code path). Future STT/TTS services will be plain systemd services too.
- **Secrets:** `.env` (git-ignored) locally; never committed.
- **STT as a separate service**, not in-process, so engines can be swapped and benchmarked.
- **Target 64-bit Pi OS (arm64) only**; Pi 4 and 5.
- **Deploy = plain SSH from the Mac (`scripts/deploy.sh`), free and works on the LAN.** GitHub-hosted CI runners are on the internet and can't reach a LAN-only Pi, so CI deploy would need a tunnel or a self-hosted runner. Not needed: CI only runs tests.
- **UI = web page over Server-Sent Events, served by the app itself.** Works from the Mac, a phone, or a browser in kiosk mode on a Pi screen, with zero extra dependencies. No authentication: LAN only, never port-forward it.
- **`--wav` replay mode** so the whole pipeline (model, events, UI) can be run without a mic; macOS `say` output triggers the model (peak score ~0.99).

- **Secrets are configured in the UI, `.env` is the default (2026-10-18).** `secrets.py` (`SecretStore`): a value saved from the settings panel (`.state/secrets.json`, mode 600, write-only: endpoints return only where each secret comes from) wins over the `.env` value; removing it falls back to `.env`. Same for the AI models / cloud-STT toggle (`.state/ai.json`, over `config/settings.json`) and the MCP token (changeable at runtime, endpoint idle when empty). POSTs from another origin get 403 so a website cannot change settings through the owner's browser; the UI is otherwise unauthenticated (LAN only), so anyone on the LAN can replace but not read keys.
- **Cost model for LLMs (2026-10-18).** A ChatGPT/Claude subscription is not API access and reusing its login in an app is not allowed, so there are two paths: MCP (the subscription apps call the Pi, no API bill) and optional API keys for AI mode (separate bill, owner sets spend limits). **The "STT stays local" decision is superseded only in AI mode** (opt-in, after the wake word, with the AI button showing it is on); with AI mode off nothing leaves the Pi. This answers the open question about off-device audio.
- **Spoken replies = Piper, opt-in (2026-11-01).** Local and free (fits the no-paid-services rule), French voice `fr_FR-siwis-medium` (~60 MB, loaded on first use so the option costs nothing while off). `Speaker` (`tts.py`) listens on the event bus for `ai_reply` and `say` (a skill's optional `"say"` field), plays on `tts.output_device` resampled to what the device supports. Off by default; on/off from the UI button, by voice (`tts_mode` control skills) or `settings.json`, saved in `.state/tts.json`. **Echo handling:** the listener drops mic frames while `Speaker.busy()` (speaking + 0.4 s tail) because the cheap USB mic has no echo cancellation; the cost is no barge-in. Cloud TTS was not added: it would break the offline default.
- **Home Assistant for cameras (2026-10-18).** HA Core native in a venv, no Docker. Camera = HA "generic" integration with the RTSP URL. HA's MJPEG/snapshot endpoints do not work for a stream-only camera (cached still), HLS does, so the browser plays HLS via hls.js (vendored in `static/`, v1.5.20, no CDN). The HA long-lived token and the RTSP credentials live only in `~/pi-con/.env` on the Pi (mode 600) and `.env` on the Mac, never in git or the browser.

## Roadmap / status

### Simplification closeout — 2026-12-27

The owner confirmed a successful production deployment of
`ba8064f6e6dc5af571befd5df4042bd24a758051` at 20:48, with `DEPLOY=PASS`.
The reference worktree is `/home/don_julius/Development/pi-con-main-review`.
The nine objectives are closed for this phase.

Codex Desktop retains its managed restrictions. Its runtime may still block
LAN or GCR-agent access, even when a launcher rule allows a command. The owner
used the ASUS terminal for deployment. No sandbox bypass or new approval
mechanism is part of the project. See [deployment operations](documentation/08-deployment-and-operations.md).

### Functional priority — local STT reliability

The targeted local correction retains buffered offline utterances until
finalization, bounds live worker waits, and avoids blocking the audio callback
on log writes. Microphone-test decoding pauses and resumes capture. Startup
and live RPC timing are available in the local STT snapshot. Targeted
audio-free tests cover these paths.

The owner supplied the pre-correction Raspberry baseline on 2026-12-27.
The five-second sample showed 47–53% service CPU, stable 632 MiB RSS and no
observed hardware saturation. The journal sample reported zero worker
timeouts and four audio drops. Zipformer and its parameters remain unchanged.
The targeted corrections passed 25 local tests. The owner confirmed
`DEPLOY=PASS` for `43c50c0cf43dd181c3b547ec0bea7c6b2fced69c` on
2026-12-27 at 21:21. A read-only comparison command is documented for
optional post-deployment measurement. Its results are pending. The existing
experimental alternative-engine selector remains separate. See
[local speech handling](documentation/02-audio-and-speech-to-text.md) and
[previous measurements](documentation/10-transcription-options.md).

Phase 1: wake word
- [x] Fix crash `Could not open .../alexa_v0.1.tflite` (missing model files)
- [x] Load only the configured model, explicit backend selection, detection cooldown
- [x] Unit tests for config and listener
- [x] SSH deploy script (native + systemd) and a test-only GitHub Actions workflow
- [x] Web UI (events, SSE, page) verified natively with `--wav` replay and in a browser; 12 unit tests
- [ ] Verify wake word on the Mac with a real microphone
- [x] Deploy to the Pi (latest owner-confirmed deployment on 2026-12-27)
- [ ] Buy microphone, verify capture and detection on the Pi
- [ ] Tune threshold; decide if `hey_jarvis` is acceptable or a French wake word is needed

Phase 2: capture the order — record until silence (VAD), keep audio format 16 kHz mono
Phase 3 (first version done, in-process): French STT service — benchmark candidates on the Pi, add `stt` as a service
Phase 4: intent router — local action registry + LLM fallback with tool calling
Phase 5 (first version done, 2026-11-01): spoken replies. Piper `fr_FR-siwis-medium`, `tts.py`, UI "Voix" toggle, mic muted while speaking. Still to do: verify on the Pi (speaker choice, latency on Pi 4), stream sentence by sentence for long AI answers, barge-in (needs echo cancellation)
Phase 6: hardening — healthchecks, structured logs, restart policy, update flow

## Open questions

- How much RAM does the Pi 4 have (2/4/8 GB)? Cooling in place?
- LLM provider and first local actions: deferred by the owner, to be decided later.
- Speaker choice for the spoken replies (see mic guide: a USB speakerphone covers mic + speaker).
- Will the UI run on a screen attached to the Pi (kiosk browser) or only be opened from other devices?
- Wake word: keep `hey_jarvis` or a custom French one (e.g. "Dis Jarvis", "OK maison")?
- Should audio or transcripts ever be stored or sent off-device? (STT stays local; the LLM API would receive the transcribed text.)

## Log

- **2026-12-13** — The web UI now always uses its dark palette, regardless of the browser or operating system theme.
- **2026-09-20** — Container crashed at startup with `ValueError: Could not open .../alexa_v0.1.tflite`. Root cause: the `openwakeword` wheel contains no model files and `Model()` tried to load all pretrained models. Fixed with `models.py` (download-if-missing, single model, explicit tflite/onnx backend) and a build-time download in the Dockerfile. Added detection cooldown, `--verbose` score logging, deploy script and CI workflow.
- **2026-09-20** — Owner confirmed: Pi 4 or 5 (64-bit), home LAN, French, no mic yet, free local STT (sherpa suggested), orders both local and via an LLM API. Recorded requirements, target architecture, STT options and mic guide above.
- **2026-09-20** — Owner answers: CI should not need paid services, plain SSH preferred; hardware is a **Pi 4**; spoken replies wanted; actions/LLM later. Asked for Docker run steps and a screen showing detected words. Added event bus, web UI (SSE), `--wav` replay, compose override for Mac, port mapping in Docker/deploy. Found and fixed a real bug during the end-to-end run: numpy `float32` scores were not JSON-serialisable and broke the UI stream (regression test added). Deploy job in CI made manual-only.
- **2026-10-04** — Removed Docker entirely (Dockerfile, compose files, build script). Supported targets are Pi 4 and Pi 5 only. `./scripts/deploy.sh` now installs natively on the Pi (venv + systemd). CI deploy job removed; workflow renamed `test.yml`. Untested on a real Pi yet.
- **2026-10-04** — First deploy failed: the Pi runs Python 3.13 (Trixie) and `openwakeword` requires `tflite-runtime` on Linux, which has no wheel for it. `deploy.sh` now installs `requirements-pi.txt` plus `openwakeword --no-deps` and runs the ONNX backend (`models.py` already falls back to it). Also silenced tar xattr and debconf noise.
- **2026-10-04** — Mic (SunFounder/C-Media USB, 44.1/48 kHz only) crash-looped the service: now falls back to the native rate and resamples in the processing loop. Added French speech-to-text **in-process** with sherpa-onnx (streaming zipformer fr, int8, ~123 MB, downloaded by `--download-models`): after the wake word, or the UI **Speak** button (`POST /listen`), the utterance is transcribed live until ~1 s of silence (max `max_listen_seconds`). Events `capture`, `partial` (transient), `transcript`. UI shows words with a typewriter animation. Verified on the Pi: model loads, button triggers a capture. Not yet verified with real speech; the Pi logs ~30 `input overflow` warnings/min (cause unknown). This supersedes the "STT as a separate service" decision for now: in-process is simpler; split it out later only if needed.
- **2026-10-04** — Service froze with "no audio": the process was alive but the USB mic stream had stopped delivering blocks (kernel logged `retire_capture_urb` errors). Added a watchdog in `listener.py` (no block for 3 s → close and reopen the stream; after 4 failed reopens, or if closing hangs, `os._exit(3)` so systemd restarts the process), a `debug.py` state/log ring, `GET /debug`, `POST /restart-audio` and `POST /restart-app`, and a "Debug & controls" panel in the UI (stream state, last block age, overflows, stalls, temperature, recent logs, restart buttons). Verified on the Pi: both restart actions work. The stall itself has not been reproduced since, so the watchdog is untested against a real freeze. Underlying cause (USB capture glitches, ~1 overflow/s) still open: try another USB port/powered hub, or a different mic.
- **2026-10-04** — UI redesigned (chat-style, dark glass/aurora look): orb = Speak button reacting to mic level, conversation with fading older messages that expands when scrolling up and collapses 2.5 s after returning to the bottom, typewriter bubbles, meters/controls/debug moved into a dialog (gear icon). Checked in Chrome against a fake event feed; not yet on a real phone or the Pi's own screen.
- **2026-10-04** — UI v2: black/red palette, chat centred with centred bubbles, orb moved to a bottom dock (shrinks when the chat expands). The wake phrase shown in the UI comes from `wake_phrase` in `config/settings.json` (default: prettified `wakeword`) and is injected into the page as the JS global `WAKE_PHRASE`; note this is display text only, the detected model is still `wakeword` (hey_jarvis, English pre-trained).
- **2026-10-18** — Removed the unrelated `workout-vizualizer` Docker project and Docker itself from the Pi at the owner's request (it held 15 GB of 29 GB; the Postgres volume was deleted with it). Installed Home Assistant Core natively (`./scripts/install-ha.sh`, ~730 MB), created the admin and a long-lived token (`scripts/ha_setup.py`), added the Tapo camera as `camera.rabbit` (H.264 640x360 `stream2`). Voice order "Montre la caméra rabbit", UI camera card (close button / "ferme la caméra") and a Devices dialog verified in Chrome against the Pi. The spoken order itself was simulated with a transcript: not yet tried with the real mic and French STT (the STT may spell "rabbit" differently: add spellings to `aliases` in `config/settings.json`). Gotcha: HA gzips HLS playlists, the proxy must forward `Content-Encoding`. Open: Chrome on the Mac could not open `raspberrypi.local` (use the IP).
- **2026-10-18** — Owner reports the speech-to-text is poor (suspected cheap mic). Replaced the hard-coded camera matcher with configurable **skills** (`config/skills.json`, fuzzy phrase matching tolerant of mis-transcriptions, hot-reload, `--test-skill`). "vidéo rabbit" / "vidéo rabbite" open the camera. This makes poor STT workable (list the spellings you see) but does not fix it: next step is to measure the mic (levels in the details dialog, closer placement, a better USB mic from the buying guide) and compare STT models.
- **2026-10-18** — Added the **Needle fallback** (owner asked for it as a fallback only). Measured on the Mac with the real model: French paraphrases work ("peux-tu me montrer rabbit s'il te plaît"), but Needle says yes to zero-argument tools for chit-chat ("bonjour comment ça va" -> hide camera, "il fait beau" looped hide 8 times) and its confidence does not separate right from wrong (0.01-0.8), so every result is checked: the camera name must resolve to a configured camera and the sentence must contain a related word (exact match for words under 4 letters, since "ça" is 0.8 similar to "cam"). Also tightened the fuzzy skill matcher: a mismatched verb no longer gets outvoted by shared words ("mets la vidéo" no longer triggers "ferme la vidéo"). Known remaining miss: "mets la vidéo du bébé" is read by Needle as hide (harmless, wrong).
- **2026-10-18** — Owner has ChatGPT Plus + Claude subscriptions and wants no extra bill: researched that subscriptions do not include API access and that Anthropic reserves subscription logins for its own apps, so built (1) an **MCP server** (loopback, token path, narrow tools) for the Claude/ChatGPT apps, and (2) at the owner's request the **API-key AI mode** as a quick-test fallback for ChatGPT Plus (MCP support on Plus is unclear). Verified with fake SDK clients (tool loop, streaming, error mapping), routing, UI in Chrome; **not yet run against the real APIs** (no keys in the session): the OpenAI model names (`gpt-6-luna`, `gpt-4o-transcribe`) come from OpenAI's docs page and may need adjusting, and `claude-sonnet-5-5` is configurable. Not done: streaming transcription over the OpenAI Realtime API (buffered after end-of-speech instead), spoken replies (TTS), and exposing MCP over a tunnel (needs the owner's Cloudflare account). Note: the full `pytest` run prints a native `recursive_mutex lock failed` message at interpreter exit (also on the earlier baseline; all tests pass), not investigated.
- **2026-10-18** — Moved the API keys, models, cloud-STT toggle and MCP token from `.env`/`settings.json`-only to a **settings panel in the UI** (gear -> AI & integrations), keeping `.env`/`settings.json` as defaults. Checked in Chrome: saving a key flips the provider to configured and AI mode becomes usable with no restart, the key is not in any response, the file is mode 600, a cross-origin POST is refused (403), a generated MCP token is shown once and works immediately. 103 tests.
- **2026-11-01** — Added **spoken replies**: `tts.py` (Piper 1.8 `PiperVoice`, lazy load, playback thread, `Speaker` on the event bus), `Listener(muted=speaker.busy)`, UI "Voix" button + `GET /tts`, `POST /tts/mode|test|stop` (same-origin protected), skills `say` field and `tts_mode` control skills ("active la voix" / "coupe la voix"), `pi-con --say`, voice download in `--download-models`, `piper-tts` in `pyproject.toml` and `requirements-pi.txt`, `tts` block in `settings.json`. 115 tests (fake synthesizer/player, no audio hardware). Verified on the Mac: voice downloaded and `pi-con --say` synthesized and played without errors (not listened to by me, and the Mac download needed `SSL_CERT_FILE` because python.org Python has no CA bundle). **Not verified on the Pi:** that `piper-tts` installs on Python 3.13 arm64 (wheel availability), real latency on a Pi 4, the speaker device name. Open: speaker choice.
- **2026-11-01** — AI mode run against the real OpenAI API for the first time (key from `.env`): `gpt-6-luna` exists but rejects function tools on chat completions unless `reasoning_effort` is `none`, so `OpenAIProvider` now sends `reasoning_effort="none"` (also faster for spoken answers). Verified with `pi-con --ask`: streamed plain answer and a `show_camera` tool call (dry run). Default provider switched to `openai` (only key present). **Not yet verified:** `gpt-4o-transcribe` cloud STT with real speech; the answer is streamed to the UI but the question is transcribed after end-of-speech (not streamed).
- **2026-11-01** — AI mode can now be turned on with no API key (UI button, voice, endpoint): the chat says "no API key" when something is asked, instead of the toggle being disabled. Keys still default to `.env` when none is saved in the UI.
- **2026-11-01** — Deployed to the Pi (`raspberrypi`, 192.168.1.162; **it is a Pi 5 with 16 GB**, not the Pi 4 assumed above). Findings: `pip` hung once on a stalled IPv6 download from PyPI (now `--timeout 30 --retries 5` in `deploy.sh`); the Hugging Face voice download ran at ~80 KB/s from the Pi, so the voice was copied from the Mac; `raspberrypi.local` stopped resolving mid-session, use `PI_HOST=<ip> ./scripts/deploy.sh` (an environment value now wins over `.env`). Spoken replies stayed silent because (1) the option is off by default and (2) the Pi has **no analog or USB speaker, only HDMI**: the ALSA `default` device failed with `Device unavailable`, `"output_device": "pulse"` (PipeWire -> HDMI) opens without error. Not yet heard.
- **2026-11-01** — **Follow-up window and token counts.** After an AI answer is read (`Speaker.after_reply`), `Listener.request_followup(followup_seconds=10)` listens for a first word without the wake word, ignoring the recogniser's own 4 s "nothing said" end; silence ends it and the wake word takes over again; each answer opens a new window. The mic is muted from the moment a sentence is *queued* (`Speaker._pending`) to close a gap where the start of the answer could be heard. `CloudUtterance` no longer sends silence to the cloud transcriber. Providers record `last_usage` (Anthropic `usage`, OpenAI `stream_options.include_usage`, summed over tool round trips); the answer bubble shows `N in / M out` and a price only if `price_per_mtok` is set in `settings.json` (no prices are hard-coded: they change). 129 tests. Someone else changed `ai/state.py` and `ai/conversation.py` at the same time (AI mode can be switched on without a key; `reasoning_effort="none"` for OpenAI); built on top of that.
- **2026-11-01** — Deployed to the Pi (`raspberrypi`, 192.168.1.162; **it is a Pi 5 with 16 GB**, not the Pi 4 assumed above). Findings: `pip` hung once on a stalled IPv6 download from PyPI (now `--timeout 30 --retries 5`); the Hugging Face voice download ran at ~80 KB/s from the Pi, so the voice was copied from the Mac; `raspberrypi.local` stopped resolving mid-session, so an environment `PI_HOST=<ip> ./scripts/deploy.sh` now wins over `.env`. **Why the AI answers were silent on the Pi:** the Pi has only HDMI outputs (the USB device is a mic), the ALSA `default` device failed with `Device unavailable`, and the `pulse` device that works from an SSH login **does not exist inside the systemd service** (`No output device matching 'pulse'`) because the service had no `XDG_RUNTIME_DIR`. Fix: the unit now sets `Environment=XDG_RUNTIME_DIR=/run/user/%U` (+ `Wants/After=user@%U.service`) and `output_device` is `pulse`; verified from a shell with that variable only (device appears, playback returns OK); not verified inside the redeployed service, and nobody has heard it yet (needs a TV/speaker on HDMI).
- **2026-11-01** — **Voice on by default, follow-up window, tokens and euro cost.** `tts.enabled` is now true in `settings.json`. After an AI answer is read (`Speaker.after_reply`), `Listener.request_followup(followup_seconds=10)` listens for a first word without the wake word, ignoring the recogniser's own 4 s "nothing said" end; silence ends it and the wake word takes over again; each answer opens a new window. The mic is muted from the moment a sentence is queued (`Speaker._pending`), closing a gap where the start of the answer could be heard. `CloudUtterance` no longer sends silence to the cloud transcriber. Providers record `last_usage` (Anthropic `usage`, OpenAI `stream_options.include_usage`, summed over tool round trips); the answer bubble shows `N in / M out · ≈ x €`. Prices in `settings.json` (`price_per_mtok` USD/Mtok, `usd_to_eur` 0.87) are estimates: Sonnet 5.5 $2/$10 from the Claude API reference, gpt-6-luna $0.10/$0.50 from third-party aggregators only. 129 tests. Someone else edited `ai/state.py`, `ai/conversation.py`, `ai/providers.py` at the same time (AI mode can be switched on without a key; `reasoning_effort="none"` for OpenAI); built on top of that.
- **2026-11-01** — **Hear yourself back** (owner suspects the speech-to-text, not the microphone, is the weak part). `recordings.py` keeps the last 10 utterances as 16 kHz WAV (exactly what the recogniser got, silent ones too) with understood text, local-model text and levels (peak / voice p90 / background p10 in dBFS, plus a clipping / very quiet / noisy warning); UI details dialog "Microphone test" (players, "Record 6 s" test that also transcribes locally), `GET /recordings`, `/recordings/<id>.wav` (id pattern-checked), `POST /recordings/test`; `pi-con --transcribe file.wav`; `recordings_keep` setting. Bug caught: the recording id would have overwritten the event bus `id`, so it is `audio`. **First data point (Mac, no microphone):** Piper's clean synthetic "Peux-tu me parler de Dragon Ball Z, s'il te plaît ?" was understood as "peux tu me parler de dragons bolzide s'il te plaît": even with perfect audio the local model garbles names and loanwords, which supports the owner's guess; real microphone recordings from the Pi are still needed to separate the two causes. Privacy: audio stays on the Pi, the UI is unauthenticated (LAN).
- **2026-11-01** — **Goodbye, 5 recordings, pictures.** (1) `reply` skills accept `"end": true`: the "Au revoir" skill (phrases incl. "au revoir jarvis", "c'est tout") is read aloud but opens **no follow-up window**; in AI mode the `end_conversation` tool does the same (event `conversation_end`, consumed by the next `ai_reply`). Interpreted "stop listening" as ending the conversation (back to wake word), not stopping the wake word listener. (2) Recordings are capped at 5 (`MAX_KEEP`, enforced whatever `recordings_keep` says). (3) `images.py` + AI tool `show_image`: Wikipedia fr -> en -> Wikimedia Commons, fixed API hosts, result accepted only if `https` on `*.wikimedia.org`; UI `#picture` panel (event `image`), closes with X or the camera-hide skill (phrases "ferme l'image", ...). Verified live: Pikachu, tour Eiffel, "un chat" resolve; gibberish returns nothing; panel checked in Chrome (renders, replaces, closes, refuses foreign / `javascript:` URLs). Limitation: the lead image of the fr article for Pikachu is a costume photo. Needs the Pi to reach wikipedia.org. 143 tests.
- **2026-11-01** — **Thinking animation, hero picture, transcript debug line, stale-page fix.** Owner: images did not render although the AI understood. Pi log showed `show_image {'query': 'Pikachu'}` called 3 times with no search error and the search works from the Pi, so the event was sent; the page ignored it. Most likely cause (not provable after the fact): the browser tab was opened before the deploy, so it still ran JavaScript without the `image` handler. Fix: the page embeds a boot id and, on each SSE (re)connect, compares it with `GET /boot` and reloads if the app restarted (verified: an open page reloaded itself after a restart). New UI: `thinking` event (`AiAssistant.ask` start / every exit) -> bouncing dots + pulsing orb; hero overlay for pictures (preloads, blurred colour backdrop, scale-in + drift, Escape/click/X, hidden by camera show/hide, reduced-motion respected) replacing the inline panel. **Owner's question: why the text on screen changes** -> answered in the README: live partials (on-device model revising) then, in AI mode, OpenAI's transcription of the same audio replaces the final text; the LLM never edits the bubble. `transcript` events now carry `local` (on-device text) and `engine` (who wrote `text`); the UI shows an italic "on-device model heard: ..." line when they differ. 147 tests (a new test caught that `thinking` markers shifted an exact event-list assertion).
- **2026-11-01** — **Documentation folder** (`documentation/`, 11 files: overview, audio and speech to text, privacy and data flows, AI mode, skills, voice, UI and events, deployment, decision log D-01..D-22, transcription options). Answer to the owner's question: with AI mode on, the voice is **uploaded as one uncompressed WAV after the sentence ends, not streamed**. While writing it, real measurements on the Pi (5 recordings) showed why the OpenAI transcription rarely helps: a 13 s clip needs 5 to 12 s end to end (the Pi uploads at about 80 to 130 KB/s) and the app waits 6 s, so the late cloud text is discarded; and audio is only uploaded if the on-device model heard something, so a loud sentence it misses completely is never sent. Offline re-transcription of the same recordings reproduced the live text exactly (no live-path bug). Also fixed the recording-level metric (voice = loudest 5 % of frames; it called a mostly-silent clip noisy) with a regression test. No transcription change has been made yet: options and a suggested order are in `documentation/10-transcription-options.md` (decision D-22, open). README and PROJECT.md still mention a CI workflow that is not in the repository.
- **2026-11-01** — **AI icon, AI text / AI vocal, picture that stays.** (1) Each AI answer has a round AI icon at its left. (2) The header AI button is now a selector **Off / Text / Vocal** (`AiState.input`, `POST /ai/mode?on=1&input=text|vocal`, voice "mode IA texte" / "mode IA vocal"): **text** sends the model the on-device transcription and uploads no audio, **vocal** keeps the OpenAI upload. Saved in `.state/ai.json`; the old `cloud_stt` option and its checkbox are gone (`settings.json` `cloud_stt` is only the first-start default; an old saved `cloud_stt: false` migrates to text). Skill matching now prefers the longer phrase on equal scores. (3) **Why pictures vanished:** the page closed the picture on any `camera` hide event, and the model (or Needle) sometimes calls hide-camera on a stray word in the follow-up window (the Pi log shows `hide_camera` right after a one-word "cependant"). The picture is now independent: camera-hide never touches it; it is a full-screen overlay (z-index 1000, solid base) removed only by the X, a tap, Escape, the hard-wired `hide_picture` control skill ("enlève l'image", works in AI mode, Needle can trigger it), the model's `hide_image` tool, or another picture / a camera. While it is up the overlay shows the latest answer, a Listening / Thinking pill and a hint. Checked in Chrome: icon, selector, overlay, no dismissal by two camera-hide events, all four close paths, no overlap on a 690 px-high window (a first layout overlapped and was fixed). Observed: `find_image("pikachu")` returned the costume photo (fr) once and the real artwork (en) another time. 154 tests. Documentation updated (D-23, D-24).
- **2026-12-13** — UI: click to stop listening (`POST /listen/stop`). Bluetooth speaker indicator and voice commands (D-25). Deployed the same day. `Salon` (Google speaker) gave no output: it offered the Pi only audio-source endpoints (likely paired the wrong way round in Google Home), and rejected aptX HD. Old pairing removed; the Pi's `~/.config/wireplumber/wireplumber.conf.d/51-pi-con-speaker.conf` now limits it to `a2dp_source` + SBC. **To verify: pair again with the speaker in pairing mode.**
- **2026-12-13** — **Long-term memory** (`memory.py`, D-26, `documentation/11-memory.md`): Obsidian vault in `memory/` (French folders), conversations logged in every mode, skill catalogue generated, and in AI mode automatic recall plus `memory_*` tools. Verified on the Mac: generated French audio through the real pipeline wrote the vault; with the real OpenAI API a preference and a task were saved and recalled by a fresh assistant. Not deployed to the Pi; not yet opened in the Obsidian app. Still to do: view it on the Pi and connect to it (owner: later), backup, semantic search.
- **2026-12-13** — Memory browser in the web UI (book button, "montre la mémoire"/"mes tâches"/"mes projets"/"mes souvenirs", `show_memory` tool), read only, `GET /memory` and `/memory/note`. No login: anyone on the LAN can read it.
- **2026-12-13** — AI mode: web search (OpenAI Responses API), screen cards with map/weather embeds and source links, pictures only on request (D-27). Note: since 2026-09-29 OpenAI offers "Sign in with ChatGPT" plan usage for open-source / locally hosted apps (preview, Responses API only, no transcription): possible future way to use the Plus subscription instead of an API key, not built.
- **2026-12-13** — Sign in with ChatGPT (D-28, `ai/chatgpt.py`, `scripts/chatgpt-login.sh`): AI mode can use the Plus plan instead of the API key. Unit-tested with a fake OpenAI; **not yet run against the real sign-in**.
- **2026-12-13** — Fixes after real use: plan-usage tool calls were lost (empty `response.output`), answers are never silent, a card never replaces the spoken answer and no longer hides the listening button, "l'heure" removed (it matched garbled speech). Open: local STT worker times out now and then on the Pi.
