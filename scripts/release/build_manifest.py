#!/usr/bin/env python3
# pattern: Imperative Shell
"""Build the SHA256SUMS manifest for a staging directory of release archives.

Scans one flat directory, requires it to hold exactly the four expected
release archives, digests each one, and writes a sorted manifest of
"<digest>  <name>" lines. The result is self-validated by re-parsing it
through release_core before it is written.

Usage:

    python3 scripts/release/build_manifest.py --artifacts dist --output SHA256SUMS
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from release_core import (
    ARCHIVE_NAMES,
    DOWNLOAD_LIMIT_BYTES,
    ReleaseContractError,
    check_asset_name_set,
    parse_checksum_manifest,
    sha256_hex,
)


def read_staged_archive(path: Path) -> bytes:
    """Read one staged archive, enforcing the download size bound.

    Raises:
        ReleaseContractError: when the entry is not a regular file or is
            larger than the per-asset size bound.
        OSError: when the file cannot be read.
    """
    if not path.is_file():
        raise ReleaseContractError(f"{path} is not a regular file")
    size = path.stat().st_size
    if size > DOWNLOAD_LIMIT_BYTES:
        raise ReleaseContractError(
            f"{path} is {size} bytes, above the {DOWNLOAD_LIMIT_BYTES}-byte bound"
        )
    return path.read_bytes()


def build_manifest_text(payloads: dict[str, bytes]) -> str:
    """Render the sorted manifest for validated archive bytes.

    Raises:
        ReleaseContractError: when the staged set is not exactly the four
            expected archives or a self-parse round trip disagrees.
    """
    problems = check_asset_name_set(payloads, expected=ARCHIVE_NAMES)
    if problems:
        raise ReleaseContractError("; ".join(problems))
    lines = [f"{sha256_hex(payloads[name])}  {name}" for name in sorted(ARCHIVE_NAMES)]
    manifest_text = "\n".join(lines) + "\n"
    parse_checksum_manifest(manifest_text)  # self-check: manifest must re-parse
    return manifest_text


def main() -> int:
    """Digest the staging directory and write SHA256SUMS."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--artifacts", required=True, type=Path, help="directory holding the four archives"
    )
    parser.add_argument("--output", required=True, type=Path, help="manifest path to write")
    args = parser.parse_args()

    try:
        payloads: dict[str, bytes] = {}
        for entry in sorted(args.artifacts.iterdir()):
            if entry.name.startswith("."):
                continue
            payloads[entry.name] = read_staged_archive(entry)
        manifest_text = build_manifest_text(payloads)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(manifest_text, encoding="ascii")
    except (ReleaseContractError, OSError) as error:
        print(f"failed to build manifest: {error}", file=sys.stderr)
        return 1

    print(f"wrote {args.output} with {len(payloads)} entries")
    return 0


if __name__ == "__main__":
    sys.exit(main())
