"""Runtime configuration shared by both OCR processes."""

import os
from pathlib import Path


def tesseract_executable() -> str:
    executable = os.environ.get("DEWEY_TESSERACT_EXECUTABLE")
    if not executable or not Path(executable).is_absolute():
        raise ValueError("DEWEY_TESSERACT_EXECUTABLE must name an absolute executable path")
    return executable
