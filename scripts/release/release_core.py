# pattern: Functional Core
"""Pure contracts for the dattobcdr-mcp release pipeline.

Tag/version binding, asset-name and checksum-manifest validation, archive
structure checks, CI-run gating decisions, and publish/verify decisions all
live here as plain functions over data. Callers (the scripts in this
directory) perform all network, filesystem, and subprocess I/O and pass
bytes, text, and parsed JSON in, so every rule is unit-testable without
network access.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import re
import tarfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

PACKAGE_NAME = "dattobcdr-mcp"
BINARY_NAME = "dattobcdr-mcp"
MANIFEST_NAME = "SHA256SUMS"

TARGETS = (
    "aarch64-apple-darwin",
    "aarch64-unknown-linux-gnu",
    "x86_64-apple-darwin",
    "x86_64-unknown-linux-gnu",
)
ARCHIVE_NAMES = tuple(f"{PACKAGE_NAME}-{target}.tar.gz" for target in TARGETS)
EXPECTED_ASSET_NAMES = frozenset({*ARCHIVE_NAMES, MANIFEST_NAME})

WORKFLOW_PATH = ".github/workflows/ci.yml"
MAIN_BRANCH = "main"

TAP_REPOSITORY = "jakewimmer/homebrew-tools"
TAP_EVENT_TYPE = "homebrew-tools-release"
SOURCE_REPOSITORY = "jakewimmer/dattobcdr-mcp"

_TAG_PATTERN = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")

# Upper bound for any single downloaded release asset; archives are a few
# MiB and the manifest is bytes, so 64 MiB is a generous safety net.
DOWNLOAD_LIMIT_BYTES = 64 * 1024 * 1024


class ReleaseContractError(ValueError):
    """Raised when an input is structurally invalid, not merely rejected."""


def is_canonical_tag(tag: str) -> bool:
    """Return True for canonical stable tags of the form vX.Y.Z.

    Prerelease suffixes, build metadata, and missing components are all
    rejected so only stable semver releases can reach publication.
    """
    return bool(_TAG_PATTERN.match(tag))


def tag_version(tag: str) -> str:
    """Return the bare version ("0.1.0") for a canonical tag.

    Raises:
        ReleaseContractError: when the tag is not canonical.
    """
    if not is_canonical_tag(tag):
        raise ReleaseContractError(f"tag {tag!r} is not a canonical vX.Y.Z release tag")
    return tag[1:]


def parse_cargo_package_version(manifest_text: str) -> str | None:
    """Extract the [package] version from Cargo.toml text.

    Args:
        manifest_text: full text of a Cargo.toml file.

    Returns:
        The version string declared in the first [package] section, or None
        when absent. Values in other sections are ignored.
    """
    section = ""
    for raw_line in manifest_text.splitlines():
        line = raw_line.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section != "package":
            continue
        name, separator, value = line.partition("=")
        if separator and name.strip() == "version":
            value = value.strip()
            if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
                return value[1:-1]
    return None


def tag_matches_package_version(tag: str, package_version: str | None) -> bool:
    """Return True when a canonical tag equals the Cargo package version."""
    if not is_canonical_tag(tag) or package_version is None:
        return False
    return tag_version(tag) == package_version


def sha256_hex(data: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of a byte string."""
    return hashlib.sha256(data).hexdigest()


def check_asset_name_set(
    names: Iterable[str], expected: Iterable[str] | None = None
) -> list[str]:
    """Validate that asset names are exactly the expected set.

    Args:
        names: asset names as reported by a release or staging directory.
        expected: the required name set; defaults to the full published
            asset set (four archives plus the manifest). Callers checking a
            pre-manifest staging directory pass expected=ARCHIVE_NAMES.

    Returns:
        A list of human-readable problems; empty when the set matches
        exactly (no duplicates, no missing names, no unexpected names).
    """
    required = frozenset(expected) if expected is not None else EXPECTED_ASSET_NAMES
    problems: list[str] = []
    seen: dict[str, int] = {}
    for name in names:
        seen[name] = seen.get(name, 0) + 1
    for name, count in sorted(seen.items()):
        if count > 1:
            problems.append(f"duplicate asset name {name!r} appears {count} times")
    for name in sorted(set(seen) - required):
        problems.append(f"unexpected asset name {name!r}")
    for name in sorted(required - set(seen)):
        problems.append(f"missing asset {name!r}")
    return problems


