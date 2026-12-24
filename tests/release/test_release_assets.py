"""Release asset contract tests: names, manifest, archives, packaging."""

from __future__ import annotations

import io
import tarfile
import unittest
import zlib
import zipfile

import _support  # noqa: F401
import fakes  # noqa: E402

from release_core import (  # noqa: E402
    ARCHIVE_NAMES,
    MANIFEST_NAME,
    WINDOWS_ARCHIVE_NAME,
    WINDOWS_BINARY_NAME,
    ReleaseContractError,
    archive_contract_for_target,
    build_archive_bytes,
    build_zip_archive_bytes,
    check_asset_name_set,
    expected_asset_names,
    inspect_archive,
    inspect_zip_archive,
    parse_checksum_manifest,
    release_asset_names,
    release_body,
    tag_matches_package_version,
    validate_archive,
    validate_checksums,
    validate_release_archive,
    validate_zip_archive,
    verify_asset_payloads,
)
import release_core  # noqa: E402  (module-level constants for bounds)

DIGEST = "a" * 64


def valid_manifest_text() -> str:
    return "\n".join(f"{DIGEST[:4]}{i:060x}  {name}" for i, name in enumerate(ARCHIVE_NAMES)) + "\n"


class CheckAssetNameSetTests(unittest.TestCase):
    def test_exact_set_has_no_problems(self):
        self.assertEqual(
            check_asset_name_set([*ARCHIVE_NAMES, MANIFEST_NAME], [*ARCHIVE_NAMES, MANIFEST_NAME]),
            [],
        )

    def test_duplicate_name_is_a_problem(self):
        names = [*ARCHIVE_NAMES, MANIFEST_NAME, ARCHIVE_NAMES[0]]
        problems = check_asset_name_set(names, [*ARCHIVE_NAMES, MANIFEST_NAME])
        self.assertEqual(len(problems), 1)
        self.assertIn("duplicate", problems[0])

    def test_missing_name_is_a_problem(self):
        problems = check_asset_name_set(list(ARCHIVE_NAMES), [*ARCHIVE_NAMES, MANIFEST_NAME])
        self.assertTrue(any("missing" in problem for problem in problems))

    def test_extra_name_is_a_problem(self):
        names = [*ARCHIVE_NAMES, MANIFEST_NAME, "extra.tar.gz"]
        problems = check_asset_name_set(names, [*ARCHIVE_NAMES, MANIFEST_NAME])
        self.assertTrue(any("unexpected" in problem for problem in problems))


class ParseChecksumManifestTests(unittest.TestCase):
    def test_valid_manifest_round_trips(self):
        manifest = parse_checksum_manifest(valid_manifest_text())
        self.assertEqual(set(manifest), set(ARCHIVE_NAMES))

    def test_malformed_line_is_rejected(self):
        with self.assertRaises(ReleaseContractError):
            parse_checksum_manifest("nothex  name.tar.gz\n")

    def test_duplicate_entry_is_rejected(self):
        text = f"{DIGEST}  {ARCHIVE_NAMES[0]}\n{DIGEST}  {ARCHIVE_NAMES[0]}\n"
        with self.assertRaises(ReleaseContractError):
            parse_checksum_manifest(text)

    def test_wrong_digest_length_is_rejected(self):
        with self.assertRaises(ReleaseContractError):
            parse_checksum_manifest(f"abcd  {ARCHIVE_NAMES[0]}\n")

    def test_missing_entry_is_rejected(self):
        partial = "\n".join(f"{DIGEST}  {name}" for name in ARCHIVE_NAMES[:3]) + "\n"
        with self.assertRaises(ReleaseContractError):
            parse_checksum_manifest(partial)

    def test_unexpected_entry_is_rejected(self):
        text = valid_manifest_text() + f"{DIGEST}  rogue.tar.gz\n"
        with self.assertRaises(ReleaseContractError):
            parse_checksum_manifest(text)


class ValidateChecksumsTests(unittest.TestCase):
    def test_matching_payloads_pass(self):
        payloads = fakes.staged_assets()
        manifest = parse_checksum_manifest(payloads[MANIFEST_NAME].decode("ascii"))
        self.assertEqual(verify_asset_payloads(manifest, payloads), [])

    def test_digest_mismatch_is_reported(self):
        payloads = fakes.staged_assets()
        tampered = dict(payloads)
        tampered[ARCHIVE_NAMES[0]] = b"tampered"
        manifest = parse_checksum_manifest(payloads[MANIFEST_NAME].decode("ascii"))
        problems = verify_asset_payloads(manifest, tampered)
        self.assertEqual(len(problems), 1)
        self.assertIn("checksum mismatch", problems[0])

    def test_missing_payload_is_reported(self):
        manifest = {ARCHIVE_NAMES[0]: DIGEST}
        problems = validate_checksums(manifest, {})
        self.assertTrue(any("no bytes" in problem for problem in problems))


