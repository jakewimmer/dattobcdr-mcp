#!/usr/bin/env python3
# pattern: Imperative Shell
"""Build the SHA256SUMS manifest for a staging directory of release archives.

Scans one flat directory, requires it to hold exactly the archives the
release contract requires, digests each one, and writes a sorted manifest
of "<digest>  <name>" lines. The required archive set comes from an
explicit tag or, for workflow_dispatch builds where the ref is a branch,
from the checked-out Cargo.toml package version. The result is
self-validated by re-parsing it through release_core before it is written.

Usage:

    python3 scripts/release/build_manifest.py --artifacts dist --output SHA256SUMS
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from release_core import (
    DOWNLOAD_LIMIT_BYTES,
    ReleaseContractError,
    check_asset_name_set,
    expected_archive_names,
    is_canonical_tag,
    parse_cargo_package_version,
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


def resolve_expected_archives(tag: str | None, package_manifest: Path) -> tuple[str, ...]:
    """Resolve the required archive set for the release being built.

    The version always comes from the source tree for workflow_dispatch
    builds (where the ref name is a branch, not a tag) and from the pushed
    tag otherwise; a branch name is never treated as a version.

    Raises:
        ReleaseContractError: when the tag is invalid, the Cargo manifest
            lacks a version, or the resolved version has no contract.
        OSError: when the manifest cannot be read.
    """
    if tag is not None:
        if not is_canonical_tag(tag):
            raise ReleaseContractError(
                f"tag {tag!r} is not a canonical vX.Y.Z release tag"
            )
        return expected_archive_names(tag)
    version = parse_cargo_package_version(package_manifest.read_text(encoding="utf-8"))
    if version is None:
        raise ReleaseContractError(
            f"{package_manifest} declares no [package] version; cannot resolve "
            "the release contract for a workflow_dispatch build"
        )
    return expected_archive_names(f"v{version}")


def build_manifest_text(
    payloads: dict[str, bytes], expected_archives: tuple[str, ...]
) -> str:
    """Render the sorted manifest for validated archive bytes.

    Raises:
        ReleaseContractError: when the staged set is not exactly the
            expected archives or a self-parse round trip disagrees.
    """
    problems = check_asset_name_set(payloads, expected=expected_archives)
    if problems:
        raise ReleaseContractError("; ".join(problems))
    lines = [
        f"{sha256_hex(payloads[name])}  {name}" for name in sorted(expected_archives)
    ]
    manifest_text = "\n".join(lines) + "\n"
    parse_checksum_manifest(manifest_text, expected_archives)  # self-check: re-parses
    return manifest_text


def main() -> int:
    """Digest the staging directory and write SHA256SUMS."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--artifacts", required=True, type=Path, help="directory holding the release archives"
    )
    parser.add_argument("--output", required=True, type=Path, help="manifest path to write")
    parser.add_argument(
        "--tag",
        default=None,
        help="release tag (vX.Y.Z); defaults to the version in the checked-out Cargo.toml",
    )
    parser.add_argument(
        "--package-manifest",
        type=Path,
        default=Path("Cargo.toml"),
        help="Cargo.toml used to derive the version when --tag is absent",
    )
    args = parser.parse_args()

    try:
        expected_archives = resolve_expected_archives(args.tag, args.package_manifest)
        payloads: dict[str, bytes] = {}
        for entry in sorted(args.artifacts.iterdir()):
            if entry.name.startswith("."):
                continue
            payloads[entry.name] = read_staged_archive(entry)
        manifest_text = build_manifest_text(payloads, expected_archives)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(manifest_text, encoding="ascii")
    except (ReleaseContractError, OSError) as error:
        print(f"failed to build manifest: {error}", file=sys.stderr)
        return 1

    print(f"wrote {args.output} with {len(payloads)} entries")
    return 0


if __name__ == "__main__":
    sys.exit(main())