def release_asset_names(release: Mapping[str, object]) -> list[str]:
    """Extract asset names from a GitHub release object.

    Raises:
        ReleaseContractError: when the release has no assets list or an
            entry lacks a name.
    """
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise ReleaseContractError("release response has no assets list")
    names: list[str] = []
    for asset in assets:
        if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
            raise ReleaseContractError("release asset entry is missing a name")
        names.append(asset["name"])
    return names


def parse_checksum_manifest(manifest_text: str) -> dict[str, str]:
    """Parse a SHA256SUMS manifest into name -> digest.

    Args:
        manifest_text: text of the manifest; one "<digest>  <name>" per line.

    Returns:
        Mapping from archive name to lowercase digest.

    Raises:
        ReleaseContractError: on blank-line-free malformed lines, duplicate
            entries, non-hex or wrong-length digests, names that are not the
            expected archives, or a wrong entry count.
    """
    entries: dict[str, str] = {}
    for line_number, raw_line in enumerate(manifest_text.splitlines(), start=1):
        line = raw_line.rstrip("\r")
        if not line.strip():
            continue
        digest, separator, name = line.partition("  ")
        digest = digest.strip()
        name = name.strip()
        if not separator or not digest or not name:
            raise ReleaseContractError(
                f"manifest line {line_number} is malformed: expected '<digest>  <name>'"
            )
        if not _SHA256_PATTERN.match(digest):
            raise ReleaseContractError(
                f"manifest line {line_number} has a malformed SHA-256 digest"
            )
        if name in entries:
            raise ReleaseContractError(
                f"manifest line {line_number} duplicates entry {name!r}"
            )
        entries[name] = digest
    unexpected = sorted(set(entries) - set(ARCHIVE_NAMES))
    missing = sorted(set(ARCHIVE_NAMES) - set(entries))
    if unexpected:
        raise ReleaseContractError(f"manifest has unexpected entries: {unexpected}")
    if missing:
        raise ReleaseContractError(f"manifest is missing entries: {missing}")
    if len(entries) != len(ARCHIVE_NAMES):
        raise ReleaseContractError(
            f"manifest must contain exactly {len(ARCHIVE_NAMES)} entries"
        )
    return entries


def validate_checksums(
    manifest: Mapping[str, str], payloads: Mapping[str, bytes]
) -> list[str]:
    """Compare recorded digests against the actual bytes of each asset.

    Args:
        manifest: name -> digest from parse_checksum_manifest.
        payloads: name -> downloaded or staged bytes.

    Returns:
        Problems (missing payloads and digest mismatches); empty when every
        recorded digest matches the corresponding bytes.
    """
    problems: list[str] = []
    for name in sorted(manifest):
        payload = payloads.get(name)
        if payload is None:
            problems.append(f"no bytes available to verify {name!r}")
            continue
        actual = sha256_hex(payload)
        if actual != manifest[name]:
            problems.append(
                f"checksum mismatch for {name!r}: manifest {manifest[name]}, actual {actual}"
            )
    for name in sorted(set(payloads) - set(manifest)):
        problems.append(f"bytes present for {name!r} but manifest has no entry")
    return problems


def verify_asset_payloads(
    manifest: Mapping[str, str], payloads: Mapping[str, bytes]
) -> list[str]:
    """Validate archive payloads against a manifest, ignoring the manifest itself.

    The SHA256SUMS asset cannot cover its own bytes, so it is excluded from
    the extra-payload check; everything else behaves like validate_checksums.
    """
    archive_payloads = {
        name: data for name, data in payloads.items() if name != MANIFEST_NAME
    }
    return validate_checksums(manifest, archive_payloads)


