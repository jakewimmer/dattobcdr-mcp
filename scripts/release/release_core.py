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
import zlib
import zipfile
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
UNIX_ONLY_ASSET_NAMES = frozenset({*ARCHIVE_NAMES, MANIFEST_NAME})

WINDOWS_TARGET = "x86_64-pc-windows-msvc"
WINDOWS_BINARY_NAME = "dattobcdr-mcp.exe"
WINDOWS_ARCHIVE_NAME = f"{PACKAGE_NAME}-{WINDOWS_TARGET}.zip"
FULL_ASSET_NAMES = frozenset({*ARCHIVE_NAMES, WINDOWS_ARCHIVE_NAME, MANIFEST_NAME})

# The asset contract is bound to the release version: v0.1.0 ships exactly
# the four Unix archives plus the manifest, and v0.1.1 and later add the
# Windows ZIP. No contract exists before v0.1.0, so older versions fail
# instead of silently matching either shape.
FIRST_RELEASED_VERSION = (0, 1, 0)
WINDOWS_INTRODUCED_VERSION = (0, 1, 1)

WORKFLOW_PATH = ".github/workflows/ci.yml"
MAIN_BRANCH = "main"

TAP_REPOSITORY = "jakewimmer/homebrew-tools"
TAP_EVENT_TYPE = "homebrew-tools-release"
SOURCE_REPOSITORY = "jakewimmer/dattobcdr-mcp"

_TAG_PATTERN = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")

# Upper bound for any single downloaded release asset; archives are a few
# MiB and the manifest is bytes, so 64 MiB is a generous safety net.
DOWNLOAD_LIMIT_BYTES = 64 * 1024 * 1024

# Upper bound for the decompressed size of a single ZIP member. The packed
# binary is ~13 MiB uncompressed, so the same practical cap as the download
# bound applies consistently to declared and actual member sizes.
ZIP_MEMBER_LIMIT_BYTES = 64 * 1024 * 1024

_ZIP_FILE_TYPE_MASK = 0o170000
_ZIP_REGULAR_FILE_TYPE = 0o100000
_ZIP_SYMLINK_FILE_TYPE = 0o120000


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


def version_key(version: str) -> tuple[int, int, int]:
    """Parse a semantic version into a comparable integer tuple.

    Raises:
        ReleaseContractError: when the version is not X.Y.Z with integer parts.
    """
    match = _VERSION_PATTERN.match(version)
    if match is None:
        raise ReleaseContractError(f"version {version!r} is not a numeric X.Y.Z version")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def expected_asset_names(tag: str) -> frozenset[str]:
    """Return the exact published asset set required for a release tag.

    v0.1.0 must contain exactly the four Unix archives plus SHA256SUMS,
    and v0.1.1 and later additionally require the Windows ZIP. Versions
    older than v0.1.0 have no defined contract and raise, so unknown
    historic tags fail instead of silently matching either shape.

    Raises:
        ReleaseContractError: when the tag is not canonical or predates
            the first released contract.
    """
    version = version_key(tag_version(tag))
    if version < FIRST_RELEASED_VERSION:
        raise ReleaseContractError(
            f"tag {tag!r} predates the first released contract v0.1.0; "
            "no asset contract is defined for it"
        )
    if version < WINDOWS_INTRODUCED_VERSION:
        return UNIX_ONLY_ASSET_NAMES
    return FULL_ASSET_NAMES


def expected_archive_names(tag: str) -> tuple[str, ...]:
    """Return the archive names (without the manifest) required for a tag.

    Raises:
        ReleaseContractError: via expected_asset_names for unsupported tags.
    """
    return tuple(sorted(expected_asset_names(tag) - {MANIFEST_NAME}))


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
    names: Iterable[str], expected: Iterable[str]
) -> list[str]:
    """Validate that asset names are exactly the expected set.

    Args:
        names: asset names as reported by a release or staging directory.
        expected: the required name set, spelled out by the caller from the
            tag-derived contract (four archives plus the manifest for
            v0.1.0, plus the Windows ZIP for v0.1.1 and later). Callers
            checking a pre-manifest staging directory pass the archive
            names only.

    Returns:
        A list of human-readable problems; empty when the set matches
        exactly (no duplicates, no missing names, no unexpected names).
    """
    required = frozenset(expected)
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


