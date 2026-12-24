#!/usr/bin/env python3
# pattern: Imperative Shell
"""Create or resume the release draft, upload verified assets, and publish.

Staged bytes are the only source of truth: the publisher never rebuilds,
never deletes or overwrites an existing asset, and fails closed on any
divergence. Re-running against an already-published identical release is a
verify-only no-op, so publication and notification retries are idempotent.

Usage:

    python3 scripts/release/publish.py \
        --repository jakewimmer/dattobcdr-mcp --tag v0.1.0 \
        --sha <commit> --staging staging/
"""

from __future__ import annotations

import argparse
import sys
import urllib.parse
from pathlib import Path

from github_transport import GitHubApiError, GitHubTransport
from release_core import (
    MANIFEST_NAME,
    PACKAGE_NAME,
    ReleaseContractError,
    check_asset_name_set,
    divergent_assets,
    expected_archive_names,
    expected_asset_names,
    extra_assets,
    missing_assets,
    parse_checksum_manifest,
    release_asset_names,
    release_body,
    release_metadata_problems,
    tag_version,
    validate_release_archive,
    verify_asset_payloads,
)


class PublishError(RuntimeError):
    """Raised when publication cannot proceed safely."""


def load_staging(staging_dir: Path, tag: str) -> dict[str, bytes]:
    """Load and fully validate the staged release assets from disk.

    The expected asset set comes from the tag's contract: four Unix
    archives plus the manifest for v0.1.0, plus the Windows ZIP for v0.1.1
    and later.

    Raises:
        PublishError: when the staging directory does not hold exactly the
            expected assets, or any staged bytes fail validation. The
            message directs the operator to the original artifacts instead
            of rebuilding, because a rebuild can diverge silently.
        ReleaseContractError: when the tag has no defined asset contract.
        OSError: when files cannot be read.
    """
    expected = expected_asset_names(tag)
    names = [
        entry.name
        for entry in sorted(staging_dir.iterdir())
        if entry.is_file() and not entry.name.startswith(".")
    ]
    problems = check_asset_name_set(names, expected)
    if problems:
        raise PublishError(
            "staging artifacts are incomplete or unexpected (do not rebuild; "
            "re-run with the original build artifacts): " + "; ".join(problems)
        )
    payloads = {name: (staging_dir / name).read_bytes() for name in names}
    manifest = parse_checksum_manifest(
        payloads[MANIFEST_NAME].decode("ascii"), expected_archive_names(tag)
    )
    problems = verify_asset_payloads(manifest, payloads)
    if problems:
        raise PublishError(
            "staged artifacts fail checksum validation: " + "; ".join(problems)
        )
    for name in sorted(expected - {MANIFEST_NAME}):
        problems = validate_release_archive(name, payloads[name])
        if problems:
            raise PublishError(f"staged archive {name!r} is invalid: " + "; ".join(problems))
    return payloads


def fetch_release(
    transport: GitHubTransport, repository: str, tag: str
) -> dict | None:
    """Look up a release by tag; None means none exists yet."""
    status, release = transport.request_json(
        "GET", f"/repos/{repository}/releases/tags/{tag}"
    )
    if status == 404:
        return None
    if status != 200 or not isinstance(release, dict):
        raise PublishError(f"release lookup failed with HTTP {status}")
    return release


def download_release_assets(
    transport: GitHubTransport, release: dict, names: list[str]
) -> dict[str, bytes]:
    """Download the named assets of a release through the API endpoints."""
    urls: dict[str, str] = {}
    for asset in release.get("assets", []):
        urls[asset["name"]] = asset["url"]
    return {name: transport.download(urls[name]) for name in names}


def verify_published_release(
    transport: GitHubTransport, release: dict, tag: str, staged: dict[str, bytes]
) -> None:
    """Verify an already-published release against staged bytes; change nothing."""
    problems = release_metadata_problems(release, tag)
    if problems:
        raise PublishError("; ".join(problems))
    names = release_asset_names(release)
    problems = check_asset_name_set(names, expected_asset_names(tag))
    if problems:
        raise PublishError("published release has wrong assets: " + "; ".join(problems))
    downloaded = download_release_assets(transport, release, names)
    divergent = divergent_assets(downloaded, staged)
    if divergent:
        raise PublishError(
            "published assets differ from staged bytes; published releases are "
            f"never modified: {divergent}"
        )
    print("verified already-published release; publication is a no-op")


