"""Entry point: python -m parakeet_dictate

--keepalive is how the Windows scheduled task launches it: exit quietly if the app is already
running or the user quit it on purpose, otherwise start it.
"""

import logging
import os
import sys

from . import config


def main():
    keepalive = "--keepalive" in sys.argv[1:]
    if keepalive and config.QUIT_MARKER.exists():
        return
    config.setup_logging()
    _lock = config.single_instance_lock(quiet=keepalive)  # noqa: F841 - held for the life of the process
    config.QUIT_MARKER.unlink(missing_ok=True)
    # pythonw has no console, so these are None, and libraries that print (the model download's
    # progress bar) would crash.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    config.log_crashes()
    config.raise_priority()
    # The default 5 ms lets the overlay animation hold up the transcription thread.
    sys.setswitchinterval(0.0005)
    logging.getLogger("dictate").info(
        "Started (pid %d%s)", os.getpid(), ", by the keep-alive task" if keepalive else ""
    )
    if config.IS_MAC:
        from .mac_app import main as run
    elif config.IS_WIN:
        from .win_app import main as run
    else:
        raise SystemExit("Parakeet Dictate supports macOS and Windows only")
    run()


if __name__ == "__main__":
    main()