def tar_with_members(members: list[tarfile.TarInfo], payload: bytes = b"x") -> bytes:
    buffer = io.BytesIO()
    with gzip_wrapper(buffer) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as archive:
            for member in members:
                if member.isreg():
                    member.size = len(payload)
                    archive.addfile(member, io.BytesIO(payload))
                else:
                    archive.addfile(member)
    return buffer.getvalue()


def gzip_wrapper(buffer: io.BytesIO):
    import gzip

    return gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0)


class ValidateArchiveTests(unittest.TestCase):
    def test_valid_archive_passes(self):
        self.assertEqual(validate_archive(build_archive_bytes(b"binary")), [])

    def test_wrong_member_name_is_rejected(self):
        member = tarfile.TarInfo(name="evil")
        member.mode = 0o755
        problems = validate_archive(tar_with_members([member]))
        self.assertTrue(any("dattobcdr-mcp" in problem for problem in problems))

    def test_non_executable_member_is_rejected(self):
        member = tarfile.TarInfo(name="dattobcdr-mcp")
        member.mode = 0o644
        problems = validate_archive(tar_with_members([member]))
        self.assertTrue(any("executable" in problem for problem in problems))

    def test_directory_member_is_rejected(self):
        member = tarfile.TarInfo(name="dattobcdr-mcp")
        member.type = tarfile.DIRTYPE
        problems = validate_archive(tar_with_members([member]))
        self.assertTrue(any("regular file" in problem for problem in problems))

    def test_symlink_member_is_rejected(self):
        member = tarfile.TarInfo(name="dattobcdr-mcp")
        member.type = tarfile.SYMTYPE
        member.linkname = "/etc/passwd"
        problems = validate_archive(tar_with_members([member]))
        self.assertTrue(any("symlink" in problem for problem in problems))

    def test_hardlink_member_is_rejected(self):
        member = tarfile.TarInfo(name="dattobcdr-mcp")
        member.type = tarfile.LNKTYPE
        member.linkname = "elsewhere"
        problems = validate_archive(tar_with_members([member]))
        self.assertTrue(any("hardlink" in problem for problem in problems))

    def test_traversal_style_name_is_rejected(self):
        member = tarfile.TarInfo(name="../dattobcdr-mcp")
        member.mode = 0o755
        problems = validate_archive(tar_with_members([member]))
        self.assertTrue(problems)

    def test_extra_members_are_rejected(self):
        good = tarfile.TarInfo(name="dattobcdr-mcp")
        good.mode = 0o755
        extra = tarfile.TarInfo(name="README")
        problems = validate_archive(tar_with_members([good, extra]))
        self.assertTrue(any("exactly 1 member" in problem for problem in problems))

    def test_garbage_bytes_are_rejected(self):
        problems = validate_archive(b"not a tar at all")
        self.assertEqual(len(problems), 1)
        self.assertIn("unreadable archive", problems[0])

    def test_inspect_reports_members(self):
        members = inspect_archive(build_archive_bytes(b"binary"))
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0].name, "dattobcdr-mcp")
        self.assertEqual(members[0].kind, "file")
        self.assertTrue(members[0].executable)


class BuildArchiveBytesTests(unittest.TestCase):
    def test_deterministic_for_same_payload(self):
        first = build_archive_bytes(b"binary")
        second = build_archive_bytes(b"binary")
        self.assertEqual(first, second)

    def test_empty_payload_is_rejected(self):
        with self.assertRaises(ReleaseContractError):
            build_archive_bytes(b"")


