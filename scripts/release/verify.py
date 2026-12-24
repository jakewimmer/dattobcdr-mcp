#!/usr/bin/env python3
# pattern: Imperative Shell
"""Independently verify the published release: metadata, tag binding, bytes.

Re-fetches the release from the GitHub API, requires it to be published and
non-prerelease with exactly the expected assets, re-resolves the tag to its
commit, and downloads every asset to re-check the manifest, checksums, and
archive structure against release_core.

Usage:

    python3 scripts/release/verify.py \
        --repository jakewimmer/dattobcdr-mcp --tag v0.1.0 --sha <commit>
"""

from __future__ import annotations

import argparse
import sys

from github_transport import GitHubApiError, GitHubTransport
from release_core import (
    MANIFEST_NAME,
    ReleaseContractError,
    check_asset_name_set,
    expected_archive_names,
    expected_asset_names,
    is_canonical_tag,
    parse_checksum_manifest,
    release_asset_names,
    release_metadata_problems,
    validate_release_archive,
    verify_asset_payloads,
)


class VerifyError(RuntimeError):
    """Raised when published-release verification fails."""


def resolve_tag_sha(transport: GitHubTransport, repository: str, tag: str) -> str:
    """Resolve a tag to its commit SHA through the GitHub API.

    Annotated tags are peeled one extra hop via the git tags endpoint.

    Raises:
        VerifyError: when the ref is missing or has an unexpected shape.
    """
    status, ref = transport.request_json("GET", f"/repos/{repository}/git/ref/tags/{tag}")
    if status != 200 or not isinstance(ref, dict):
        raise VerifyError(f"tag {tag!r} lookup failed with HTTP {status}")
    obj = ref.get("object")
    if not isinstance(obj, dict) or not isinstance(obj.get("sha"), str):
        raise VerifyError(f"tag {tag!r} ref response has an unexpected shape")
    if obj.get("type") == "commit":
        return obj["sha"]
    status, tag_object = transport.request_json(
        "GET", f"/repos/{repository}/git/tags/{obj['sha']}"
    )
    if status != 200 or not isinstance(tag_object, dict):
        raise VerifyError(f"annotated tag {tag!r} lookup failed with HTTP {status}")
    peeled = tag_object.get("object")
    if not isinstance(peeled, dict) or peeled.get("type") != "commit":
        raise VerifyError(f"annotated tag {tag!r} does not point at a commit")
    return peeled["sha"]


def verify_published_release(
    transport: GitHubTransport, repository: str, tag: str, expected_sha: str
) -> None:
    """Run every published-release verification check.

    Raises:
        VerifyError: on any metadata, binding, asset, checksum, or archive
            problem; the release stays untouched.
    """
    status, release = transport.request_json(
        "GET", f"/repos/{repository}/releases/tags/{tag}"
    )
    if status == 404:
        raise VerifyError(f"no published release exists for {tag!r}")
    if status != 200 or not isinstance(release, dict):
        raise VerifyError(f"release lookup failed with HTTP {status}")
    problems = release_metadata_problems(release, tag)
    names = release_asset_names(release)
    problems.extend(check_asset_name_set(names, expected_asset_names(tag)))
    if problems:
        raise VerifyError("; ".join(problems))

    peeled = resolve_tag_sha(transport, repository, tag)
    if peeled != expected_sha:
        raise VerifyError(
            f"tag {tag!r} resolves to commit {peeled}, expected {expected_sha}"
        )

    urls = {asset["name"]: asset["url"] for asset in release.get("assets", [])}
    payloads = {name: transport.download(urls[name]) for name in names}
    manifest = parse_checksum_manifest(
        payloads[MANIFEST_NAME].decode("ascii"), expected_archive_names(tag)
    )
    problems = verify_asset_payloads(manifest, payloads)
    for name in sorted(expected_asset_names(tag) - {MANIFEST_NAME}):
        problems.extend(validate_release_archive(name, payloads[name]))
    if problems:
        raise VerifyError("; ".join(problems))
    print(f"verified published release {tag!r} at {expected_sha} with {len(names)} assets")


def main() -> int:
    """Verify the published release end to end."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True, help="owner/name repository")
    parser.add_argument("--tag", required=True, help="release tag (vX.Y.Z)")
    parser.add_argument("--sha", required=True, help="commit SHA the release must bind")
    args = parser.parse_args()

    try:
        if not is_canonical_tag(args.tag):
            raise VerifyError(f"tag {args.tag!r} is not a canonical vX.Y.Z release tag")
        transport = GitHubTransport.from_environment()
        verify_published_release(transport, args.repository, args.tag, args.sha)
        return 0
    except (VerifyError, GitHubApiError, ReleaseContractError, OSError) as error:
        print(f"release verification failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
