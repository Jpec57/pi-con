# 02 Audio and speech to text

How the microphone becomes text. This is the weakest part of the system today (see [10](10-transcription-options.md)).

## The path of one spoken sentence

```
USB mic (44.1 or 48 kHz) ──resample──> 16 kHz mono int16, 80 ms frames (1280 samples)
        │
        ├─ always: wake word model (openWakeWord "hey_jarvis", English) ── score >= 0.5 ──> wake
        │
        └─ after a wake (or the UI orb, or a follow-up window): an *utterance*
              each frame ──> on-device recogniser (sherpa-onnx, French) ──> live words ("partial" events)
              the same frames are also kept in memory
              the recogniser decides when you stopped (about 1 s of silence) ──> end of speech
                    │
                    ├─ AI off, or AI text, or no OpenAI key:
                    │       final text = the on-device text (no audio leaves the Pi)
                    └─ AI vocal + OpenAI key:
                            the kept audio is UPLOADED as one WAV file to OpenAI;
                            final text = OpenAI's text if it arrives within 6 s, else the on-device text
```

## Is the voice streamed to OpenAI, or uploaded?

**Uploaded as one file, after you finish speaking. Nothing is streamed.**

- **Only in AI vocal.** In **AI text** the audio never leaves the Pi: the text the on-device model wrote is what the language model receives. The choice is the selector in the header, by voice "mode IA texte" / "mode IA vocal", or `"cloud_stt": false` in `settings.json` for the first-start default (D-23).
- When the on-device recogniser decides the sentence is over, the app packs *all* the frames of that utterance into a WAV file (16 kHz, mono, 16-bit, uncompressed, about 32 KB per second of audio) and sends it in a single HTTP request to OpenAI's transcription endpoint (`POST /v1/audio/transcriptions`, model `gpt-4o-transcribe` by default, `language=fr`, plus a short vocabulary hint, see below). The code is `ai/stt_cloud.py` (the request) and `CloudUtterance` in `stt.py` (the wait).
- The on-device recogniser keeps running during the upload and keeps showing its own words. The final text swaps in when OpenAI answers.
- **The wait is capped at 6 seconds** (`CloudUtterance`, and the HTTP client itself times out at 8 s with no retry). If OpenAI has not answered by then, the on-device text is used and the late answer is thrown away. Measured from the Pi, a 13 s clip took 5 to 12 s, so this timeout is often hit. This is the single most important fact about the current accuracy; see [10](10-transcription-options.md).
- What is in the file: from the first frame of the utterance (after the wake word, which itself is not included) to the end of speech. In a **follow-up window** that includes up to 10 s of leading silence, because the recording starts when the window opens.
- Silence is not uploaded, but the test used is *the on-device model heard something*, not *there was speech*: if the on-device text is empty the utterance ends without a cloud call, even when you did speak. The better engine therefore cannot rescue a sentence the on-device model misses completely (finding F3 in [10](10-transcription-options.md)).
- OpenAI's streaming "Realtime" transcription was considered and **not built** (decision D-14). It would remove the upload wait, at the cost of a WebSocket client and different billing.

What is sent to the *language model* (as opposed to the transcription) is text only; see [03](03-privacy-and-data-flows.md).

## The two engines

| | On-device | OpenAI |
|---|---|---|
| Engine | sherpa-onnx, streaming zipformer, French (Common Voice, 2023-04-14), int8, about 123 MB | `gpt-4o-transcribe` (configurable in the settings panel) |
| When used | Always, for the live words and to detect the end of speech; final text when the cloud one is not used | **AI vocal** selected (header: AI Off / Text / Vocal) and an OpenAI key present |
| Latency | Streaming: words appear as you talk | One round trip after you stop; measured 5 to 12 s for a 13 s clip from the Pi |
| Cost | None | Billed by audio length on the OpenAI account (not counted in the euro figure shown in the chat) |
| Strength / weakness | Fast and private, but a small model: garbles names and loanwords even on clean audio | Much better French when it answers in time |

