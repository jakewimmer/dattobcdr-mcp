#!/usr/bin/env python3
# pattern: Imperative Shell
"""Package one built dattobcdr-mcp binary into its release archive.

Reads the built binary from disk, resolves the archive contract from the
known target (never from a supplied suffix), delegates archive encoding to
release_core, self-validates the result, and writes the archive named
dattobcdr-mcp-<target>.tar.gz, or dattobcdr-mcp-<target>.zip for the
Windows target.

Usage:

    python3 scripts/release/package_archive.py \
        --binary target/release/<target>/dattobcdr-mcp \
        --target <target> \
        --output dist/<expected-archive-name>
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from release_core import (
    WINDOWS_ARCHIVE_NAME,
    ReleaseContractError,
    archive_contract_for_target,
    build_archive_bytes,
    build_zip_archive_bytes,
    sha256_hex,
    validate_release_archive,
)


def read_packaged_binary(path: Path) -> bytes:
    """Read the built binary, refusing anything unusual.

    Raises:
        ReleaseContractError: when the path is not a regular file, or is
            not executable on POSIX systems.
        OSError: when the file cannot be read.
    """
    if not path.is_file():
        raise ReleaseContractError(f"{path} is not a regular file")
    # Windows files carry no Unix executable bit, so the POSIX access check
    # is enforced on POSIX hosts only.
    if os.name == "posix" and not os.access(path, os.X_OK):
        raise ReleaseContractError(f"{path} is not executable")
    return path.read_bytes()


def build_archive(name: str, payload: bytes) -> bytes:
    """Encode the payload as the archive the name's contract requires."""
    if name == WINDOWS_ARCHIVE_NAME:
        return build_zip_archive_bytes(payload)
    return build_archive_bytes(payload)


def main() -> int:
    """Package one binary and write the archive; print its digest."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path, help="built binary path")
    parser.add_argument(
        "--target", required=True, help="Rust target triple used in the archive name"
    )
    parser.add_argument("--output", required=True, type=Path, help="archive path to write")
    args = parser.parse_args()

    try:
        archive_name, _format = archive_contract_for_target(args.target)
    except ReleaseContractError as error:
        print(f"failed to package {args.target}: {error}", file=sys.stderr)
        return 1
    if args.output.name != archive_name:
        print(
            f"output name {args.output.name!r} does not match target {args.target!r}; "
            f"expected {archive_name!r}",
            file=sys.stderr,
        )
        return 1

    try:
        payload = read_packaged_binary(args.binary)
        archive_bytes = build_archive(archive_name, payload)
        problems = validate_release_archive(archive_name, archive_bytes)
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
