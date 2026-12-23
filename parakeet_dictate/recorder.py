"""Microphone capture while the hotkey is held.

The UI thread never calls into PortAudio/CoreAudio: opening and closing the stream happens
on a dedicated audio thread. CoreAudio can deadlock when a stream is stopped at the same
moment its IO thread is handling a start/stop notification; if that happens, only the
audio thread hangs, and the samples captured so far are still returned from memory.

Each recording is also autosaved to a WAV file in config.RECOVERY_DIR every few seconds, so
a crash or hang can't lose a long dictation. The caller deletes it with discard() once the
recording has been transcribed (or is being thrown away).
"""

import logging
import os
import queue
import struct
import sys
import threading
import time
from datetime import datetime

import numpy as np
import sounddevice as sd

from . import config
from .config import SAMPLE_RATE

log = logging.getLogger("dictate")

STUCK_SEC = 3.0  # an audio op running longer than this means CoreAudio is wedged


# Held while a stream is opened or closed and while PortAudio restarts. Reentrant, because
# opening a stream may have to refresh the device list.
_portaudio = threading.RLock()
_open_streams: set = set()

# Windows lists every mic once per host API (MME names are cut at 31 chars). WASAPI has the
# same full names as Windows Settings and resamples to 16 kHz for us with auto_convert.
_PREFERRED_API = "Windows WASAPI" if sys.platform == "win32" else None


def _host_api_index():
    if _PREFERRED_API is None:
        return None
    for i, a in enumerate(sd.query_hostapis()):
        if a["name"] == _PREFERRED_API:
            return i
    return None


def list_input_devices() -> list[str]:
    """Names of the available microphones, in the system's order."""
    api = _host_api_index()
    names = []
    for d in sd.query_devices():
        if d["max_input_channels"] > 0 and (api is None or d["hostapi"] == api) and d["name"] not in names:
            names.append(d["name"])
    return names


def _resolve(name: str | None):
    """Device name -> (index, extra_settings). Indices change when devices are plugged in or
    out, so we store the name and look it up on every recording. None = system default.
    Only call from the audio thread."""
    if name is None:
        return None, None
    for attempt in range(2):
        api = _host_api_index()
        for i, d in enumerate(sd.query_devices()):
            if d["max_input_channels"] > 0 and d["name"] == name and (api is None or d["hostapi"] == api):
                extra = sd.WasapiSettings(auto_convert=True) if api is not None else None
                return i, extra
        if attempt == 0:
            refresh_devices()  # maybe it was plugged in after launch
    log.warning("Microphone %r not found; using the system default", name)
    return None, None


def refresh_devices():
    """PortAudio only enumerates devices when it starts; restart it to see hot-plugged mics.
    Does nothing while a stream is open (or being opened or closed): that would crash it."""
    if not _portaudio.acquire(timeout=0.5):
        return
    try:
        if _open_streams:
            return
        sd._terminate()
        sd._initialize()
    except Exception:
        log.warning("Could not refresh the audio device list", exc_info=True)
    finally:
        _portaudio.release()


class RecorderStuck(RuntimeError):
    pass


class Recording:
    """One hold of the hotkey: in-memory samples plus the autosave file."""

    def __init__(self, path):
        self.path = path
        self.chunks: list[np.ndarray] = []
        self.active = True                # audio callback appends only while True
        self.stream: sd.InputStream | None = None
        self.stopped = threading.Event()  # tells the autosaver to do its final flush
        self.file_lock = threading.Lock()
        self.discarded = False
        self._written = 0                 # chunks already in the file
        self._file = None

    def blocks(self) -> list[np.ndarray]:
        """What has been recorded so far."""
        return list(self.chunks)

    def wait_for_block(self, timeout: float = 0.06):
        """Wait for the block being filled right now: stop() throws an unfinished one away."""
        count, deadline = len(self.chunks), time.perf_counter() + timeout
        while len(self.chunks) == count and time.perf_counter() < deadline:
            time.sleep(0.002)

    def audio(self) -> np.ndarray:
        chunks = self.blocks()
        return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)

    # -- autosave (autosaver thread)
    def flush(self):
        with self.file_lock:
            if self.discarded:
                return
            new = self.chunks[self._written:]
            if not new:
                return
            pcm = (np.clip(np.concatenate(new), -1.0, 1.0) * 32767).astype("<i2").tobytes()
            if self._file is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._file = open(self.path, "wb")
                self._file.write(_wav_header(0))
            self._file.seek(0, os.SEEK_END)
            self._file.write(pcm)
            size = self._file.tell() - 44
            self._file.seek(0)
            self._file.write(_wav_header(size))  # keep the file a valid WAV after every flush
            self._file.flush()
            self._written += len(new)

    def close_file(self):
        with self.file_lock:
            if self._file:
                self._file.close()
                self._file = None

    def discard(self):
        """Delete the autosave file; the recording no longer needs to be recoverable."""
        with self.file_lock:
            self.discarded = True
            if self._file:
                self._file.close()
                self._file = None
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                log.exception("Could not delete %s", self.path)


