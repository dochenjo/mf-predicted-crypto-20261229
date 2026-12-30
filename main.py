#!/usr/bin/env python3
"""Entrypoint shim for the Quiet Tide entry.

The harness ships the bot payload in one directory and expects
the prediction artifact in another. This shim moves that single
file across untouched -- raw bytes, no decoding, no newline
translation, no JSON round-trip -- from MAKEFUN_BOT_DIR (default
/bot) to MAKEFUN_OUTPUT_DIR (default /output). Failures go to
stderr with a non-zero exit; a loud failure beats a silent
partial copy.
"""

import os
import shutil
import sys
from pathlib import Path

ARTIFACT_NAME = "PREDICTED.json"


def resolve_dirs() -> tuple[Path, Path]:
    """Read the source/destination folders, falling back to harness paths."""
    shipped_in = Path(os.environ.get("MAKEFUN_BOT_DIR") or "/bot")
    deliver_to = Path(os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    return shipped_in, deliver_to


def deliver() -> Path:
    """Copy the artifact byte-for-byte and return where it landed."""
    source_dir, output_dir = resolve_dirs()
    source_file = source_dir / ARTIFACT_NAME
    if not source_file.is_file():
        raise FileNotFoundError(f"missing artifact: {source_file}")
    output_dir.mkdir(parents=True, exist_ok=True)
    landed = output_dir / ARTIFACT_NAME
    # copyfile streams raw bytes; metadata (times, modes) is not
    # part of the contract, only the content is.
    shutil.copyfile(source_file, landed)
    return landed


def main() -> int:
    try:
        landed = deliver()
    except OSError as problem:
        print(f"entrypoint: {problem}", file=sys.stderr)
        return 1
    print(f"entrypoint: wrote {landed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