def zip_bytes(entries: list[tuple[zipfile.ZipInfo, bytes]]) -> bytes:
    """Encode ZipInfo/payload pairs into raw archive bytes."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for info, payload in entries:
            archive.writestr(info, payload)
    return buffer.getvalue()


def exe_info(
    name: str = WINDOWS_BINARY_NAME,
    external_attr: int | None = None,
    compress_type: int = zipfile.ZIP_DEFLATED,
    create_system: int = 0,
) -> zipfile.ZipInfo:
    """Build a member header for the packaged binary."""
    info = zipfile.ZipInfo(filename=name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = compress_type
    info.create_system = create_system
    if external_attr is None:
        external_attr = (0o100000 | 0o755) << 16 | 0x20
    info.external_attr = external_attr
    return info


def corrupt_first_member_data(archive: bytes) -> bytes:
    """Flip one byte inside the first member's compressed data region."""
    name_length = int.from_bytes(archive[26:28], "little")
    extra_length = int.from_bytes(archive[28:30], "little")
    data_offset = 30 + name_length + extra_length
    corrupted = bytearray(archive)
    corrupted[data_offset + 2] ^= 0xFF
    return bytes(corrupted)


def corrupt_central_crc(archive: bytes) -> bytes:
    """Flip one bit of the central-directory CRC field of the first member."""
    central = archive.find(b"PK\x01\x02")
    corrupted = bytearray(archive)
    corrupted[central + 16] ^= 0x01
    return bytes(corrupted)


def patch_central_uncompressed_size(archive: bytes, size: int) -> bytes:
    """Rewrite the central-directory uncompressed size of the first member."""
    central = archive.find(b"PK\x01\x02")
    corrupted = bytearray(archive)
    corrupted[central + 24 : central + 28] = size.to_bytes(4, "little")
    return bytes(corrupted)


def patch_central_crc(archive: bytes, crc: int) -> bytes:
    """Rewrite the central-directory CRC of the first member."""
    central = archive.find(b"PK\x01\x02")
    corrupted = bytearray(archive)
    corrupted[central + 16 : central + 20] = crc.to_bytes(4, "little")
    return bytes(corrupted)


def patch_local_filename(archive: bytes, name: str | bytes) -> bytes:
    """Replace only the first member's local-header filename bytes."""
    local_name_length = int.from_bytes(archive[26:28], "little")
    encoded_name = name.encode("utf-8") if isinstance(name, str) else name
    if len(encoded_name) != local_name_length:
        raise ValueError("replacement local filename must keep the original byte length")
    patched = bytearray(archive)
    patched[30 : 30 + local_name_length] = encoded_name
    return bytes(patched)


def patch_central_compressed_size(archive: bytes, size: int) -> bytes:
    """Rewrite the central-directory compressed size of the first member."""
    central = archive.find(b"PK\x01\x02")
    corrupted = bytearray(archive)
    corrupted[central + 20 : central + 24] = size.to_bytes(4, "little")
    return bytes(corrupted)


def patch_central_encrypted_flag(archive: bytes) -> bytes:
    """Set the encryption bit in the central-directory flags of the first member."""
    central = archive.find(b"PK\x01\x02")
    corrupted = bytearray(archive)
    corrupted[central + 8] |= 0x01
    return bytes(corrupted)


class VersionedAssetContractTests(unittest.TestCase):
    """versioned_asset_contract_cases: per-tag exact asset contracts."""

    # Independently spelled out; not generated from production constants.
    V010_ASSETS = frozenset(
        {
            "dattobcdr-mcp-aarch64-apple-darwin.tar.gz",
            "dattobcdr-mcp-aarch64-unknown-linux-gnu.tar.gz",
            "dattobcdr-mcp-x86_64-apple-darwin.tar.gz",
            "dattobcdr-mcp-x86_64-unknown-linux-gnu.tar.gz",
            "SHA256SUMS",
        }
    )
    V011_ASSETS = V010_ASSETS | {"dattobcdr-mcp-x86_64-pc-windows-msvc.zip"}

    def test_v010_is_exactly_four_archives_plus_manifest(self):
        self.assertEqual(frozenset(expected_asset_names("v0.1.0")), self.V010_ASSETS)

    def test_v011_adds_exactly_the_windows_zip(self):
        self.assertEqual(frozenset(expected_asset_names("v0.1.1")), self.V011_ASSETS)

    def test_later_versions_keep_the_full_contract(self):
        for tag in ("v0.2.0", "v1.0.0", "v10.20.30"):
            with self.subTest(tag=tag):
                self.assertEqual(frozenset(expected_asset_names(tag)), self.V011_ASSETS)

    def test_pre_v010_versions_have_no_contract(self):
        for tag in ("v0.0.9", "v0.0.1"):
            with self.subTest(tag=tag):
                with self.assertRaises(ReleaseContractError):
                    expected_asset_names(tag)

    def test_invalid_tags_are_rejected(self):
        for tag in ("v0.1", "0.1.0", "v0.1.0-rc1", "release-branch"):
            with self.subTest(tag=tag):
                with self.assertRaises(ReleaseContractError):
                    expected_asset_names(tag)

    def test_missing_windows_in_v011_is_a_problem(self):
        problems = check_asset_name_set(sorted(self.V010_ASSETS), sorted(self.V011_ASSETS))
        self.assertTrue(
            any("dattobcdr-mcp-x86_64-pc-windows-msvc.zip" in p for p in problems)
        )

    def test_unexpected_windows_in_v010_is_a_problem(self):
        problems = check_asset_name_set(sorted(self.V011_ASSETS), sorted(self.V010_ASSETS))
        self.assertTrue(
            any("dattobcdr-mcp-x86_64-pc-windows-msvc.zip" in p for p in problems)
        )

    def test_duplicate_windows_in_v011_is_a_problem(self):
        names = sorted(self.V011_ASSETS)
        names.append("dattobcdr-mcp-x86_64-pc-windows-msvc.zip")
        problems = check_asset_name_set(names, sorted(self.V011_ASSETS))
        self.assertTrue(any("duplicate" in p for p in problems))


