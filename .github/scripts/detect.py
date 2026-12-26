"""Detect new upstream InstallerX-Revived releases and resolve pinned commit SHAs."""

from __future__ import annotations

from datetime import datetime, timezone
import os
import sys
from typing import Any

from common import (
    GitHubAPIError,
    GitHubClient,
    UPSTREAM_REPO,
    append_step_summary,
    compute_needs_keepalive,
    get_watermark_published_at,
    infer_flavor_from_tag,
    is_release_processed,
    make_apk_filename,
    parse_iso_utc,
    utc_now_iso,
    validate_tag,
    write_github_output,
)


def select_target(
    client: GitHubClient,
    state: dict[str, Any],
    *,
    upstream_repo: str = UPSTREAM_REPO,
    input_ref: str = "",
    force: bool = False,
    now: datetime | None = None,
) -> dict[str, str]:
    """Select the next upstream release to build, or emit should_build=false."""
    now_dt = now or datetime.now(timezone.utc)
    latest_vc = int(state.get("latestVersionCode") or 0)
    watermark = get_watermark_published_at(state)
    keepalive_due = compute_needs_keepalive(state, now_dt)

    def no_build_result(reason: str) -> dict[str, str]:
        print(f"No build needed: {reason} (needs_keepalive={keepalive_due})")
        return {
            "should_build": "false",
            "needs_keepalive": "true" if keepalive_due else "false",
            "reason": reason,
            "tag": "",
            "sha": "",
            "flavor": "",
            "prerelease": "false",
            "release_id": "0",
            "published_at": "",
            "html_url": "",
            "update_state": "false",
            "enforce_monotonic": "false",
            "latest_version_code": str(latest_vc),
            "apk_filename": "",
        }

    # Manual explicit tag build
    if input_ref.strip():
        tag = validate_tag(input_ref)
        sha = client.resolve_tag_to_sha(upstream_repo, tag)
        rel = client.get_release_by_tag(upstream_repo, tag)
        if rel is not None:
            release_id = int(rel["id"])
            prerelease = bool(rel.get("prerelease"))
            flavor = "Preview" if prerelease else "Stable"
            published_at = str(rel.get("published_at") or "")
            html_url = str(rel.get("html_url") or f"https://github.com/{upstream_repo}/releases/tag/{tag}")
        else:
            release_id = 0
            flavor = infer_flavor_from_tag(tag)
            prerelease = flavor == "Preview"
            published_at = ""
            html_url = f"https://github.com/{upstream_repo}/releases/tag/{tag}"

        if not force and is_release_processed(
            state,
            release_id=release_id,
            tag=tag,
            sha=sha,
            flavor=flavor,
        ):
            return no_build_result(
                f"Tag {tag} ({sha[:7]}, {flavor}) was already delivered; set force=true to rebuild."
            )

        update_state = False
        if release_id > 0 and published_at:
            if watermark is None:
                update_state = True
            else:
                pub_dt = parse_iso_utc(published_at)
                wm_dt = parse_iso_utc(watermark)
                if pub_dt is not None and wm_dt is not None and pub_dt >= wm_dt:
                    update_state = True

        return {
            "should_build": "true",
            "needs_keepalive": "true" if keepalive_due else "false",
            "reason": f"Manual build requested for tag {tag} ({flavor}, {sha[:7]})",
            "tag": tag,
            "sha": sha,
            "flavor": flavor,
            "prerelease": "true" if prerelease else "false",
            "release_id": str(release_id),
            "published_at": published_at,
            "html_url": html_url,
            "update_state": "true" if update_state else "false",
            # Monotonic downgrade protection remains enabled unless force=true is explicitly requested.
            "enforce_monotonic": "false" if force else "true",
            "latest_version_code": str(latest_vc),
            "apk_filename": make_apk_filename(tag),
        }

    # Automatic / latest release tracking (paginated up to 3 pages)
    releases = client.list_releases(upstream_repo, per_page=30, max_pages=3)
    published_releases: list[dict[str, Any]] = []
    for rel in releases:
        if rel.get("draft") is True:
            continue
        raw_tag = rel.get("tag_name")
        pub_at = rel.get("published_at")
        if not isinstance(raw_tag, str) or not isinstance(pub_at, str) or parse_iso_utc(pub_at) is None:
            continue
        try:
            validate_tag(raw_tag)
        except ValueError:
            continue
        published_releases.append(rel)

    if not published_releases:
        raise RuntimeError(f"No published non-draft releases found in {upstream_repo}.")

    # Sort newest-first by true publication time (published_at, not draft created_at) and release ID.
    published_releases.sort(
        key=lambda r: (
            parse_iso_utc(r["published_at"]) or datetime.min.replace(tzinfo=timezone.utc),
            int(r["id"]),
        ),
        reverse=True,
    )

    wm_dt = parse_iso_utc(watermark) if watermark else None

    newest_resolvable: tuple[dict[str, Any], str, str] | None = None
    for rel in published_releases:
        tag = validate_tag(str(rel["tag_name"]))
        try:
            sha = client.resolve_tag_to_sha(upstream_repo, tag)
        except GitHubAPIError as exc:
            if exc.status == 404:
                print(f"Skipping tag {tag}: git ref was deleted upstream.", file=sys.stderr)
                continue
            raise
        newest_resolvable = (rel, tag, sha)
        break

    if newest_resolvable is None:
        raise RuntimeError(f"No resolvable published release tags found in {upstream_repo}.")

    rel, tag, sha = newest_resolvable
    prerelease = bool(rel.get("prerelease"))
    flavor = "Preview" if prerelease else "Stable"
    pub_dt = parse_iso_utc(rel["published_at"])

    if not force:
        if is_release_processed(
            state,
            release_id=int(rel["id"]),
            tag=tag,
            sha=sha,
            flavor=flavor,
        ):
            return no_build_result(f"Up to date with newest upstream release {tag} ({sha[:7]}, {flavor}).")
        if wm_dt is not None and pub_dt is not None and pub_dt < wm_dt:
            return no_build_result(
                f"Newest surviving release {tag} ({rel['published_at']}) is older than watermark {watermark}."
            )

    return {
        "should_build": "true",
        "needs_keepalive": "true" if keepalive_due else "false",
        "reason": f"Selected upstream release {tag} ({flavor}, {sha[:7]})",
        "tag": tag,
        "sha": sha,
        "flavor": flavor,
        "prerelease": "true" if prerelease else "false",
        "release_id": str(int(rel["id"])),
        "published_at": str(rel["published_at"]),
        "html_url": str(rel.get("html_url") or f"https://github.com/{upstream_repo}/releases/tag/{tag}"),
        "update_state": "true",
        "enforce_monotonic": "false" if force else "true",
        "latest_version_code": str(latest_vc),
        "apk_filename": make_apk_filename(tag),
    }