def _wav_header(data_bytes: int) -> bytes:
    return (
        b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVE"
        + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16)
        + b"data" + struct.pack("<I", data_bytes)
    )


class Recorder:
    def __init__(self, on_level=None, device: str | None = None):
        self.on_level = on_level
        self.device = device  # microphone name, or None for the system default
        self._rec: Recording | None = None
        self._ops: queue.SimpleQueue = queue.SimpleQueue()
        self._busy: tuple[str, float] | None = None  # (op, started) while an op runs
        threading.Thread(target=self._audio_loop, name="audio", daemon=True).start()

    # -- UI thread: these only enqueue work and return immediately
    def start(self, on_error) -> Recording | None:
        """Begin a recording. on_error(rec, exc) is called on the audio thread if the mic
        can't be opened. Raises RecorderStuck if a previous audio op never finished."""
        busy = self._busy
        if busy and time.monotonic() - busy[1] > STUCK_SEC:
            raise RecorderStuck(f"audio '{busy[0]}' stuck for {time.monotonic() - busy[1]:.0f}s")
        if self._rec:
            return None
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        rec = self._rec = Recording(config.RECOVERY_DIR / f"recording-{stamp}.wav")
        self._ops.put(("open", rec, on_error))
        threading.Thread(target=self._autosave, args=(rec,), name="autosave", daemon=True).start()
        return rec

    def stop(self) -> Recording | None:
        """End the current recording; its audio() is complete as soon as this returns."""
        rec, self._rec = self._rec, None
        if not rec:
            return None
        rec.active = False
        rec.stopped.set()
        self._ops.put(("close", rec, None))
        return rec

    # -- audio thread
    def _audio_loop(self):
        while True:
            op, rec, on_error = self._ops.get()
            self._busy = (op, time.monotonic())
            try:
                with _portaudio:
                    if op == "open":
                        self._open(rec, on_error)
                    else:
                        self._close(rec)
            except Exception:
                log.exception("Audio %s failed", op)
            finally:
                self._busy = None

    def _open(self, rec: Recording, on_error):
        if not rec.active:  # released before we got here
            return

        def callback(indata, frames, t, status):
            if not rec.active:
                return
            mono = indata[:, 0].copy()
            rec.chunks.append(mono)
            if self.on_level:
                self.on_level(float(np.sqrt(np.mean(mono * mono))))

        try:
            index, extra = _resolve(self.device)
            # PortAudio resamples to 16 kHz for us (CoreAudio on macOS, MME / WASAPI
            # auto_convert on Windows).
            stream = sd.InputStream(
                device=index, samplerate=SAMPLE_RATE, channels=1, dtype="float32", blocksize=512,
                callback=callback, extra_settings=extra,
            )
            rec.stream = stream
            _open_streams.add(rec)
            stream.start()
        except Exception as e:
            self._close(rec)
            on_error(rec, e)
            return
        if not rec.active:  # released while the stream was opening
            self._close(rec)

    def _close(self, rec: Recording):
        stream, rec.stream = rec.stream, None
        if stream:
            try:
                stream.abort()  # samples are already in memory; don't drain
                stream.close()
            finally:
                _open_streams.discard(rec)

    # -- autosave thread (one per recording)
    def _autosave(self, rec: Recording):
        try:
            while not rec.stopped.wait(config.AUTOSAVE_SEC):
                rec.flush()
            rec.flush()
        except Exception:
            log.exception("Autosave failed for %s", rec.path)
        finally:
            rec.close_file()
