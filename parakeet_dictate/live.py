"""Transcribe while the user is still talking, so most of the work is done at key release.

Whenever the speaker pauses, the audio so far is transcribed speculatively:
  - key released with nothing said since: that result is used as is;
  - speech resumed: the run is cancelled and a later pause starts a new one;
  - long dictation, and the pause falls at the end of a sentence: the text is kept and later
    runs only cover what follows, so the work left at release doesn't grow with the length.

Loudness only decides whether a result can be reused, never what is transcribed: if it's
unclear whether something was said after a speculative run, the audio is transcribed again.
"""

import logging
import threading

import numpy as np

log = logging.getLogger("dictate")

BLOCK = 512                # samples per recorder block (32 ms)
PAUSE_BLOCKS = 4           # ~0.13 s of quiet starts a speculative run; shorter costs much more CPU
COMMIT_PAUSE_BLOCKS = 13   # ~0.4 s of quiet after a sentence lets its text be kept
COMMIT_MIN_BLOCKS = 250    # ~8 s; shorter pieces lose context the model needs
QUIET_MAX_RMS = 0.003      # never call anything louder than this quiet
QUIET_RATIO = 0.12         # nor anything above this fraction of the speaker's own level
CLICK_BLOCKS = 2           # the hotkey's own click is allowed after a pause
POLL_SEC = 0.01


class LiveTranscription:
    """One dictation. blocks() returns the list of recorded blocks so far."""

    def __init__(self, asr, blocks):
        self._asr = asr
        self._blocks = blocks
        self._rms: list[float] = []
        self._base = 0                  # first block not covered by _kept
        self._kept: list[str] = []
        self._job = None                # speculative run over blocks [_base, _job_end)
        self._job_end = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.reused = False             # for the log
        threading.Thread(target=self._watch, name="live", daemon=True).start()

    # -- loudness
    def _update(self, blocks=None) -> list[np.ndarray]:
        if blocks is None:
            blocks = self._blocks()
        for b in blocks[len(self._rms):]:
            self._rms.append(float(np.sqrt(np.mean(b * b))))
        return blocks

    def _quiet(self, start: int) -> np.ndarray:
        level = np.percentile(self._rms, 90) if self._rms else 0.0
        return np.asarray(self._rms[start:]) < min(QUIET_MAX_RMS, QUIET_RATIO * level)

    def _job_is_current(self) -> bool:
        """Was nothing said after the speculative run's audio?"""
        if self._job is None:
            return False
        loud = int(np.count_nonzero(~self._quiet(self._job_end)))
        if loud == 0:
            return True
        before = self._quiet(max(self._base, self._job_end - 3))[:3]
        return loud <= CLICK_BLOCKS and len(before) == 3 and bool(before.all())

    # -- speculative runs (call with the lock held)
    def _drop_job(self):
        if self._job is not None:
            self._job.cancel()
            self._job = None

    def _start_job(self, blocks):
        self._drop_job()
        self._job_end = len(blocks)
        self._job = self._asr.submit(np.concatenate(blocks[self._base:]))

    def _watch(self):
        while not self._stop.wait(POLL_SEC):
            try:
                with self._lock:
                    if self._stop.is_set():
                        return
                    self._step()
            except Exception:
                log.exception("Live transcription failed; transcribing at release instead")
                return

    def _step(self):
        blocks = self._update()
        quiet = self._quiet(self._base)
        if self._job is not None and not self._job_is_current():
            self._drop_job()
        loud = np.flatnonzero(~quiet)
        if not len(loud):
            return
        pause = len(quiet) - 1 - int(loud[-1])
        if self._job is None:
            if pause >= PAUSE_BLOCKS:
                self._start_job(blocks)
        elif (pause >= COMMIT_PAUSE_BLOCKS and self._job_end - self._base >= COMMIT_MIN_BLOCKS
              and self._job.done()):
            text = self._job.result()
            if text.endswith((".", "?", "!")):
                self._kept.append(text)
                self._base = self._job_end
                self._job = None

    # -- end of the dictation
    def speaking(self) -> bool:
        """Is the latest audio speech (or unclear), rather than a pause?"""
        with self._lock:
            self._update()
            return not self._quiet(max(0, len(self._rms) - 2)).all()

    def key_released(self):
        """Call before stopping the recorder: uses the time that takes."""
        with self._lock:
            self._stop.set()
            blocks = self._update()
            if not self._job_is_current() and len(blocks) > self._base:
                self._start_job(blocks)

    def cancel(self):
        with self._lock:
            self._stop.set()
            self._drop_job()

    def finish(self, audio: np.ndarray) -> str:
        """Blocking; call from a worker thread with the complete recording."""
        with self._lock:
            self._stop.set()
            # From audio, not blocks(): the recorder may already be on the next dictation.
            self._update([audio[i:i + BLOCK] for i in range(0, len(audio), BLOCK)])
            text = None
            if self._kept and bool(self._quiet(self._base).all()):
                self._drop_job()
                text = ""
            elif self._job_is_current():
                try:
                    text = self._job.result()
                except Exception:
                    log.exception("Speculative run failed; transcribing again")
            self.reused = text is not None
            if text is None:
                self._drop_job()
                text = self._asr.transcribe(audio[self._base * BLOCK:])
            return " ".join(t for t in (*self._kept, text) if t)