@dataclass(frozen=True)
class ArchiveMember:
    """One member of a packaged archive, reduced to contract-relevant facts."""

    name: str
    kind: str  # "file", "dir", "symlink", "hardlink", or "other"
    executable: bool
    size: int


def _member_kind(member: tarfile.TarInfo) -> str:
    if member.isreg():
        return "file"
    if member.isdir():
        return "dir"
    if member.issym():
        return "symlink"
    if member.islnk():
        return "hardlink"
    return "other"


def inspect_archive(data: bytes) -> list[ArchiveMember]:
    """Read a packaged tar.gz archive and describe its members.

    Args:
        data: full archive bytes.

    Returns:
        One ArchiveMember per tar member, in archive order.

    Raises:
        ReleaseContractError: when the bytes are not a readable gzip tar.
    """
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            return [
                ArchiveMember(
                    name=member.name,
                    kind=_member_kind(member),
                    executable=bool(member.mode & 0o111),
                    size=member.size,
                )
                for member in archive.getmembers()
            ]
    except (tarfile.TarError, OSError, EOFError) as error:
        raise ReleaseContractError(f"unreadable archive: {error}") from error


def validate_archive(data: bytes) -> list[str]:
    """Validate that an archive contains exactly one root executable binary.

    Args:
        data: full archive bytes.

    Returns:
        Problems; empty when the archive holds exactly one regular,
        executable root member named dattobcdr-mcp and nothing else.
        Symlinks, hardlinks, directories, extra members, and path-like
        names are all rejected.
    """
    problems: list[str] = []
    try:
        members = inspect_archive(data)
    except ReleaseContractError as error:
        return [str(error)]
    if len(members) != 1:
        names = [member.name for member in members]
        problems.append(f"archive must contain exactly 1 member, found {len(members)}: {names}")
        return problems
    member = members[0]
    if member.name != BINARY_NAME:
        problems.append(
            f"archive member must be named {BINARY_NAME!r} at the root, found {member.name!r}"
        )
    if member.kind != "file":
        problems.append(f"archive member must be a regular file, found {member.kind}")
    if not member.executable:
        problems.append("archive member must be executable")
    if member.size <= 0:
        problems.append("archive member must not be empty")
    return problems


@dataclass(frozen=True)
class CiRun:
    """The subset of a GitHub workflow run that the CI gate reasons about."""

    id: int
    head_sha: str
    head_branch: str
    event: str
    path: str
    status: str
    conclusion: str | None


def ci_gate_decision(runs: Iterable[CiRun], sha: str) -> str:
    """Decide whether the required main-branch CI has passed for a commit.

    Args:
        runs: workflow runs fetched for the repository (any branch/event).
        sha: the exact commit SHA the release is bound to.

    Returns:
        "satisfied" when the newest matching run completed successfully on
        main, "failed" when it completed unsuccessfully, and "waiting"
        when there is no matching run yet or it is still running. A run only
        counts when it is a push to main of the exact CI workflow file for
        the exact SHA, so PR merge commits and unrelated green runs never
        satisfy the gate.
    """
    matching = [
        run
        for run in runs
        if run.head_sha == sha
        and run.head_branch == MAIN_BRANCH
        and run.event == "push"
        and run.path == WORKFLOW_PATH
    ]
    if not matching:
        return "waiting"
    latest = max(matching, key=lambda run: run.id)
    if latest.status != "completed":
        return "waiting"
    if latest.conclusion == "success":
        return "satisfied"
    return "failed"


def divergent_assets(
    existing: Mapping[str, bytes], staged: Mapping[str, bytes]
) -> list[str]:
    """Return asset names present on both sides with different bytes.

    Divergence is a safe-stop condition: the publisher must fail without
    deleting or overwriting anything.
    """
    return sorted(
        name for name in existing if name in staged and existing[name] != staged[name]
    )


