"""Module entrypoint for hidden Windows background runs via `pythonw.exe -m studyhub`."""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from studyhub.cli import app
from studyhub.logging_setup import redact_text, setup_logging


def _ensure_streams_for_pythonw() -> None:
    """Under pythonw.exe on Windows, sys.stdout/sys.stderr are None; bind them to os.devnull."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115


def run_cli() -> None:
    """Run StudyHub CLI while logging any uncaught exception into state/studyhub.log."""
    _ensure_streams_for_pythonw()
    try:
        app()
    except SystemExit:
        raise
    except Exception:
        logger = logging.getLogger("studyhub")
        if not logger.handlers:
            logger = setup_logging(Path.cwd() / "state" / "studyhub.log", level=logging.INFO)
        logger.exception(
            "Unhandled top-level exception in StudyHub CLI: %s",
            redact_text(" ".join(sys.argv)),
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    run_cli()