def create_draft(
    transport: GitHubTransport, repository: str, tag: str, sha: str
) -> dict:
    """Create the release draft bound to the gated commit."""
    status, release = transport.request_json(
        "POST",
        f"/repos/{repository}/releases",
        json_body={
            "tag_name": tag,
            "target_commitish": sha,
            "name": f"{PACKAGE_NAME} {tag_version(tag)}",
            "body": release_body(tag),
            "draft": True,
            "prerelease": False,
        },
    )
    if status != 201 or not isinstance(release, dict):
        raise PublishError(f"creating the release draft failed with HTTP {status}")
    return release


def upload_asset(
    transport: GitHubTransport, release: dict, name: str, data: bytes
) -> None:
    """Upload one asset to a draft release."""
    template = release.get("upload_url", "")
    base = template.split("{", 1)[0]
    if not base:
        raise PublishError("release response has no upload_url")
    url = f"{base}?name={urllib.parse.quote(name)}"
    status, _payload = transport.request_bytes("POST", url, data=data)
    if status != 201:
        raise PublishError(f"uploading {name!r} failed with HTTP {status}")


def upload_missing_assets(
    transport: GitHubTransport,
    release: dict,
    staged: dict[str, bytes],
    expected: frozenset[str],
) -> None:
    """Reuse identical existing assets, upload only missing ones, never delete.

    Raises:
        PublishError: on unexpected existing asset names or byte divergence
            between an existing asset and the staged artifact (safe stop).
    """
    existing_names = release_asset_names(release)
    problems = extra_assets(expected, existing_names)
    if problems:
        raise PublishError(
            "draft has unexpected assets (never deleted automatically): " + "; ".join(problems)
        )
    downloaded = download_release_assets(transport, release, existing_names)
    divergent = divergent_assets(downloaded, staged)
    if divergent:
        raise PublishError(
            "existing draft assets differ from staged bytes; refusing to overwrite: "
            + "; ".join(divergent)
        )
    for name in missing_assets(expected, existing_names):
        upload_asset(transport, release, name, staged[name])
        print(f"uploaded {name}")


def verify_and_publish_draft(
    transport: GitHubTransport, repository: str, release: dict, staged: dict[str, bytes]
) -> None:
    """Re-verify every draft asset against staged bytes, then publish."""
    status, refreshed = transport.request_json(
        "GET", f"/repos/{repository}/releases/{release['id']}"
    )
    if status != 200 or not isinstance(refreshed, dict):
        raise PublishError(f"refreshing the draft failed with HTTP {status}")
    names = release_asset_names(refreshed)
    problems = check_asset_name_set(names, expected_asset_names(release["tag_name"]))
    if problems:
        raise PublishError("draft assets are incomplete: " + "; ".join(problems))
    downloaded = download_release_assets(transport, refreshed, names)
    divergent = divergent_assets(downloaded, staged)
    if divergent:
        raise PublishError(
            "draft assets differ from staged bytes after upload: " + "; ".join(divergent)
        )
    status, _payload = transport.request_json(
        "PATCH",
        f"/repos/{repository}/releases/{refreshed['id']}",
        json_body={"draft": False, "prerelease": False, "make_latest": "true"},
    )
    if status != 200:
        raise PublishError(f"publishing the release failed with HTTP {status}")


def main() -> int:
    """Publish the staged release; idempotent on retry or replay."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True, help="owner/name repository")
    parser.add_argument("--tag", required=True, help="release tag (vX.Y.Z)")
    parser.add_argument("--sha", required=True, help="gated commit SHA to bind")
    parser.add_argument("--staging", required=True, type=Path, help="staged assets directory")
    args = parser.parse_args()

    try:
        staged = load_staging(args.staging, args.tag)
        transport = GitHubTransport.from_environment()
        release = fetch_release(transport, args.repository, args.tag)
        if release is not None and not release.get("draft"):
            verify_published_release(transport, release, args.tag, staged)
            return 0
        if release is None:
            release = create_draft(transport, args.repository, args.tag, args.sha)
        upload_missing_assets(
            transport, release, staged, expected_asset_names(args.tag)
        )
        verify_and_publish_draft(transport, args.repository, release, staged)
        print(f"published {args.repository} release {args.tag} (commit {args.sha})")
        return 0
    except (PublishError, GitHubApiError, ReleaseContractError, OSError) as error:
        print(f"release publication failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