Why the text on the screen can change: the live words are the on-device model revising itself; at the end, OpenAI's text can replace them. The language model never edits the bubble. A small italic line under the bubble shows what the on-device model alone heard when it differs.

## Wake word

- openWakeWord, ONNX backend, only the configured model loaded (`hey_jarvis`, threshold 0.5, 2 s cooldown). The pretrained models are English only; a French wake word would need a custom trained model (open question).
- The model is reset after each detection, otherwise one utterance fires the command repeatedly.

## Microphone handling

- The USB mic (C-Media) only records at 44.1 or 48 kHz. `listener.py` falls back to that rate and resamples each block to 16 kHz in the processing loop, not in the audio callback.
- **Watchdog:** if no audio block arrives for 3 s the stream is closed and reopened; after 4 failed reopens, or if closing hangs, the process exits and systemd restarts it. This was added after the service froze with a dead USB stream. The underlying cause (about one input overflow per second on the Pi) is not found.
- The listener ignores the microphone while the assistant is speaking (doc 06).

## Utterance rules

| Rule | Value | Where |
|---|---|---|
| Silence at the start before giving up | 4 s (on-device endpointer) | `stt.py` `NO_SPEECH_TIMEOUT` |
| Silence that ends a sentence | 1 s | `stt.py` `END_SILENCE` |
| Longest utterance | 12 s | `max_listen_seconds` |
| Wait for a follow-up sentence | 10 s, ignoring the 4 s rule | `followup_seconds` |
| Wait for OpenAI's text | 6 s | `CloudUtterance` |

A pause of more than a second in the middle of a sentence cuts the sentence in two. The on-device endpointer is simple and has not been tuned.

## Hearing yourself back

`recordings.py` keeps the last **5** utterances (never more, whatever the setting) as 16 kHz WAV with the text, the on-device text and levels, shown in the settings dialog. This is the tool to tell a microphone problem from a transcription problem. Levels are peak, voice (the loudest 5 % of 80 ms frames) and background (the quietest 10 %), in dBFS. Healthy: voice between -30 and -10 dB and 20 dB or more above the background. `pi-con --transcribe file.wav` runs the on-device model on any recording.

## Vocabulary hint

The OpenAI request carries a short prompt ("Commandes vocales pour la maison : Jarvis, caméra, vidéo, Rabbit, allume, éteins, ferme, montre."). It helps the model spell "Rabbit" and "Jarvis", but a prompt made of commands can also be echoed back when the audio is mostly silence: one test returned "Jarvis, allume." for a clip in which the speaker said something else. See [10](10-transcription-options.md).

## Local worker reliability — 2026-12-27

The previous measurements in [10](10-transcription-options.md) found identical
live and offline Zipformer text on five recordings. They measured cloud
latency, not local worker CPU or RAM. The experimental engine guide records
no comparable per-engine Pi measurements. Do not infer a local CPU bottleneck
from the cloud timings.

An offline worker previously discarded its buffered utterance at the endpoint
before the parent sent `finish`. That request could wait for the full RPC
timeout. The worker now retains the buffer until finalization. This defect
applies to buffered offline engines; the cause of the reported intermittent
timeouts with the default streaming Zipformer remains unconfirmed.

### Raspberry baseline before correction

The owner supplied the following pre-correction diagnostic on 2026-12-27.
During the five-second sample, service CPU was 52, 47, 48, 53 and 51 percent,
with RSS stable at 632 MiB. MemAvailable was 931712 kB. SwapTotal was
1888252 kB and SwapFree 1678544 kB. The sample showed no hardware saturation.
Existing swap usage alone does not establish current memory pressure.

The bounded journal sample reported zero worker timeouts, worker failures,
load failures or audio overflows, and four audio drops. These event counts
cover the sampled journal, not necessarily the five-second CPU interval.
The baseline does not establish the cause of earlier intermittent timeouts.
Zipformer and its recognition parameters remain unchanged.

