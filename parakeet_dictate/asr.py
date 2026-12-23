"""Speech recognition backends. Both run Parakeet TDT 0.6B v3 locally.

  mlx   parakeet-mlx on Apple Silicon (Metal), see mlx_model.py
  onnx  onnx-asr on ONNX Runtime: CPU everywhere, or DirectML / CUDA if that build of
        onnxruntime is installed

All loading and inference runs on one dedicated thread (MLX streams are thread-local, and
it keeps the ONNX session single-threaded from our side too).
"""

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

import numpy as np

from . import config

log = logging.getLogger("dictate")


class Job:
    """A queued transcription that can be abandoned, even halfway through."""

    def __init__(self):
        self.cancelled = False
        self.run_options = None  # ONNX Runtime's handle for stopping a run in progress
        self.future: Future | None = None

    def cancel(self):
        self.cancelled = True
        if self.run_options is not None:
            self.run_options.terminate = True

    def done(self) -> bool:
        return self.future.done()

    def result(self) -> str:
        return self.future.result()


class _CancellableSession:
    """ONNX: wraps the encoder session (nearly all of the run time) to pass the job's run options."""

    def __init__(self, session):
        self._session = session
        self.run_options = None

    def run(self, output_names, input_feed):
        return self._session.run(output_names, input_feed, self.run_options)

    def __getattr__(self, name):
        return getattr(self._session, name)


class Transcriber:
    def __init__(self, backend: str = config.BACKEND):
        self.backend = backend
        self._thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr")
        self._impl = None
        self._last_run = 0.0
        self._encoder: _CancellableSession | None = None  # ONNX, if runs can be cancelled
        self._job: Job | None = None  # the one running now

    def load(self) -> Future:
        return self._thread.submit(self._load)

    def transcribe(self, audio: np.ndarray) -> str:
        """Blocking; call from a worker thread, never the UI thread."""
        return self._thread.submit(self._run, audio).result()

    @property
    def can_cancel(self) -> bool:
        return self.backend == "mlx" or self._encoder is not None

    def submit(self, audio: np.ndarray) -> Job:
        """Start a transcription that can be cancelled (only if can_cancel)."""
        job = Job()
        if self._encoder is not None:
            import onnxruntime as rt

            job.run_options = rt.RunOptions()
        job.future = self._thread.submit(self._run_job, job, audio)
        return job

    def _run_job(self, job: Job, audio: np.ndarray) -> str:
        if job.cancelled:
            return ""
        self._job = job
        if self._encoder is not None:
            self._encoder.run_options = job.run_options
        try:
            return self._run(audio)
        except Exception:
            if job.cancelled:
                return ""
            raise
        finally:
            self._job = None
            if self._encoder is not None:
                self._encoder.run_options = None

    def _job_cancelled(self) -> bool:
        return self._job is not None and self._job.cancelled

    def _run(self, audio: np.ndarray) -> str:
        try:
            return self._impl(audio)
        finally:
            self._last_run = time.monotonic()

    def warm(self, idle_sec: float):
        """Run a second of silence if the model has been idle this long. After long idle periods
        the OS pages the model out (Windows) or swaps it (macOS), and reading it back made the
        next dictation take 10+ s. MLX's set_wired_limit doesn't prevent that: macOS unpins GPU
        memory a few seconds after the last run."""
        if self._impl and time.monotonic() - self._last_run >= idle_sec:
            self._thread.submit(self._run, np.zeros(config.SAMPLE_RATE, dtype=np.float32))

    def _keep_warm(self):
        while True:
            time.sleep(config.KEEP_WARM_SEC)
            self.warm(config.KEEP_WARM_SEC / 2)

    def _load(self):
        t0 = time.perf_counter()
        if self.backend == "mlx":
            self._impl = _load_mlx(self._job_cancelled)
        elif self.backend == "onnx":
            self._impl, self._encoder = _load_onnx()
        else:
            raise ValueError(f"Unknown PARAKEET_BACKEND {self.backend!r}")
        self._run(np.zeros(config.SAMPLE_RATE, dtype=np.float32))  # warm up kernels
        threading.Thread(target=self._keep_warm, name="keep-warm", daemon=True).start()
        log.info("Model ready (%s) in %.1fs", self.backend, time.perf_counter() - t0)


def _load_mlx(cancelled):
    from .mlx_model import MlxParakeet

    model = MlxParakeet(config.MLX_MODEL_ID)
    return _padded(lambda audio: model(audio, cancelled))


def _load_onnx():
    import os

    # Without Developer Mode Windows can't symlink; the HF cache copies files instead (fine).
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    if config.MODEL_DIR:
        os.environ["HF_HUB_CACHE"] = str(config.MODEL_DIR)  # read when huggingface_hub is imported
    import onnx_asr
    import onnxruntime as rt

    preferred = ["DmlExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider"]
    available = rt.get_available_providers()
    providers = [p for p in preferred if p in available] or available
    log.info("ONNX Runtime providers: %s (quantization=%s)", providers, config.ONNX_QUANTIZATION)
    options = rt.SessionOptions()
    options.intra_op_num_threads = config.ONNX_THREADS
    local = config.OPTIMIZED_MODEL_DIR
    if config.ONNX_QUANTIZATION != "int8" or not all((local / f).is_file() for f in config.OPTIMIZED_MODEL_FILES):
        local = None
    log.info("Model: %s", local or config.ONNX_MODEL_ID)
    model = onnx_asr.load_model(
        config.ONNX_MODEL_ID, local, quantization=config.ONNX_QUANTIZATION, providers=providers, sess_options=options
    )
    encoder = None
    if hasattr(getattr(model, "asr", None), "_encoder"):  # private, so do without if it moves
        encoder = model.asr._encoder = _CancellableSession(model.asr._encoder)
    else:
        log.warning("This onnx-asr version can't cancel runs; transcribing only at key release")

    def recognize(audio: np.ndarray) -> str:
        return model.recognize(audio, sample_rate=config.SAMPLE_RATE).strip()

    return _padded(recognize), encoder


# Seconds of silence added before and after. Parakeet often returns nothing when a recording
# starts or ends in the middle of speech, and invents a "Yeah." for near-silent ones; padding
# helps with both. Which clips come out empty varies with the padding, so other values rescue
# more. (Making the decoder's blank token less likely instead makes it invent whole phrases.)
PADDING = (0.25, 0.25)
RETRY_PADDING = ((0.0, 0.0), (0.4, 0.4))


def _padded(recognize):
    """Add the padding, and try again with other values if speech came out as nothing."""

    def attempt(audio: np.ndarray, before: float, after: float) -> str:
        return recognize(np.pad(audio, (int(before * config.SAMPLE_RATE), int(after * config.SAMPLE_RATE))))

    def run(audio: np.ndarray) -> str:
        audio = audio.astype(np.float32, copy=False)
        text = attempt(audio, *PADDING)
        if not text and _has_speech(audio):
            for padding in RETRY_PADDING:
                text = attempt(audio, *padding)
                if text:
                    log.info("Got no text at first; retry with padding %s worked", padding)
                    break
        return text

    return run


def _has_speech(audio: np.ndarray) -> bool:
    blocks = audio[: len(audio) // 512 * 512].reshape(-1, 512)
    if len(blocks) < 6:
        return False
    rms = np.sqrt(np.mean(blocks * blocks, axis=1))
    low, high = np.percentile(rms, (10, 90))
    # At least ~0.2 s that's loud enough, and not a steady noise such as a fan.
    return int(np.count_nonzero(rms > 0.005)) >= 6 and bool(high > 2 * low)
