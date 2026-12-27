from __future__ import annotations

import contextlib
import logging
import math
import os
import queue
import threading
import time
from collections.abc import Callable, Iterator

import numpy as np
import sounddevice as sd
from scipy.signal import resample_poly

from .config import Settings
from .debug import DebugState
from .events import EventBus
from .models import load_model
from .stt import Transcriber, Utterance

logger = logging.getLogger(__name__)

SCORE_PUBLISH_INTERVAL = 0.25  # seconds between live meter updates sent to the UI
STALL_SECONDS = 3.0  # no audio block for this long means the mic stream is stuck
MAX_STALL_STREAK = 4  # reopen attempts without any audio coming back before the process restarts itself
CLOSE_TIMEOUT = 5.0  # closing a wedged USB stream can hang; give up and restart the process
WAV_LOOP_PAUSE = 3.0  # seconds of silence between replays of the --wav file


def to_model_rate(block: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    """Resample one int16 mono block (e.g. 48 kHz from a USB mic) to the rate the wake word model needs."""
    divisor = math.gcd(source_rate, target_rate)
    resampled = resample_poly(block.astype(np.float32), target_rate // divisor, source_rate // divisor)
    return np.clip(resampled, -32768, 32767).astype(np.int16)


class WakeWordListener:
    def __init__(
        self,
        settings: Settings,
        on_wake: Callable[[], None],
        bus: EventBus | None = None,
        wav_frames: list[np.ndarray] | None = None,
        transcriber: Transcriber | None = None,
        debug: DebugState | None = None,
        muted: Callable[[], bool] | None = None,
        recordings=None,
    ) -> None:
        self.settings = settings
        self.on_wake = on_wake
        self.bus = bus or EventBus()
        self.wav_frames = wav_frames
        self.model = load_model(settings.wakeword)
        self.frames: queue.Queue[np.ndarray] = queue.Queue(maxsize=8)
        self.capture_rate = settings.sample_rate
        self.debug = debug or DebugState()
        self._stream: sd.InputStream | None = None
        self._stall_streak = 0
        self._restart_audio = threading.Event()
        self.transcriber = transcriber
        self.muted = muted or (lambda: False)  # true while the assistant speaks: it must not hear itself
        self._listen_requested = threading.Event()
        self._stop_requested = threading.Event()
        self._followup_wait = 0.0
        self.recordings = recordings  # recordings.RecordingStore or None
        self._record_seconds = 0.0

    def request_audio_restart(self) -> bool:
        """Ask the loop to close and reopen the microphone (used by the UI)."""
        self._restart_audio.set()
        return True

    def request_listen(self) -> bool:
        """Start transcribing now, as if the wake word had just been heard (used by the UI button)."""
        if self.transcriber is None:
            return False
        if getattr(self.transcriber, "diagnostic_busy", False):
            return False
        self._listen_requested.set()
        return True

    def request_stop(self) -> bool:
        """Stop listening and throw away what was being said (used by the UI)."""
        self._stop_requested.set()
        return True

    def request_followup(self, seconds: float) -> bool:
        """Listen for `seconds` for a follow-up sentence without the wake word (after an answer, for a real conversation)."""
        if self.transcriber is None or seconds <= 0:
            return False
        self._followup_wait = seconds
        self._listen_requested.set()
        return True

    def request_recording(self, seconds: float) -> bool:
        """Record `seconds` of raw microphone audio (no wake word), keep it and transcribe it, to check the microphone (UI button)."""
        if self.recordings is None or seconds <= 0:
            return False
        self._record_seconds = min(float(seconds), 30.0)
        return True

    def _capture(self, indata: np.ndarray, _frames: int, _time: object, status: sd.CallbackFlags) -> None:
        self.debug.frames += 1
        self.debug.last_frame = time.monotonic()
        if status:
            if status.input_overflow:
                self.debug.overflows += 1
            logger.debug("Audio status: %s", status)
        try:
            self.frames.put_nowait(indata[:, 0].copy())
        except queue.Full:
            # Avoid logging from the real-time audio callback.
            self.debug.dropped_frames += 1

    def _replay_wav(self) -> None:
        """Feed the file in real time, forever, so it can be tested without a microphone."""
        frame_seconds = self.settings.frame_samples / self.settings.sample_rate
        silence = np.zeros(self.settings.frame_samples, dtype=np.int16)
        while True:
            for frame in [*self.wav_frames, *[silence] * int(WAV_LOOP_PAUSE / frame_seconds)]:
                self.frames.put(frame)
                time.sleep(frame_seconds)

    @contextlib.contextmanager
    def _audio_source(self) -> Iterator[None]:
        if self.wav_frames is not None:
            threading.Thread(target=self._replay_wav, name="wav-replay", daemon=True).start()
            yield
            return
        self._start_stream()
        try:
            yield
        finally:
            self._close_stream()

    def _start_stream(self) -> None:
        stream = self._open_stream()
        stream.start()
        self._stream = stream
        self.debug.last_frame = time.monotonic()
        self.debug.stream = "running"
        try:
            self.debug.device = str(sd.query_devices(self.settings.audio_device, "input")["name"])
        except Exception:  # informational only
            self.debug.device = str(self.settings.audio_device)
        self.debug.capture_rate = self.capture_rate
        logger.info("Audio input open: %s at %d Hz", self.debug.device, self.capture_rate)

    def _close_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is None:
            return
        try:
            stream.abort()
            stream.close()
        except Exception:  # a dead device can raise anything; we only want it gone
            logger.exception("Error while closing the audio input")

    def _reopen_stream(self, reason: str) -> None:
        """Close and reopen the mic. If that hangs or keeps failing, restart the whole process (systemd revives it)."""
        self.debug.stream_restarts += 1
        self.debug.stream = "restarting"
        logger.warning("Restarting the audio input: %s", reason)
        self.bus.publish("status", state="info", message=f"Restarting the audio input ({reason})")
        closer = threading.Thread(target=self._close_stream, name="close-audio", daemon=True)
        closer.start()
        closer.join(CLOSE_TIMEOUT)
        if closer.is_alive():
            logger.critical("Closing the audio input hung; restarting the process")
            os._exit(3)
        while not self.frames.empty():
            self.frames.get_nowait()
        try:
            self._start_stream()
        except Exception as error:
            self.debug.stream = "failed"
            self.debug.last_error = str(error)
            logger.error("Cannot reopen the audio input: %s", error)

    def _check_audio(self, now: float) -> None:
        """Called when no block arrived for a second: restart the mic if it has been silent too long."""
        if self.wav_frames is not None:
            return
        if self._restart_audio.is_set() or self._stream is None:
            self._restart_audio.clear()
            self._reopen_stream("requested")
        elif time.monotonic() - self.debug.last_frame >= STALL_SECONDS:
            self.debug.stalls += 1
            self._stall_streak += 1
            if self._stall_streak > MAX_STALL_STREAK:
                logger.critical("Audio still stuck after %d restarts; restarting the process", MAX_STALL_STREAK)
                os._exit(3)
            self.debug.last_error = f"no audio for {STALL_SECONDS:.0f}s"
            self._reopen_stream(self.debug.last_error)

    def _open_stream(self) -> sd.InputStream:
        """Open the mic at 16 kHz if it supports it, else at its native rate (USB mics are often 44.1/48 kHz only)."""
        wanted = self.settings.sample_rate
        try:
            return self._input_stream(wanted)
        except sd.PortAudioError as error:
            native = int(sd.query_devices(self.settings.audio_device, "input")["default_samplerate"])
            if native == wanted:
                raise
            logger.info("Microphone cannot record at %d Hz (%s); recording at %d Hz and resampling", wanted, error, native)
            return self._input_stream(native)

    def _input_stream(self, rate: int) -> sd.InputStream:
        self.capture_rate = rate
        return sd.InputStream(
            samplerate=rate,
            blocksize=self.settings.frame_samples * rate // self.settings.sample_rate,
            device=self.settings.audio_device,
            channels=1,
            dtype="int16",
            callback=self._capture,
        )

    def _announce_capture(self, active: bool) -> None:
        self.bus.publish("capture", persist=False, active=active)

    def _resume_capture(self) -> None:
        if self.wav_frames is None and self._stream is None:
            try:
                self._start_stream()
            except Exception:
                logger.exception("Could not resume audio input; requesting a reopen")
                self._restart_audio.set()

    def _finish_utterance_with_capture_paused(self, utterance, current_text: str) -> tuple[str, bool]:
        """Finish buffered/offline recognition without filling the bounded mic queue."""
        self.bus.publish("status", state="info", message="Finalizing local speech recognition")
        if self.wav_frames is None:
            self._close_stream()
        while True:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                break
        try:
            finalize = getattr(utterance, "finish", None)
            return finalize() if finalize is not None else (current_text, True)
        except Exception:
            logger.exception("Could not finalize local speech recognition")
            return current_text, True
        finally:
            self._resume_capture()

    def _transcribe_recording_with_capture_paused(self, samples: np.ndarray) -> str:
        """Decode a microphone test without filling the live capture queue."""
        if self.wav_frames is None:
            self._close_stream()
        while True:
            try:
                self.frames.get_nowait()
            except queue.Empty:
                break
        try:
            return self.transcriber.transcribe(samples) if self.transcriber is not None else ""
        except Exception:
            logger.exception("Could not transcribe microphone test; keeping the recording")
            return ""
        finally:
            self._resume_capture()

    def run_forever(self) -> None:
        source = "wav file replay" if self.wav_frames is not None else "microphone"
        message = f"Listening for '{self.settings.wakeword}' (threshold {self.settings.threshold:.2f}, {source})"
        logger.info(message)
        with self._audio_source():
            self.bus.publish("status", state="listening", message=message)
            last_wake = float("-inf")
            last_publish = 0.0
            last_drop_report = 0.0
            reported_drops = self.debug.dropped_frames
            peak_score = peak_level = 0.0
            utterance: Utterance | None = None
            utterance_started = 0.0
            last_text = ""
            wait = 0.0  # > 0 while waiting for a follow-up: how long to wait for the first word
            heard: list[np.ndarray] = []  # the audio of the utterance in progress, as the recogniser gets it
            test_frames: list[np.ndarray] = []
            test_until = 0.0
            while True:
                now = time.monotonic()
                if self.debug.dropped_frames != reported_drops and now - last_drop_report >= 5:
                    logger.warning("Audio queue full; %d frames dropped", self.debug.dropped_frames - reported_drops)
                    reported_drops = self.debug.dropped_frames
                    last_drop_report = now
                # Apply UI-requested engine changes only between utterances. Stop
                # capture while replacing native model memory so the bounded mic
                # queue cannot overflow during a slow load.
                pending_switch = getattr(self.transcriber, "has_pending_switch", None)
                if utterance is None and not test_until and pending_switch is not None and pending_switch():
                    self.bus.publish("status", state="info", message="Changing local speech recognition model")
                    if self.wav_frames is None:
                        self._close_stream()
                    while True:
                        try:
                            self.frames.get_nowait()
                        except queue.Empty:
                            break
                    try:
                        succeeded = bool(self.transcriber.apply_pending())
                    except Exception:
                        logger.exception("Local STT model switch failed")
                        succeeded = False
                    self.model.reset()
                    if self.wav_frames is None and self._stream is None:
                        self._start_stream()
                    message = "Local speech recognition model changed" if succeeded else "Model change failed; using the safe fallback if available"
                    self.bus.publish("status", state="listening", message=message)
                    continue
                try:
                    frame = self.frames.get(timeout=1.0)
                except queue.Empty:
                    self._check_audio(time.monotonic())
                    continue
                self._stall_streak = 0
                if self._restart_audio.is_set():
                    self._check_audio(time.monotonic())
                    continue
                if self.capture_rate != self.settings.sample_rate:  # resample here, not in the audio callback
                    frame = to_model_rate(frame, self.capture_rate, self.settings.sample_rate)
                if self._stop_requested.is_set():
                    self._stop_requested.clear()
                    self._listen_requested.clear()
                    test_until = test_until and time.monotonic()  # a microphone test ends early and is kept
                    if utterance is not None:
                        cancel = getattr(utterance, "cancel", None)
                        if cancel is not None:
                            cancel()
                        utterance, wait, self._followup_wait, heard = None, 0.0, 0.0, []
                        self.bus.publish("capture", persist=False, active=False, cancelled=True)
                        self.model.reset()
                        continue
                if utterance is None and self.muted():
                    self.model.reset()
                    continue
                if utterance is None and getattr(self.transcriber, "diagnostic_busy", False):
                    self._listen_requested.clear()
                    self.model.reset()
                    continue
                now = time.monotonic()
                if self._record_seconds and utterance is None and not test_until:
                    test_until, test_frames, self._record_seconds = now + self._record_seconds, [], 0.0
                    self.bus.publish("status", state="info", message="Recording: speak now")
                    self._announce_capture(True)
                if test_until and utterance is None:  # a microphone test: keep everything, no wake word, no live transcript
                    test_frames.append(frame)
                    if now >= test_until:
                        test_until = 0.0
                        self._announce_capture(False)
                        samples = np.concatenate(test_frames)
                        text = self._transcribe_recording_with_capture_paused(samples)
                        self.bus.publish("recording", persist=False, **self.recordings.add(samples, text=text, local=text, kind="test"))
                        self.model.reset()
                    continue
                if self.transcriber is not None and utterance is None and self._listen_requested.is_set():
                    utterance, utterance_started, last_text, heard = self.transcriber.start(), now, "", []
                    wait, self._followup_wait = self._followup_wait, 0.0
                    self._announce_capture(True)
                self._listen_requested.clear()
                if utterance is not None:
                    heard.append(frame)
                    text, finished = utterance.accept(frame)
                    if getattr(utterance, "needs_finalization", False):
                        text, finished = self._finish_utterance_with_capture_paused(utterance, last_text)
                        now = time.monotonic()
                    if text != last_text:
                        last_text = text
                        self.bus.publish("partial", persist=False, text=text)
                    waiting = bool(wait) and not last_text  # a follow-up nobody has started yet: silence is not the end
                    duration_limit = now - utterance_started >= self.settings.max_listen_seconds + wait
                    followup_limit = waiting and now - utterance_started >= wait
                    if (finished and not waiting) or duration_limit or followup_limit:
                        if not finished and duration_limit:
                            last_text, _ = self._finish_utterance_with_capture_paused(utterance, last_text)
                            now = time.monotonic()
                        if self.recordings is not None and heard:  # keep what the recogniser got, also when it understood nothing
                            self.bus.publish("recording", persist=False, **self.recordings.add(
                                np.concatenate(heard), text=last_text, local=getattr(utterance, "local_text", last_text),
                            ))
                        if last_text:
                            note_final = getattr(self.transcriber, "note_final", None)
                            if note_final is not None:
                                note_final(last_text, getattr(utterance, "source", "local"), now - utterance_started)
                            logger.info("Heard: %s", last_text)
                            self.bus.publish(
                                "transcript", text=last_text, local=getattr(utterance, "local_text", last_text),
                                engine=getattr(utterance, "source", "local"),  # who wrote `text`; `local` is what the on-device model alone heard
                            )
                        else:
                            logger.info("Nothing heard")
                        utterance, wait, heard = None, 0.0, []
                        self._announce_capture(False)
                        self.model.reset()
                    continue
                scores = self.model.predict(frame)
                score = float(scores.get(self.settings.wakeword, 0.0))  # the model returns numpy floats
                if score >= 0.1:
                    logger.debug("score %.3f", score)
                now = time.monotonic()

                peak_score = max(peak_score, score)
                peak_level = max(peak_level, float(np.sqrt(np.mean(np.square(frame, dtype=np.float32)))) / 32768)
                if now - last_publish >= SCORE_PUBLISH_INTERVAL:
                    self.bus.publish(
                        "score", persist=False, score=round(peak_score, 3), level=round(peak_level, 4),
                        threshold=self.settings.threshold,
                    )
                    last_publish, peak_score, peak_level = now, 0.0, 0.0

                if score >= self.settings.threshold and now - last_wake >= self.settings.cooldown_seconds:
                    logger.info("Wake word detected (score %.3f)", score)
                    last_wake = now
                    self.bus.publish("wake", word=self.settings.wakeword, score=round(score, 3))
                    self.on_wake()
                    if self.transcriber is not None:
                        self._listen_requested.set()
                    # Drop the audio that already triggered so it can't re-trigger.
                    self.model.reset()
