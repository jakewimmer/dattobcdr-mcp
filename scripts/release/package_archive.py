#!/usr/bin/env python3
# pattern: Imperative Shell
"""Package one built dattobcdr-mcp binary into its release .tar.gz archive.

Reads the built binary from disk, delegates archive encoding to
release_core.build_archive_bytes, self-validates the result, and writes the
archive named dattobcdr-mcp-<target>.tar.gz.

Usage:

    python3 scripts/release/package_archive.py \
        --binary target/release/<target>/dattobcdr-mcp \
        --target <target> \
        --output dist/dattobcdr-mcp-<target>.tar.gz
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from release_core import (
    BINARY_NAME,
    ReleaseContractError,
    build_archive_bytes,
    sha256_hex,
    validate_archive,
)


def read_packaged_binary(path: Path) -> bytes:
    """Read the built binary, refusing anything unusual.

    Raises:
        ReleaseContractError: when the path is not a regular executable file.
        OSError: when the file cannot be read.
    """
    if not path.is_file():
        raise ReleaseContractError(f"{path} is not a regular file")
    if not os.access(path, os.X_OK):
        raise ReleaseContractError(f"{path} is not executable")
    return path.read_bytes()


def main() -> int:
    """Package one binary and write the archive; print its digest."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path, help="built binary path")
    parser.add_argument(
        "--target", required=True, help="Rust target triple used in the archive name"
    )
    parser.add_argument("--output", required=True, type=Path, help="archive path to write")
    args = parser.parse_args()

    expected_name = f"{BINARY_NAME}-{args.target}.tar.gz"
    if args.output.name != expected_name:
        print(
            f"output name {args.output.name!r} does not match target {args.target!r}; "
            f"expected {expected_name!r}",
            file=sys.stderr,
        )
        return 1

    try:
        payload = read_packaged_binary(args.binary)
        archive_bytes = build_archive_bytes(payload)
        problems = validate_archive(archive_bytes)
        if problems:
            print(
                "packaged archive failed self-validation: " + "; ".join(problems),
                file=sys.stderr,
            )
            return 1
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(archive_bytes)
    except (ReleaseContractError, OSError) as error:
        print(f"failed to package {args.binary}: {error}", file=sys.stderr)
        return 1

    print(
        f"packaged {args.output} ({len(archive_bytes)} bytes, "
        f"sha256 {sha256_hex(archive_bytes)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