def parse_checksum_manifest(
    manifest_text: str, expected_archives: Iterable[str] = ARCHIVE_NAMES
) -> dict[str, str]:
    """Parse a SHA256SUMS manifest into name -> digest.

    Args:
        manifest_text: text of the manifest; one "<digest>  <name>" per line.
        expected_archives: the archive names the manifest must cover exactly,
            spelled out from the tag-derived contract (four for v0.1.0, five
            for v0.1.1 and later).

    Returns:
        Mapping from archive name to lowercase digest.

    Raises:
        ReleaseContractError: on blank-line-free malformed lines, duplicate
            entries, non-hex or wrong-length digests, names that are not the
            expected archives, or a wrong entry count.
    """
    expected = tuple(expected_archives)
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
    unexpected = sorted(set(entries) - set(expected))
    missing = sorted(set(expected) - set(entries))
    if unexpected:
        raise ReleaseContractError(f"manifest has unexpected entries: {unexpected}")
    if missing:
        raise ReleaseContractError(f"manifest is missing entries: {missing}")
    if len(entries) != len(expected):
        raise ReleaseContractError(
            f"manifest must contain exactly {len(expected)} entries"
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
class ZipMember:
    """One member of a packaged ZIP archive, reduced to contract facts."""

    name: str
    kind: str  # "file", "dir", "symlink", or "other"
    size: int


def _zip_member_kind(info: zipfile.ZipInfo) -> str:
    if info.is_dir() or info.external_attr & 0x10:
        return "dir"
    file_type = (info.external_attr >> 16) & _ZIP_FILE_TYPE_MASK
    if file_type == _ZIP_SYMLINK_FILE_TYPE:
        return "symlink"
    if file_type not in (0, _ZIP_REGULAR_FILE_TYPE):
        # Anything else encoded in the high bits (device, FIFO, socket) is
        # not a plain file and must never pass as the packaged binary.
        return "other"
    return "file"


def inspect_zip_archive(data: bytes) -> list[ZipMember]:
    """Read ZIP archive bytes and describe members without extracting.

    Raises:
        ReleaseContractError: when the bytes are not a readable ZIP archive.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return [
                ZipMember(
                    name=info.filename,
                    kind=_zip_member_kind(info),
                    size=info.file_size,
                )
                for info in archive.infolist()
            ]
    except (zipfile.BadZipFile, OSError, EOFError) as error:
        raise ReleaseContractError(f"unreadable archive: {error}") from error


def _read_zip_member_bounded(data: bytes, info: zipfile.ZipInfo) -> bytes:
    """Read and validate a member without trusting central size limits.

    Args:
        data: complete ZIP archive bytes.
        info: member metadata parsed from the central directory.

    Raises:
        ReleaseContractError: when the local header, compressed span, payload
            length, terminal block, CRC, or size bound is invalid.
    """
    header_offset = info.header_offset
    if header_offset < 0 or header_offset + 30 > len(data):
        raise ReleaseContractError(
            f"zip member {info.filename!r} has a short local header"
        )
    header = data[header_offset : header_offset + 30]
    if header[:4] != b"PK\x03\x04":
        raise ReleaseContractError(
            f"zip member {info.filename!r} has an invalid local header"
        )
    name_length = int.from_bytes(header[26:28], "little")
    local_name_bytes = data[header_offset + 30 : header_offset + 30 + name_length]
    try:
        local_name = local_name_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ReleaseContractError(
            f"local ZIP filename {local_name_bytes!r} is not valid UTF-8; "
            f"central-directory filename is {info.orig_filename!r}"
        ) from error
    if local_name_bytes != info.orig_filename.encode("utf-8"):
        raise ReleaseContractError(
            f"local ZIP filename {local_name!r} does not match central-directory "
            f"filename {info.orig_filename!r}"
        )
    extra_length = int.from_bytes(header[28:30], "little")
    data_offset = header_offset + 30 + name_length + extra_length
    data_end = data_offset + info.compress_size
    if data_offset > len(data) or data_end > len(data):
        raise ReleaseContractError(
            f"zip member {info.filename!r} has a short compressed span"
        )
    span = data[data_offset:data_end]

    if info.compress_type == zipfile.ZIP_STORED:
        payload = span
    else:
        decompressor = zlib.decompressobj(wbits=-15)
        chunks: list[bytes] = []
        total = 0
        for offset in range(0, len(span), 64 * 1024):
            pending = span[offset : offset + 64 * 1024]
            while pending:
                chunk = decompressor.decompress(
                    pending, max_length=ZIP_MEMBER_LIMIT_BYTES - total + 1
                )
                total += len(chunk)
                if total > ZIP_MEMBER_LIMIT_BYTES:
                    raise ReleaseContractError(
                        f"zip member {info.filename!r} expands beyond the "
                        f"{ZIP_MEMBER_LIMIT_BYTES}-byte bound"
                    )
                chunks.append(chunk)
                pending = decompressor.unconsumed_tail
        while not decompressor.eof:
            chunk = decompressor.decompress(
                b"", max_length=ZIP_MEMBER_LIMIT_BYTES - total + 1
            )
            if not chunk:
                break
            total += len(chunk)
            if total > ZIP_MEMBER_LIMIT_BYTES:
                raise ReleaseContractError(
                    f"zip member {info.filename!r} expands beyond the "
                    f"{ZIP_MEMBER_LIMIT_BYTES}-byte bound"
                )
            chunks.append(chunk)
        if not decompressor.eof:
            raise ReleaseContractError(
                f"zip member {info.filename!r} lacks a terminal block"
            )
        if decompressor.unused_data:
            raise ReleaseContractError(
                f"zip member {info.filename!r} has data after its deflate stream"
            )
        payload = b"".join(chunks)

    if len(payload) != info.file_size:
        raise ReleaseContractError(
            f"zip member {info.filename!r} size mismatch: declared {info.file_size}, "
            f"actual {len(payload)}"
        )
    if len(payload) > ZIP_MEMBER_LIMIT_BYTES:
        raise ReleaseContractError(
            f"zip member {info.filename!r} expands beyond the "
            f"{ZIP_MEMBER_LIMIT_BYTES}-byte bound"
        )
    if zlib.crc32(payload) & 0xFFFFFFFF != info.CRC:
        raise ReleaseContractError(f"zip member {info.filename!r} has a CRC mismatch")
    return payload


def validate_zip_archive(data: bytes) -> list[str]:
    """Validate that a ZIP archive holds exactly one root dattobcdr-mcp.exe.

    The Windows release contract is exactly one member named
    dattobcdr-mcp.exe at the archive root with nonempty readable bytes.
    Windows archives carry no Unix executable bit, so external attributes
    are accepted in any Windows-style form; directories, symlinks, special
    entries, extra members, encryption, and unsupported compression methods
    are all rejected. The member is read back in bounded chunks so declared
    and actual sizes and the stored CRC are validated, not just metadata.

    Args:
        data: full archive bytes.

    Returns:
        Problems; empty when the archive satisfies the contract.
    """
    problems: list[str] = []
    try:
        members = inspect_zip_archive(data)
    except ReleaseContractError as error:
        return [str(error)]
    if len(members) != 1:
        names = [member.name for member in members]
        problems.append(
            f"archive must contain exactly 1 member, found {len(members)}: {names}"
        )
        return problems
    member = members[0]
    if member.name != WINDOWS_BINARY_NAME:
        problems.append(
            f"archive member must be named {WINDOWS_BINARY_NAME!r} at the root, "
            f"found {member.name!r}"
        )
    if member.kind != "file":
        problems.append(f"archive member must be a regular file, found {member.kind}")
    if member.size <= 0:
        problems.append("archive member must not be empty")
    if member.size > ZIP_MEMBER_LIMIT_BYTES:
        problems.append(
            f"archive member declares {member.size} bytes, above the "
            f"{ZIP_MEMBER_LIMIT_BYTES}-byte bound"
        )
    if problems:
        return problems
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo(member.name)
            if info.flag_bits & 0x1:
                problems.append(f"zip member {member.name!r} is encrypted")
                return problems
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                problems.append(
                    f"zip member {member.name!r} uses unsupported compression "
                    f"method {info.compress_type}"
                )
                return problems
            _read_zip_member_bounded(data, info)
    except ReleaseContractError as error:
        problems.append(str(error))
    except (
        zipfile.BadZipFile,
        NotImplementedError,
        OSError,
        EOFError,
        zlib.error,
    ) as error:
        problems.append(f"unreadable archive: {error}")
    return problems


def build_zip_archive_bytes(payload: bytes) -> bytes:
    """Encode one Windows binary as the deterministic release ZIP archive.

    Args:
        payload: full contents of the dattobcdr-mcp.exe binary.

    Returns:
        ZIP bytes containing a single root member named dattobcdr-mcp.exe
        with the fixed legal DOS timestamp 1980-01-01 00:00:00 (the ZIP
        epoch; DOS timestamps only carry two-second granularity), pinned
        MS-DOS create_system, deflate compression, and pinned external
        attributes, so archive bytes depend only on the payload.

    Raises:
        ReleaseContractError: when the payload is empty.
    """
    if not payload:
        raise ReleaseContractError("refusing to package an empty binary")
    info = zipfile.ZipInfo(filename=WINDOWS_BINARY_NAME, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 0
    info.external_attr = (_ZIP_REGULAR_FILE_TYPE | 0o755) << 16 | 0x20
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(info, payload)
    return buffer.getvalue()


def validate_release_archive(name: str, data: bytes) -> list[str]:
    """Validate one release archive against its known format contract.

    Dispatch is by the expected archive name, never by an attacker-supplied
    suffix: the four Unix archives are gzip tars, the Windows archive is a
    ZIP, and any other name is rejected outright.
    """
    if name == WINDOWS_ARCHIVE_NAME:
        return validate_zip_archive(data)
    if name in ARCHIVE_NAMES:
        return validate_archive(data)
    return [f"unknown release archive name {name!r}"]


def archive_contract_for_target(target: str) -> tuple[str, str]:
    """Return (archive_name, format) for a known release target.

    Raises:
        ReleaseContractError: when the target is not part of the release
            contract, so packaging never guesses a format from a suffix.
    """
    if target == WINDOWS_TARGET:
        return (WINDOWS_ARCHIVE_NAME, "zip")
    if target in TARGETS:
        return (f"{PACKAGE_NAME}-{target}.tar.gz", "tar.gz")
    raise ReleaseContractError(
        f"target {target!r} is not part of the release contract; expected "
        f"one of {(*TARGETS, WINDOWS_TARGET)}"
    )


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
    if version_key(version) >= WINDOWS_INTRODUCED_VERSION:
        lines.extend(
            [
                "",
                f"`{WINDOWS_ARCHIVE_NAME}` contains `{WINDOWS_BINARY_NAME}` for",
                f"`{WINDOWS_TARGET}`.",
            ]
        )
        lines.extend(
            [
                "",
                "Verify downloads against the `SHA256SUMS` manifest. Unix archives",
                "are unpackaged with `tar -xzf`; the Windows archive is unpackaged",
                "with `Expand-Archive` or `unzip`. The binary reads Datto BCDR API",
                "credentials from `DATTO_BCDR_API_USERNAME` and",
                "`DATTO_BCDR_API_PASSWORD` in its environment.",
            ]
        )
    else:
        # v0.1.0 body text is frozen to match the already-published release.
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