def missing_assets(
    expected: Iterable[str], existing_names: Iterable[str]
) -> list[str]:
    """Return expected asset names that are not yet uploaded."""
    return sorted(set(expected) - set(existing_names))


def extra_assets(expected: Iterable[str], existing_names: Iterable[str]) -> list[str]:
    """Return uploaded asset names that are not in the expected set."""
    return sorted(set(existing_names) - set(expected))


def release_metadata_problems(release: Mapping[str, object], tag: str) -> list[str]:
    """Validate that a release object is a published, non-prerelease match.

    Args:
        release: parsed GitHub release JSON.
        tag: the expected tag name.

    Returns:
        Problems; empty when the release is published, not a prerelease,
        and bound to the expected tag.
    """
    problems: list[str] = []
    if release.get("draft"):
        problems.append("release is still a draft")
    if release.get("prerelease"):
        problems.append("release is marked prerelease")
    if release.get("tag_name") != tag:
        problems.append(
            f"release tag_name {release.get('tag_name')!r} does not match {tag!r}"
        )
    return problems


def release_body(tag: str) -> str:
    """Build the deterministic release description for a canonical tag."""
    version = tag_version(tag)
    lines = [
        f"dattobcdr-mcp {version}",
        "",
        "Read-only MCP server for inspecting Datto BCDR appliances.",
        "",
        "Archives contain a single static `dattobcdr-mcp` binary for:",
    ]
    lines.extend(f"- `{target}`" for target in TARGETS)
    lines.extend(
        [
            "",
            "Verify downloads against the `SHA256SUMS` manifest. Archives are",
            "unpackaged with `tar -xzf`; the binary reads Datto BCDR API",
            "credentials from `DATTO_BCDR_API_USERNAME` and",
            "`DATTO_BCDR_API_PASSWORD` in its environment.",
        ]
    )
    return "\n".join(lines) + "\n"


def build_archive_bytes(payload: bytes) -> bytes:
    """Encode one executable binary as the deterministic release archive.

    Args:
        payload: full contents of the dattobcdr-mcp binary.

    Returns:
        gzip-compressed tar bytes containing a single root member named
        dattobcdr-mcp (regular file, mode 0755, uid/gid 0, mtime 0) with a
        zero gzip timestamp, so archive bytes depend only on the payload.

    Raises:
        ReleaseContractError: when the payload is empty.
    """
    if not payload:
        raise ReleaseContractError("refusing to package an empty binary")
    member = tarfile.TarInfo(name=BINARY_NAME)
    member.size = len(payload)
    member.mode = 0o755
    member.mtime = 0
    member.uid = 0
    member.gid = 0
    member.uname = ""
    member.gname = ""
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0, compresslevel=9) as compressed:
        with tarfile.open(
            fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT
        ) as archive:
            archive.addfile(member, io.BytesIO(payload))
    return buffer.getvalue()


def notification_problems(
    tap_repository: str,
    event_type: str,
    source_repository: str,
    tag: str,
) -> list[str]:
    """Validate a tap notification against the fixed enrollment contract.

    The tap listens for exactly one event from exactly one producer, so
    every value must match the enrolled constants and the tag must be a
    canonical release tag.
    """
    problems: list[str] = []
    if tap_repository != TAP_REPOSITORY:
        problems.append(f"tap repository must be {TAP_REPOSITORY!r}, got {tap_repository!r}")
    if event_type != TAP_EVENT_TYPE:
        problems.append(f"event type must be {TAP_EVENT_TYPE!r}, got {event_type!r}")
    if source_repository != SOURCE_REPOSITORY:
        problems.append(
            f"source repository must be {SOURCE_REPOSITORY!r}, got {source_repository!r}"
        )
    if not is_canonical_tag(tag):
        problems.append(f"tag {tag!r} is not a canonical vX.Y.Z release tag")
    return problems
