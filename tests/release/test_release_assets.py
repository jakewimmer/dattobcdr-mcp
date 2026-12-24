"""Release asset contract tests: names, manifest, archives, packaging."""

from __future__ import annotations

import io
import tarfile
import unittest

import _support  # noqa: F401
import fakes  # noqa: E402

from release_core import (  # noqa: E402
    ARCHIVE_NAMES,
    MANIFEST_NAME,
    ReleaseContractError,
    build_archive_bytes,
    check_asset_name_set,
    inspect_archive,
    parse_checksum_manifest,
    release_asset_names,
    release_body,
    tag_matches_package_version,
    validate_archive,
    validate_checksums,
    verify_asset_payloads,
)

DIGEST = "a" * 64


def valid_manifest_text() -> str:
    return "\n".join(f"{DIGEST[:4]}{i:060x}  {name}" for i, name in enumerate(ARCHIVE_NAMES)) + "\n"


class CheckAssetNameSetTests(unittest.TestCase):
    def test_exact_set_has_no_problems(self):
        self.assertEqual(check_asset_name_set([*ARCHIVE_NAMES, MANIFEST_NAME]), [])

    def test_duplicate_name_is_a_problem(self):
        names = [*ARCHIVE_NAMES, MANIFEST_NAME, ARCHIVE_NAMES[0]]
        problems = check_asset_name_set(names)
        self.assertEqual(len(problems), 1)
        self.assertIn("duplicate", problems[0])

    def test_missing_name_is_a_problem(self):
        problems = check_asset_name_set(list(ARCHIVE_NAMES))
        self.assertTrue(any("missing" in problem for problem in problems))

    def test_extra_name_is_a_problem(self):
        problems = check_asset_name_set([*ARCHIVE_NAMES, MANIFEST_NAME, "extra.tar.gz"])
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