class ZipArchiveValidationTests(unittest.TestCase):
    """zip_archive_cases: the strict Windows ZIP contract."""

    PAYLOAD = b"windows-binary-payload" * 8

    def assert_rejected(self, archive: bytes, phrase: str):
        problems = validate_zip_archive(archive)
        self.assertTrue(any(phrase in problem for problem in problems), problems)

    def test_producer_archive_is_valid(self):
        self.assertEqual(validate_zip_archive(build_zip_archive_bytes(self.PAYLOAD)), [])

    def test_local_filename_mismatch_is_rejected_with_both_names(self):
        archive = patch_local_filename(
            build_zip_archive_bytes(self.PAYLOAD), "dattobcdr-mcp.exf"
        )
        problems = validate_zip_archive(archive)
        self.assertTrue(
            any("dattobcdr-mcp.exf" in problem and "dattobcdr-mcp.exe" in problem
                for problem in problems),
            problems,
        )

    def test_undecodable_local_filename_is_rejected(self):
        archive = patch_local_filename(
            build_zip_archive_bytes(self.PAYLOAD), bytes([0xFF]) * len(WINDOWS_BINARY_NAME)
        )
        problems = validate_zip_archive(archive)
        self.assertTrue(
            any(
                "not valid UTF-8" in problem and WINDOWS_BINARY_NAME in problem
                for problem in problems
            ),
            problems,
        )

    def test_windows_dos_only_attributes_are_accepted(self):
        archive = zip_bytes([(exe_info(external_attr=0x20), self.PAYLOAD)])
        self.assertEqual(validate_zip_archive(archive), [])

    def test_unix_style_regular_file_attributes_are_accepted(self):
        archive = zip_bytes([(exe_info(create_system=3), self.PAYLOAD)])
        self.assertEqual(validate_zip_archive(archive), [])

    def test_dos_directory_attribute_on_root_executable_is_rejected(self):
        archive = zip_bytes([(exe_info(external_attr=0x10), self.PAYLOAD)])
        self.assert_rejected(archive, "regular file")

    def test_stored_compression_is_accepted(self):
        archive = zip_bytes(
            [(exe_info(compress_type=zipfile.ZIP_STORED), self.PAYLOAD)]
        )
        self.assertEqual(validate_zip_archive(archive), [])

    def test_wrong_member_name_is_rejected(self):
        self.assert_rejected(
            zip_bytes([(exe_info(name="evil.exe"), self.PAYLOAD)]), "dattobcdr-mcp.exe"
        )

    def test_nested_member_is_rejected(self):
        self.assert_rejected(
            zip_bytes([(exe_info(name=f"dir/{WINDOWS_BINARY_NAME}"), self.PAYLOAD)]),
            "dattobcdr-mcp.exe",
        )

    def test_traversal_name_is_rejected(self):
        self.assert_rejected(
            zip_bytes([(exe_info(name=f"../{WINDOWS_BINARY_NAME}"), self.PAYLOAD)]),
            "dattobcdr-mcp.exe",
        )

    def test_backslash_name_is_rejected(self):
        self.assert_rejected(
            zip_bytes([(exe_info(name=f"dir\\{WINDOWS_BINARY_NAME}"), self.PAYLOAD)]),
            "dattobcdr-mcp.exe",
        )

    def test_duplicate_members_are_rejected(self):
        archive = zip_bytes(
            [
                (exe_info(), self.PAYLOAD),
                (exe_info(), self.PAYLOAD),
            ]
        )
        self.assert_rejected(archive, "exactly 1 member")

    def test_extra_member_is_rejected(self):
        archive = zip_bytes(
            [
                (exe_info(), self.PAYLOAD),
                (exe_info(name="README.txt"), b"notes"),
            ]
        )
        self.assert_rejected(archive, "exactly 1 member")

    def test_directory_entry_is_rejected(self):
        self.assert_rejected(
            zip_bytes([(exe_info(name=f"{WINDOWS_BINARY_NAME}/"), b"")]),
            "regular file",
        )

    def test_symlink_entry_is_rejected(self):
        info = exe_info(external_attr=(0o120000 | 0o777) << 16, create_system=3)
        self.assert_rejected(zip_bytes([(info, self.PAYLOAD)]), "symlink")

    def test_special_file_entry_is_rejected(self):
        info = exe_info(external_attr=(0o020000 | 0o666) << 16, create_system=3)
        self.assert_rejected(zip_bytes([(info, self.PAYLOAD)]), "regular file")

    def test_empty_member_is_rejected(self):
        self.assert_rejected(zip_bytes([(exe_info(), b"")]), "must not be empty")

    def test_encrypted_member_is_rejected(self):
        # zipfile refuses to write encrypted members, so the flag is patched
        # into the central directory after a clean write.
        archive = patch_central_encrypted_flag(build_zip_archive_bytes(self.PAYLOAD))
        self.assert_rejected(archive, "encrypted")

    def test_unsupported_compression_is_rejected(self):
        archive = zip_bytes(
            [(exe_info(compress_type=zipfile.ZIP_BZIP2), self.PAYLOAD)]
        )
        self.assert_rejected(archive, "unsupported compression")

    def test_garbage_bytes_are_rejected(self):
        self.assert_rejected(b"PK\x03\x04 not really a zip", "unreadable archive")

    def test_truncated_archive_is_rejected(self):
        archive = build_zip_archive_bytes(self.PAYLOAD)
        self.assert_rejected(archive[:-12], "unreadable archive")

    def test_corrupt_member_data_is_rejected(self):
        archive = corrupt_first_member_data(build_zip_archive_bytes(self.PAYLOAD))
        self.assert_rejected(archive, "CRC mismatch")

    def test_central_crc_mismatch_is_rejected(self):
        archive = corrupt_central_crc(build_zip_archive_bytes(self.PAYLOAD))
        self.assert_rejected(archive, "CRC mismatch")

    def test_understated_size_with_matching_prefix_crc_is_rejected(self):
        archive = build_zip_archive_bytes(self.PAYLOAD)
        prefix_size = len(self.PAYLOAD) - 1
        archive = patch_central_uncompressed_size(archive, prefix_size)
        archive = patch_central_crc(archive, zlib.crc32(self.PAYLOAD[:prefix_size]))
        self.assert_rejected(archive, "size mismatch")

    def test_overstated_size_under_the_bound_is_rejected(self):
        archive = patch_central_uncompressed_size(
            build_zip_archive_bytes(self.PAYLOAD), len(self.PAYLOAD) + 1
        )
        self.assert_rejected(archive, "size mismatch")

    def test_compressed_span_missing_terminal_block_is_rejected(self):
        archive = build_zip_archive_bytes(self.PAYLOAD)
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            info = bundle.getinfo(WINDOWS_BINARY_NAME)
        archive = patch_central_compressed_size(archive, info.compress_size - 1)
        self.assert_rejected(archive, "terminal block")

    def test_declared_size_over_the_bound_is_rejected(self):
        # The declared size lives in the central directory; patch it to lie
        # above the member bound while the actual member stays small.
        archive = patch_central_uncompressed_size(
            build_zip_archive_bytes(self.PAYLOAD),
            release_core.ZIP_MEMBER_LIMIT_BYTES + 1,
        )
        self.assert_rejected(archive, "above the")

    def test_bounded_read_refuses_decompression_over_the_cap(self):
        oversized = b"\0" * (release_core.ZIP_MEMBER_LIMIT_BYTES + 1)
        archive = build_zip_archive_bytes(oversized)
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            info = bundle.getinfo(WINDOWS_BINARY_NAME)
            with self.assertRaises(ReleaseContractError):
                release_core._read_zip_member_bounded(archive, info)

    def test_inspect_reports_members(self):
        members = inspect_zip_archive(build_zip_archive_bytes(self.PAYLOAD))
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0].name, WINDOWS_BINARY_NAME)
        self.assertEqual(members[0].kind, "file")
        self.assertEqual(members[0].size, len(self.PAYLOAD))