Live frame and new-utterance RPCs now use a maximum of 3 seconds, while
offline finalization retains the existing 30-second RPC budget and model
startup the existing 120-second budget. A timed-out process is terminated
without waiting for a graceful close. Model changes and diagnostic requests
remain serialized with live speech. Microphone tests pause capture during
decoding and resume it even on a decode error. Audio queue drops are counted
in the audio debug snapshot and logged in batches outside the callback.

The existing local STT settings snapshot exposes `startup_metrics` for model
load, warm-up, peak RSS and process CPU time, and `last_worker_timing` for
frame and finalization round trips. These include IPC and scheduling time.
The values are available in the deployed correction. Existing saved-recording
diagnostics still provide per-decode CPU, elapsed time, memory and text scores.
Use the same recording for quality comparisons and keep audio local. A brief
service CPU/RSS sample and counts of relevant journal events on the Pi help
distinguish CPU contention, memory pressure and worker stalls. The baseline
above has been collected; the command below samples the deployed version.

### Owner-confirmed deployment and comparison

Commit `43c50c0cf43dd181c3b547ec0bea7c6b2fced69c` was deployed successfully
on 2026-12-27 at 21:21 (`DEPLOY=PASS`), as reported by the owner. The baseline
above remains the pre-correction reference. No post-correction measurements
have been collected yet.

The read-only ASUS command below samples the running service for 30 seconds.
Speak two or three short, harmless phrases during the sample. It uses the
existing UI on port 8080 and does not change settings, record audio, start a
second model, or display transcripts. A different UI port makes the STT and
audio API fields unavailable. It reports the first five CPU/RSS samples for
comparison with the baseline and a separate 30-second summary. RSS sums can
double-count shared pages. CPU is expressed in percent of one core.

The old audio-drop count is a count of journal entries. The new
`dropped_frames` delta counts frames during the sample. Journal windows also
differ, so event counts are not directly comparable. The new timing fields
have no pre-correction baseline. End-to-end time includes the spoken phrase
and any cloud wait. Worker RPC times include IPC and scheduling. A zero
finalization time on streaming Zipformer can mean no explicit finish RPC.
Polling may miss intervening utterances. Missing values mean unavailable data.
Existing saved-recording diagnostics, if present, are reported separately.
Their execution timestamps are unavailable, so they cannot be attributed
reliably to either side of the deployment. No new offline decode is started.

