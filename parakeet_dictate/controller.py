"""Platform-independent dictation state machine.

A frontend (mac_app / qt_app) owns the UI, the hotkey and text insertion, and feeds key
events in here. press() / release() / other_key() / modifier_down() / modifier_up() must be
called on the UI thread.

Hotkey + modifier (Ctrl, or Shift if the hotkey is itself a Ctrl key) pastes the last
transcript again. It happens once both keys are up, so the held keys can't mix with the
simulated paste shortcut, and hotkey+modifier+another key stays a normal shortcut.

Another program can hold its own key instead (api.py): remote_start() / remote_stop() /
remote_cancel(), also on the UI thread. Its words go back to it: they are not pasted and are
not the "last dictation". One microphone, one recording: whoever starts second is refused.

The frontend provides:
  ui.set_status(state, text=None)   state: "loading" | "idle" | "rec" | "busy" | "warn"
                                    (frontends also use "capture" while rebinding)
  ui.set_last(text)                 last transcript, for the "copy last" menu item
  overlay                           show_recording / show_transcribing / hide(success) /
                                    show_error / set_level(rms)  (see overlay_model.py)
  paste(text)                       insert text into the focused app; called on a worker
                                    thread, may block
  call_main(fn, *args)              run fn on the UI thread soon; callable from any thread
"""

import logging
import threading
import time
import wave

import numpy as np

from . import config
from .api import Api
from .asr import Transcriber
from .live import LiveTranscription
from .recorder import Recorder, RecorderStuck

log = logging.getLogger("dictate")

REPASTE_WINDOW_SEC = 1.0  # a modifier pressed later than this is ignored, not a lost dictation
LOAD_RETRY_SEC = 60.0  # e.g. no network yet when the model has to be downloaded


class _Remote:
    """A recording made for another program."""

    def __init__(self, client, tag, overlay: bool, started: float):
        self.client, self.tag, self.overlay, self.started = client, tag, overlay, started
        self.rec = None
        self.live: LiveTranscription | None = None

    def send(self, event: str, **more):
        self.client.send(event, id=self.tag, **more)