class PackageRoundTripTests(unittest.TestCase):
    """package_roundtrip: packaging preserves bytes and is deterministic."""

    def test_zip_round_trip_preserves_bytes(self):
        payload = b"\x00\x01binary-bytes\xff" * 100
        archive = build_zip_archive_bytes(payload)
        self.assertEqual(validate_zip_archive(archive), [])
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            self.assertEqual(bundle.read(WINDOWS_BINARY_NAME), payload)

    def test_zip_is_deterministic(self):
        payload = b"round-trip-payload"
        self.assertEqual(build_zip_archive_bytes(payload), build_zip_archive_bytes(payload))

    def test_tar_round_trip_still_preserves_bytes(self):
        payload = b"unix-binary-bytes"
        archive = build_archive_bytes(payload)
        self.assertEqual(validate_archive(archive), [])
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as bundle:
            member = bundle.getmember("dattobcdr-mcp")
            self.assertEqual(bundle.extractfile(member).read(), payload)


class ArchiveDispatchTests(unittest.TestCase):
    """Format dispatch by known target/archive contract, never by suffix."""

    def test_windows_name_dispatches_to_the_zip_validator(self):
        payload = b"windows-binary"
        self.assertEqual(
            validate_release_archive(WINDOWS_ARCHIVE_NAME, build_zip_archive_bytes(payload)),
            [],
        )

    def test_unix_name_dispatches_to_the_tar_validator(self):
        self.assertEqual(
            validate_release_archive(ARCHIVE_NAMES[0], build_archive_bytes(b"unix")),
            [],
        )

    def test_zip_bytes_under_a_unix_name_are_rejected(self):
        problems = validate_release_archive(
            ARCHIVE_NAMES[0], build_zip_archive_bytes(b"payload")
        )
        self.assertTrue(any("unreadable archive" in problem for problem in problems))

    def test_tar_bytes_under_the_windows_name_are_rejected(self):
        problems = validate_release_archive(WINDOWS_ARCHIVE_NAME, build_archive_bytes(b"unix"))
        self.assertTrue(any("unreadable archive" in problem for problem in problems))

    def test_unknown_names_are_rejected(self):
        problems = validate_release_archive("rogue.tar.gz", b"anything")
        self.assertTrue(any("unknown release archive name" in problem for problem in problems))

    def test_target_contract_maps_known_targets(self):
        self.assertEqual(
            archive_contract_for_target("x86_64-pc-windows-msvc"),
            ("dattobcdr-mcp-x86_64-pc-windows-msvc.zip", "zip"),
        )
        self.assertEqual(
            archive_contract_for_target("aarch64-apple-darwin"),
            ("dattobcdr-mcp-aarch64-apple-darwin.tar.gz", "tar.gz"),
        )

    def test_unknown_target_is_rejected(self):
        with self.assertRaises(ReleaseContractError):
            archive_contract_for_target("wasm32-unknown-unknown")