```bash
ssh -T -o BatchMode=yes pi-con 'python3 -' <<'PY'
import http.client, json, os, statistics, subprocess, time
from pathlib import Path

def api(path):
    try:
        conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=2)
        conn.request("GET", path)
        response = conn.getresponse()
        data = json.loads(response.read(2_000_000)) if response.status == 200 else {}
        conn.close()
        return data
    except (OSError, ValueError, http.client.HTTPException):
        return {}

def run(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=20)

group = run(["systemctl", "show", "--no-pager", "pi-con.service",
             "-p", "ControlGroup", "--value"]).stdout.strip()
if not group.startswith("/"):
    raise SystemExit("Service cgroup unavailable")
procs = Path("/sys/fs/cgroup") / group.lstrip("/") / "cgroup.procs"
ticks, page = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE")

def sample():
    values = {}
    for pid in procs.read_text().split():
        try:
            f = Path("/proc", pid, "stat").read_text().rsplit(") ", 1)[1].split()
            values[pid] = (int(f[11]) + int(f[12]), int(f[21]) * page)
        except (OSError, IndexError, ValueError):
            pass
    return values

def memory():
    return {line.split(":")[0]: int(line.split()[1])
            for line in Path("/proc/meminfo").read_text().splitlines()
            if line.startswith(("MemAvailable:", "SwapTotal:", "SwapFree:"))}

def audio():
    return api("/debug").get("audio") or {}

def stt():
    return api("/settings").get("local_stt") or {}

def counter_delta(a, b, key):
    x, y = a.get(key), b.get(key)
    return y - x if isinstance(x, int) and isinstance(y, int) and y >= x else None

print("Reference before correction: CPU 52/47/48/53/51%; RSS 632 MiB;",
      "MemAvailable 931712 kB; SwapTotal 1888252 kB; SwapFree 1678544 kB")
print("Reference journal: timeouts 0, worker failures 0, load failures 0,",
      "audio-drop log entries 4, audio overflows 0 (bounded 24h/2000 lines)")
print("After correction: speak 2-3 short harmless phrases during the next 30s.", flush=True)
started = int(time.time())
mem_before, audio_before, initial = memory(), audio(), stt()
last_timing = initial.get("last_worker_timing")
last_transcript = initial.get("last_transcription")
timings, transcripts, cpus, rss = [], [], [], []
previous, last = sample(), time.monotonic()
for _ in range(30):
    time.sleep(1)
    current, now = sample(), time.monotonic()
    cpu = sum(max(0, v[0] - previous[p][0])
              for p, v in current.items() if p in previous)
    cpus.append(100 * cpu / ticks / (now - last))
    rss.append(sum(v[1] for v in current.values()) / 1048576)
    previous, last = current, now
    state = stt()
    timing, transcript = state.get("last_worker_timing"), state.get("last_transcription")
    if timing and timing != last_timing:
        timings.append(timing)
        last_timing = timing
    if transcript and transcript != last_transcript:
        transcripts.append(transcript)
        last_transcript = transcript

def summary(values):
    return {"min": round(min(values), 3), "median": round(statistics.median(values), 3),
            "max": round(max(values), 3)} if values else None

def metric(rows, key):
    return summary([r[key] for r in rows if isinstance(r.get(key), (int, float))])

after_audio, after_stt = audio(), stt()
print("After first 5s CPU %", [round(x) for x in cpus[:5]], "RSS MiB", [round(x) for x in rss[:5]])
print("After 30s CPU %", summary(cpus), "RSS MiB", summary(rss))
print("Memory kB before/after sample", mem_before, memory())
print("Audio delta", {k: counter_delta(audio_before, after_audio, k)
                      for k in ("blocks", "dropped_frames", "overflows", "stalls", "stream_restarts")})
print("Active model", after_stt.get("active_model"))
print("Startup metrics", after_stt.get("startup_metrics"))
print("Observed last transcription elapsed seconds (may include speech/cloud)", metric(transcripts, "elapsed_s"))
print("Observed local frame RPC total seconds", metric(timings, "frame_rpc_seconds"))
print("Observed maximum frame RPC seconds", metric(timings, "max_frame_rpc_seconds"))
print("Observed finalization RPC seconds", metric(timings, "finish_rpc_seconds"))
print("Observed timing/transcription updates", len(timings), len(transcripts))
# Existing offline diagnostic records have no reliable execution timestamp.
history = []
try:
    path = Path("/home/pi-con/pi-con/.state/stt-diagnostics/results.jsonl")
    with path.open("rb") as f:
        f.seek(0, 2)
        offset = max(0, f.tell() - 262144)
        f.seek(offset)
        if offset:
            f.readline()
        for line in f:
            try:
                row = json.loads(line)
                if row.get("model") == "zipformer-fr" and row.get("source") == "local":
                    history.append(row)
            except (ValueError, AttributeError):
                pass
except OSError:
    pass
history = history[-10:]
print("Existing offline Zipformer diagnostics, undated and not assigned to before/after",
      {"count": len(history), "elapsed_s": metric(history, "elapsed_s"),
       "cpu_seconds": metric(history, "cpu_seconds"), "rss_peak_bytes": metric(history, "rss_peak_bytes")})
args = ["journalctl", "-u", "pi-con.service", "--since", "@" + str(started),
        "-n", "2000", "--no-pager", "-o", "cat"]
logs = run(["sudo", "-n", *args])
if logs.returncode:
    logs = run(args)
if logs.returncode:
    print("Journal unavailable")
else:
    lines = logs.stdout.lower().splitlines()
    for label, term in [("worker timeouts", "response timed out"),
                        ("worker failures", "local stt worker failed"),
                        ("load failures", "could not start"),
                        ("audio drop log entries", "audio queue full"),
                        ("audio overflows", "input overflow")]:
        print("Sample journal", label, sum(term in line for line in lines))
PY
```
