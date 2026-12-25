"""Settings, per-OS paths, logging and the single-instance lock."""

import faulthandler
import json
import logging
import os
import sys
import threading
from pathlib import Path

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"

SAMPLE_RATE = 16000
MIN_HOLD_SEC = 0.25          # shorter hotkey taps are treated as accidental and ignored
MIN_AUDIO_SEC = 0.2
PASTE_RESTORE_DELAY = 0.4    # wait for the target app to read the clipboard before restoring it
TRAILING_SPACE = True        # so consecutive dictations don't run together
AUTOSAVE_SEC = 3.0           # how often an in-progress recording is written to RECOVERY_DIR

# ASR backend: "mlx" (Apple Silicon) or "onnx" (Windows, or anywhere ONNX Runtime runs).
BACKEND = os.environ.get("PARAKEET_BACKEND", "mlx" if IS_MAC else "onnx")
MLX_MODEL_ID = "mlx-community/parakeet-tdt-0.6b-v3"
ONNX_MODEL_ID = "nemo-parakeet-tdt-0.6b-v3"      # onnx-asr name -> istupakov/parakeet-tdt-0.6b-v3-onnx
# int8 is ~670 MB and transcribes a few seconds of speech in ~0.2 s on CPU. "" = full fp32.
ONNX_QUANTIZATION = os.environ.get("PARAKEET_QUANT", "int8") or None
# More threads than this gain little, and ORT's default (all cores) is several times slower when
# the machine is busy, because every step waits for the most delayed thread.
ONNX_THREADS = int(os.environ.get("PARAKEET_THREADS", min(8, os.cpu_count() or 4)))
KEEP_WARM_SEC = 30.0 if IS_MAC else 60.0  # run the idle model this often so the OS keeps it in RAM

if IS_MAC:
    LOG_PATH = Path.home() / "Library/Logs/ParakeetDictate.log"
    LOCK_PATH = Path.home() / "Library/Caches/ParakeetDictate.lock"
    SETTINGS_PATH = Path.home() / "Library/Application Support/ParakeetDictate/settings.json"
    RECOVERY_DIR = Path.home() / "Library/Application Support/ParakeetDictate/recovery"
else:
    _base = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share")) / "ParakeetDictate"
    _base.mkdir(parents=True, exist_ok=True)
    LOG_PATH = _base / "ParakeetDictate.log"
    LOCK_PATH = _base / "ParakeetDictate.lock"
    SETTINGS_PATH = _base / "settings.json"
    RECOVERY_DIR = _base / "recovery"

# Windows: our own model folder, because clean-ups tend to delete the shared ~/.cache/huggingface.
MODEL_DIR = LOG_PATH.parent / "models" if IS_WIN else None
# Built by tools/optimize_model.py: about twice as fast. Used instead of the download if complete.
OPTIMIZED_MODEL_DIR = LOG_PATH.parent / "models" / "optimized"
OPTIMIZED_MODEL_FILES = ("encoder-model.int8.onnx", "decoder_joint-model.int8.onnx", "vocab.txt", "config.json")
# Exists after the user quits on purpose, so the keep-alive task leaves the app closed. Any
# normal launch (including the one at sign-in) removes it.
QUIT_MARKER = LOCK_PATH.with_suffix(".quit")
# How other programs find the local API (api.py): its port and token for this run.
API_PATH = SETTINGS_PATH.with_name("api.json")
CRASH_LOG_PATH = LOG_PATH.with_name("ParakeetDictate-crash.log")


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        logging.getLogger("dictate").exception("Bad settings file %s; using defaults", SETTINGS_PATH)
        return {}


def save_setting(key: str, value):
    s = load_settings()
    s[key] = value
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=2), encoding="utf-8")
    os.replace(tmp, SETTINGS_PATH)


def setup_logging() -> logging.Logger:
    handlers: list[logging.Handler] = [logging.FileHandler(LOG_PATH, encoding="utf-8")]
    if sys.stderr is not None:  # None under pythonw / windowed PyInstaller builds
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # HF hub logs every request at INFO
    return logging.getLogger("dictate")


def raise_priority():
    """Windows: slightly above normal, so dictation stays quick while builds use every core."""
    if IS_WIN:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        if not kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x8000):  # ABOVE_NORMAL
            logging.getLogger("dictate").warning("Could not raise priority: %d", ctypes.get_last_error())


def log_crashes():
    """Uncaught exceptions go to the log; hard crashes (access violations) to CRASH_LOG_PATH."""
    log = logging.getLogger("dictate")
    sys.excepthook = lambda *exc: log.critical("Uncaught exception", exc_info=exc)
    threading.excepthook = lambda a: log.critical(
        "Uncaught exception in thread %s", a.thread.name if a.thread else "?",
        exc_info=(a.exc_type, a.exc_value, a.exc_traceback),
    )
    faulthandler.enable(open(CRASH_LOG_PATH, "a", encoding="utf-8"))  # it keeps the file open


def single_instance_lock(quiet: bool = False):
    """Exit if another copy is already running (e.g. login item + a manual launch).

    Returns the open lock file; keep a reference to it for the life of the process.
    """
    f = open(LOCK_PATH, "a+")
    try:
        if IS_WIN:
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:  # BlockingIOError on POSIX, PermissionError on Windows
        if not quiet:
            logging.getLogger("dictate").info("Another instance is already running; exiting")
        sys.exit(0)
    return f