class ReleaseObjectHelpersTests(unittest.TestCase):
    def test_release_asset_names_extraction(self):
        release = {"assets": [{"name": "a"}, {"name": "b"}]}
        self.assertEqual(release_asset_names(release), ["a", "b"])

    def test_release_without_assets_is_rejected(self):
        with self.assertRaises(ReleaseContractError):
            release_asset_names({})

    def test_release_asset_entry_without_name_is_rejected(self):
        with self.assertRaises(ReleaseContractError):
            release_asset_names({"assets": [{}]})


class TagVersionBindingTests(unittest.TestCase):
    def test_matching_tag_and_version(self):
        self.assertTrue(tag_matches_package_version("v0.1.0", "0.1.0"))

    def test_mismatched_version(self):
        self.assertFalse(tag_matches_package_version("v0.2.0", "0.1.0"))

    def test_missing_version_never_matches(self):
        self.assertFalse(tag_matches_package_version("v0.1.0", None))

    def test_release_body_lists_all_targets(self):
        body = release_body("v0.1.0")
        for target in ARCHIVE_NAMES:
            self.assertIn(target.removesuffix(".tar.gz").removeprefix("dattobcdr-mcp-"), body)
        self.assertIn("0.1.0", body)


if __name__ == "__main__":
    unittest.main()