class Controller:
    def __init__(self, ui, overlay, paste, call_main, hotkey_label: str):
        self.ui = ui
        self.overlay = overlay
        self.paste = paste
        self.call_main = call_main
        self.hotkey_label = hotkey_label
        self.recorder = Recorder(on_level=self._on_level)
        self.asr = Transcriber()
        self.live: LiveTranscription | None = None
        self.ready = False
        self.load_failed = False
        self.holding = False
        self.cancelled = False
        self.press_time = 0.0
        self.rec = None
        self.last_text = ""
        self.modifier_held = False
        self.repaste_armed = False  # hotkey + modifier pressed: paste again when both are up
        self.remote: _Remote | None = None  # recording for another program now
        self.api = Api(self)
        self.transcribing = set()   # release times of dictations not transcribed yet

    def start(self):
        self.ui.set_status("loading", "Loading model…")
        if config.load_settings().get("api", True):
            try:
                self.api.start()
            except OSError:
                log.exception("The API could not start; dictation works without it")
        self.asr.load().add_done_callback(self._on_model_loaded)

    def _on_model_loaded(self, fut):
        if fut.exception():
            log.error("Model load failed: %r", fut.exception())
            self.load_failed = True
            self.call_main(self.ui.set_status, "warn", "Model failed to load, retrying (see log)")
            retry = threading.Timer(LOAD_RETRY_SEC, self._retry_load)
            retry.daemon = True
            retry.start()
            return
        self.load_failed = False
        self.ready = True
        self.api.ready()
        self.call_main(self.ui.set_status, "idle", f"Ready: hold {self.hotkey_label} to dictate")
        threading.Thread(target=self._recover, name="recover", daemon=True).start()

    def _retry_load(self):
        log.info("Retrying the model load")
        self.asr.load().add_done_callback(self._on_model_loaded)

    def set_hotkey_label(self, label: str):
        """Hotkey was rebound (or a rebind was cancelled): refresh the status line."""
        self.hotkey_label = label
        if self.ready:
            self.ui.set_status("idle", f"Ready: hold {label} to dictate")
        elif self.load_failed:
            self.ui.set_status("warn", "Model failed to load, retrying (see log)")
        else:
            self.ui.set_status("loading", "Loading model…")

    # -- key events (UI thread; keep fast: nothing here may wait for the model or the audio device)
    def press(self, modifier=False):
        """Hotkey down. modifier: the repaste modifier was already held."""
        self.holding = True
        self.modifier_held = self.repaste_armed = self.cancelled = modifier
        self.press_time = time.perf_counter()
        if modifier or not self.ready:
            return
        try:
            self.rec = self.recorder.start(
                on_error=lambda rec, e: self.call_main(self._mic_failed, rec, e)
            )
        except RecorderStuck as e:
            log.error("Mic unavailable: %s", e)
            self.cancelled = True
            self.ui.set_status("warn", "Microphone stuck: restart Parakeet Dictate")
            self.overlay.show_error()
            return
        if self.rec is None:  # already recording
            self.cancelled = True
            return
        self.asr.warm(idle_sec=20)  # reload anything paged out while the user is still talking
        self.live = LiveTranscription(self.asr, self.rec.blocks) if self.asr.can_cancel else None
        self.overlay.show_recording()
        self.ui.set_status("rec")

    def _mic_failed(self, rec, e):
        log.error("Mic start failed: %s", e)
        rec.discard()
        if rec is self.rec and not self.cancelled:
            self.cancelled = True
            if self.live:
                self.live.cancel()
            self.recorder.stop()
            self.overlay.hide(success=False)
        self.ui.set_status("warn", "Microphone unavailable (check permission)")

    # -- another program's key (UI thread)
    def remote_start(self, client, tag, overlay: bool):
        remote = _Remote(client, tag, overlay, time.perf_counter())
        if not self.ready:
            return remote.send("error", message="loading")
        try:
            remote.rec = self.recorder.start(
                on_error=lambda rec, e: self.call_main(self._remote_mic_failed, remote, e)
            )
        except RecorderStuck as e:
            log.error("Mic unavailable: %s", e)
            return remote.send("error", message="microphone stuck")
        if remote.rec is None:
            return remote.send("error", message="busy")
        self.remote = remote
        self.asr.warm(idle_sec=20)
        remote.live = LiveTranscription(self.asr, remote.rec.blocks) if self.asr.can_cancel else None
        if overlay:
            self.overlay.show_recording()
        self.ui.set_status("rec")
        remote.send("recording")

    def _remote_mic_failed(self, remote, e):
        log.error("Mic start failed: %s", e)
        remote.rec.discard()
        if remote is self.remote:
            self._remote_drop()
            remote.send("error", message="microphone unavailable")
        self.ui.set_status("warn", "Microphone unavailable (check permission)")

    def _remote_drop(self):
        remote, self.remote = self.remote, None
        if remote.live:
            remote.live.cancel()
        rec = self.recorder.stop()
        if rec:
            rec.discard()
        if remote.overlay:
            self.overlay.hide(success=False)
        self.ui.set_status("idle")

    def remote_cancel(self, client):
        remote = self.remote
        if remote and remote.client is client:
            self._remote_drop()
            remote.send("cancelled")

    def remote_stop(self, client):
        remote = self.remote
        if not remote or remote.client is not client:
            return
        released = time.perf_counter()
        audio, rec = self._end_recording(remote.rec, remote.live)
        if self._too_short(released - remote.started, audio):
            self._remote_drop()
            rec.discard()
            return remote.send("cancelled")
        self.remote = None
        if remote.overlay:
            self.overlay.show_transcribing()
        self.ui.set_status("busy")
        remote.send("transcribing")
        threading.Thread(target=self._process, args=(audio, rec, remote.live, released, remote), daemon=True).start()

    def _on_level(self, rms: float):  # audio thread
        remote = self.remote
        if remote is None or remote.overlay:
            self.overlay.set_level(rms)
        if remote:
            remote.send("level", rms=round(rms, 5))

    def other_key(self):
        """Another key went down while the hotkey is held: it's a shortcut, not dictation."""
        self.repaste_armed = False
        self._cancel_recording()

    def modifier_down(self):
        self.modifier_held = True
        if (self.holding and not self.cancelled
                and time.perf_counter() - self.press_time < REPASTE_WINDOW_SEC):
            self._cancel_recording()
            self.repaste_armed = True

    def modifier_up(self):
        self.modifier_held = False
        if self.repaste_armed and not self.holding:
            self._repaste()

    def _repaste(self):
        self.repaste_armed = False
        if self.transcribing:
            log.info("Repaste ignored: a dictation is about to be pasted")
        elif not self.last_text:
            log.info("Repaste: nothing dictated yet")
            if self.ready:
                self.ui.set_status("idle", "Nothing to paste again yet")
        else:
            log.info("Pasting the last dictation again")
            threading.Thread(target=self._paste_text, args=(self.last_text,), daemon=True).start()

    def _paste_text(self, text: str):  # worker thread
        try:
            self.paste(text + (" " if config.TRAILING_SPACE else ""))
        except Exception:
            log.exception("Paste failed")

    def _cancel_recording(self):
        if self.holding and self.ready and not self.cancelled:
            self.cancelled = True
            if self.live:
                self.live.cancel()
            rec = self.recorder.stop()
            if rec:
                rec.discard()
            self.overlay.hide(success=False)
            self.ui.set_status("idle")

    def release(self):
        self.holding = False
        if self.repaste_armed:
            if not self.modifier_held:
                self._repaste()
            return
        if not self.ready or self.cancelled:
            return
        released = time.perf_counter()
        held = released - self.press_time
        live = self.live
        audio, rec = self._end_recording(self.rec, live)
        if self._too_short(held, audio):
            if live:
                live.cancel()
            if rec:
                rec.discard()
            self.overlay.hide(success=False)
            self.ui.set_status("idle")
            return
        self.overlay.show_transcribing()
        self.ui.set_status("busy")
        self.transcribing.add(released)
        threading.Thread(target=self._process, args=(audio, rec, live, released), daemon=True).start()

    def _end_recording(self, rec, live: LiveTranscription | None):
        if live:
            if live.speaking():  # released on the last word: don't clip its end
                rec.wait_for_block()
            live.key_released()
        rec = self.recorder.stop()
        return (rec.audio() if rec else np.zeros(0, dtype=np.float32)), rec

    @staticmethod
    def _too_short(held: float, audio: np.ndarray) -> bool:
        return held < config.MIN_HOLD_SEC or len(audio) < config.SAMPLE_RATE * config.MIN_AUDIO_SEC

    # -- worker thread
    def _process(self, audio: np.ndarray, rec, live: LiveTranscription | None, released: float,
                 remote: _Remote | None = None):
        shown = remote is None or remote.overlay
        try:
            text = live.finish(audio) if live else self.asr.transcribe(audio)
        except Exception as e:
            log.exception("Transcription failed (audio kept in %s)", rec.path)
            if shown:
                self.call_main(self.overlay.show_error)
            self.call_main(self.ui.set_status, "warn", f"Error: {e}")
            if remote:
                remote.send("error", message="transcription failed")
            self.transcribing.discard(released)
            return
        if remote:
            remote.send("text", text=text)
        elif text:
            self.last_text = text
        self.transcribing.discard(released)
        elapsed = time.perf_counter() - released
        rec.discard()  # transcribed: the autosave copy is no longer needed
        secs = len(audio) / config.SAMPLE_RATE
        rms = float(np.sqrt(np.mean(audio * audio)))
        peak = float(np.max(np.abs(audio)))
        log.info("%.1fs audio (rms %.4f, peak %.3f, mic %s) -> %.2fs%s: %r", secs, rms, peak,
                 self.recorder.device or "default", elapsed, " (live)" if live and live.reused else "", text)
        if not text:
            _save_empty_clip(audio)
        if shown:
            self.call_main(self.overlay.hide, bool(text))
        if text and not remote:
            self._paste_text(text)
            short = text if len(text) <= 50 else text[:47] + "…"
            self.call_main(self.ui.set_last, short)
        if text:
            self.call_main(self.ui.set_status, "idle", f"Ready · last: {secs:.1f}s in {elapsed:.2f}s")
        else:
            self.call_main(self.ui.set_status, "idle", f"Ready · last {secs:.1f}s: no speech recognised")

    def _recover(self):
        """Transcribe recordings left behind by a crash, hang or failed transcription.

        Each one is renamed recovered-*.wav with its transcript in a matching .txt, logged,
        and offered via "Last:" (not pasted: we don't know where the cursor is now).
        """
        files = sorted(config.RECOVERY_DIR.glob("recording-*.wav"))
        recovered = []
        for path in files:
            try:
                with wave.open(str(path), "rb") as w:
                    pcm = w.readframes(w.getnframes())
                audio = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32767
                text = self.asr.transcribe(audio) if len(audio) else ""
            except Exception:
                log.exception("Could not recover %s", path)
                continue
            done = path.with_name(path.name.replace("recording-", "recovered-", 1))
            path.rename(done)
            if text:
                done.with_suffix(".txt").write_text(text, encoding="utf-8")
                recovered.append(text)
            log.info("Recovered %.1fs from %s: %r", len(audio) / config.SAMPLE_RATE, done, text)
        if recovered:
            text = "\n\n".join(recovered)
            self.last_text = text
            short = text if len(text) <= 50 else text[:47] + "…"
            self.call_main(self.ui.set_last, short)
            self.call_main(
                self.ui.set_status, "warn",
                f"Recovered {len(recovered)} unsaved dictation(s): click Last to copy",
            )


EMPTY_CLIPS_KEEP = 5


def _save_empty_clip(audio: np.ndarray):
    """Keep the last few recordings that produced no text, so they can be listened to.
    Stored next to the log; nothing leaves the machine."""
    try:
        folder = config.LOG_PATH.parent / "empty_clips"
        folder.mkdir(exist_ok=True)
        path = folder / time.strftime("%Y%m%d-%H%M%S.wav")
        pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(config.SAMPLE_RATE)
            w.writeframes(pcm.tobytes())
        for old in sorted(folder.glob("*.wav"))[:-EMPTY_CLIPS_KEEP]:
            old.unlink()
        log.info("No text; saved the audio to %s", path)
    except Exception:
        log.exception("Could not save the empty clip")