def main() -> None:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    branch = os.environ.get("DEFAULT_BRANCH", "main").strip() or "main"
    upstream_repo = os.environ.get("UPSTREAM_REPO", UPSTREAM_REPO).strip() or UPSTREAM_REPO
    input_ref = os.environ.get("INPUT_REF", "").strip()
    force = os.environ.get("INPUT_FORCE", "false").strip().lower() == "true"

    if not repo:
        raise RuntimeError("GITHUB_REPOSITORY environment variable is required.")

    client = GitHubClient()
    state, _ = client.get_state(repo, branch)
    result = select_target(
        client,
        state,
        upstream_repo=upstream_repo,
        input_ref=input_ref,
        force=force,
    )
    write_github_output(result)

    if result["should_build"] == "true":
        append_step_summary(
            f"### Upstream Detection\n"
            f"- Target: `{result['tag']}` ({result['flavor']})\n"
            f"- Commit: `{result['sha']}`\n"
            f"- Published: `{result['published_at'] or 'tag-only'}`\n"
            f"- Checked at: `{utc_now_iso()}`\n"
        )
        print(result["reason"])
    else:
        append_step_summary(
            f"### Upstream Detection\n"
            f"- Result: Skipped ({result['reason']})\n"
            f"- Keepalive needed: `{result['needs_keepalive']}`\n"
            f"- Checked at: `{utc_now_iso()}`\n"
        )


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, GitHubAPIError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
