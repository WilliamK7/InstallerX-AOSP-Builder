"""Deliver verified APK to Telegram private chat, manage state.json, alerts, and artifacts."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

import bot
from common import (
    GitHubAPIError,
    GitHubClient,
    MAX_ALERT_ENTRIES,
    MAX_PROCESSED_ENTRIES,
    UPSTREAM_REPO,
    append_step_summary,
    compute_needs_keepalive,
    get_watermark_published_at,
    is_release_processed,
    make_apk_filename,
    make_transfer_artifact_name,
    parse_iso_utc,
    utc_now_iso,
    validate_sha,
    validate_tag,
    write_github_output,
)


def clean_release_notes(raw_body: str) -> str:
    """Normalize upstream release notes into compact plain text for Telegram captions."""
    if not raw_body:
        return ""
    lines = []
    for raw_line in raw_body.replace("\r\n", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if re.fullmatch(r"[-*_]{3,}", line):
            continue
        line = re.sub(r"^#{1,6}\s+", "", line)
        lines.append(line)
    return "\n".join(lines)


def build_caption(
    *,
    tag: str,
    flavor: str,
    version_name: str,
    version_code: int,
    sha: str,
    html_url: str,
    release_body: str = "",
    max_length: int = bot.MAX_CAPTION_LENGTH,
) -> str:
    """Build a Telegram caption guaranteed to fit within max_length characters."""
    header_lines = [
        f"InstallerX AOSP | {tag} ({flavor})",
        f"versionName: {version_name} | code: {version_code} | {sha[:7]}",
    ]
    if html_url:
        header_lines.append(html_url)
    base = "\n".join(header_lines)
    if len(base) >= max_length:
        return base[: max_length - 1] + "…"

    notes = clean_release_notes(release_body)
    if not notes:
        return base

    prefix = "\n\n"
    remaining = max_length - len(base) - len(prefix)
    if remaining < 16:
        return base
    if len(notes) <= remaining:
        return f"{base}{prefix}{notes}"
    return f"{base}{prefix}{notes[: remaining - 1].rstrip()}…"


def apply_delivered_state(
    state: dict[str, Any],
    *,
    release_id: int,
    tag: str,
    sha: str,
    flavor: str,
    prerelease: bool,
    published_at: str,
    version_name: str,
    version_code: int,
    apk_sha256: str,
    cert_sha256: str,
    telegram_message_id: int | None,
    update_processed: bool,
    now_iso: str,
) -> dict[str, Any]:
    """Return updated state dict after successful Telegram delivery."""
    state["lastCheckedAt"] = now_iso
    # Only clear alerts belonging to the resolved (tag, sha), keeping unrelated unresolved alerts intact.
    state["alerts"] = [
        item
        for item in state.get("alerts", [])
        if not (item.get("tag") == tag and item.get("sha") == sha)
    ][-MAX_ALERT_ENTRIES:]

    if update_processed:
        entry = {
            "releaseId": int(release_id),
            "tag": tag,
            "sha": sha,
            "flavor": flavor,
            "prerelease": bool(prerelease),
            "publishedAt": published_at,
            "versionName": version_name,
            "versionCode": int(version_code),
            "apkSha256": apk_sha256,
            "certSha256": cert_sha256,
            "telegramMessageId": telegram_message_id,
            "deliveredAt": now_iso,
        }
        existing = [
            item
            for item in state.get("processed", [])
            if not (
                int(item.get("releaseId") or 0) == int(release_id)
                and item.get("tag") == tag
                and item.get("sha") == sha
                and item.get("flavor") == flavor
            )
        ]
        existing.append(entry)
        state["processed"] = existing[-MAX_PROCESSED_ENTRIES:]
        state["latestVersionCode"] = max(int(state.get("latestVersionCode") or 0), int(version_code))
    return state


def is_duplicate_alert(
    state: dict[str, Any],
    *,
    tag: str,
    sha: str,
    stage: str,
) -> bool:
    """Check whether (tag, sha, stage) is already recorded in state['alerts']."""
    for item in state.get("alerts", []):
        if (
            item.get("tag") == tag
            and item.get("sha") == sha
            and item.get("stage") == stage
        ):
            return True
    return False


def record_alert_in_state(
    state: dict[str, Any],
    *,
    tag: str,
    sha: str,
    stage: str,
    now_iso: str,
) -> dict[str, Any]:
    """Append or refresh a (tag, sha, stage) entry in bounded state['alerts']."""
    remaining = [
        item
        for item in state.get("alerts", [])
        if not (
            item.get("tag") == tag
            and item.get("sha") == sha
            and item.get("stage") == stage
        )
    ]
    remaining.append(
        {
            "tag": tag,
            "sha": sha,
            "stage": stage,
            "alertedAt": now_iso,
        }
    )
    state["lastCheckedAt"] = now_iso
    state["alerts"] = remaining[-MAX_ALERT_ENTRIES:]
    return state


def check_live_state_before_delivery(
    live_state: dict[str, Any],
    *,
    release_id: int,
    tag: str,
    sha: str,
    flavor: str,
    version_code: int,
    published_at: str = "",
    update_processed: bool = True,
    enforce_monotonic: bool,
    force: bool,
) -> str | None:
    """Re-validate against live state.json right before sending to prevent stale re-run duplicates/downgrades.

    Returns a skip reason string if delivery should be skipped cleanly, raises RuntimeError on downgrade,
    or returns None if delivery should proceed.
    """
    if force:
        return None
    if is_release_processed(
        live_state,
        release_id=release_id,
        tag=tag,
        sha=sha,
        flavor=flavor,
    ):
        return f"Release {tag} ({sha[:7]}, {flavor}) was already delivered by another run; skipping duplicate send."
    if update_processed and published_at:
        live_watermark = get_watermark_published_at(live_state)
        pub_dt = parse_iso_utc(published_at)
        wm_dt = parse_iso_utc(live_watermark)
        if pub_dt is not None and wm_dt is not None and pub_dt < wm_dt:
            return (
                f"Release {tag} ({published_at}) is older than live watermark {live_watermark}; "
                "skipping superseded re-run."
            )
    live_latest_vc = int(live_state.get("latestVersionCode") or 0)
    if enforce_monotonic and live_latest_vc > 0 and version_code < live_latest_vc:
        raise RuntimeError(
            f"Stale re-run blocked: verified versionCode {version_code} < live latestVersionCode {live_latest_vc}."
        )
    return None


def fetch_matching_release_notes(
    gh: GitHubClient,
    upstream_repo: str,
    *,
    release_id: int,
    tag: str,
) -> str:
    """Fetch upstream release notes by immutable release_id, verifying tag identity."""
    if release_id <= 0:
        return ""
    try:
        rel = gh.get_release_by_id(upstream_repo, release_id)
    except GitHubAPIError as exc:
        print(f"Warning: could not fetch upstream release {release_id} notes ({exc}); continuing without notes.")
        return ""
    if rel is None:
        return ""
    if rel.get("tag_name") != tag:
        print(
            f"Warning: upstream release {release_id} tag changed ({rel.get('tag_name')!r} != {tag!r}); "
            "omitting notes to avoid mismatch."
        )
        return ""
    body = rel.get("body")
    return body if isinstance(body, str) else ""


def delete_trusted_run_artifacts(
    gh: GitHubClient,
    repo: str,
    *,
    run_id: int,
) -> list[int]:
    """Delete ONLY transfer artifacts belonging to this exact workflow run_id and trusted name."""
    expected_name = make_transfer_artifact_name(run_id)
    deleted_ids: list[int] = []
    for item in gh.list_run_artifacts(repo, run_id):
        if item.get("name") == expected_name and not item.get("expired"):
            aid = int(item["id"])
            if gh.delete_artifact(repo, aid):
                deleted_ids.append(aid)
    return deleted_ids


def cmd_deliver(verified_json: Path) -> None:
    repo = os.environ["GITHUB_REPOSITORY"].strip()
    branch = os.environ.get("DEFAULT_BRANCH", "main").strip() or "main"
    upstream_repo = os.environ.get("UPSTREAM_REPO", UPSTREAM_REPO).strip() or UPSTREAM_REPO
    run_url = os.environ.get("RUN_URL", "").strip()

    tag = validate_tag(os.environ["TARGET_TAG"])
    sha = validate_sha(os.environ["TARGET_SHA"])
    flavor = os.environ["TARGET_FLAVOR"].strip()
    prerelease = os.environ.get("TARGET_PRERELEASE", "false").strip().lower() == "true"
    release_id = int(os.environ.get("TARGET_RELEASE_ID", "0") or "0")
    published_at = os.environ.get("TARGET_PUBLISHED_AT", "").strip()
    html_url = os.environ.get("TARGET_HTML_URL", "").strip()
    update_processed = os.environ.get("UPDATE_STATE", "false").strip().lower() == "true"
    enforce_monotonic = os.environ.get("ENFORCE_MONOTONIC", "false").strip().lower() == "true"
    force = os.environ.get("INPUT_FORCE", "false").strip().lower() == "true"

    verified = json.loads(verified_json.read_text(encoding="utf-8"))
    apk_path = Path(verified["apkPath"])
    apk_filename = make_apk_filename(tag)

    gh = GitHubClient()
    live_state, _ = gh.get_state(repo, branch)
    skip_reason = check_live_state_before_delivery(
        live_state,
        release_id=release_id,
        tag=tag,
        sha=sha,
        flavor=flavor,
        version_code=int(verified["versionCode"]),
        published_at=published_at,
        update_processed=update_processed,
        enforce_monotonic=enforce_monotonic,
        force=force,
    )
    if skip_reason is not None:
        print(skip_reason)
        append_step_summary(f"### Telegram Delivery\n- Skipped: {skip_reason}\n")
        return

    token, chat_id = bot.load_credentials()
    bot.private_chat(token, chat_id)

    release_body = fetch_matching_release_notes(
        gh,
        upstream_repo,
        release_id=release_id,
        tag=tag,
    )

    caption = build_caption(
        tag=tag,
        flavor=flavor,
        version_name=str(verified["versionName"]),
        version_code=int(verified["versionCode"]),
        sha=sha,
        html_url=html_url,
        release_body=release_body,
    )

    send_result = bot.send_document(
        token,
        chat_id,
        apk_path,
        filename=apk_filename,
        caption=caption,
    )
    message_id = send_result.get("message_id")
    # Signal immediately that Telegram already received the APK so artifact cleanup runs even if state write fails.
    write_github_output({"telegram_sent": "true"})
    now_iso = utc_now_iso()
    print(f"Delivered {apk_filename} to Telegram private chat (message_id={message_id}).")

    # State write happens ONLY after Telegram confirmed receipt; failures here are reported distinctly.
    try:
        gh.update_state(
            repo,
            branch,
            lambda st: apply_delivered_state(
                st,
                release_id=release_id,
                tag=tag,
                sha=sha,
                flavor=flavor,
                prerelease=prerelease,
                published_at=published_at,
                version_name=str(verified["versionName"]),
                version_code=int(verified["versionCode"]),
                apk_sha256=str(verified["apkSha256"]),
                cert_sha256=str(verified["certSha256"]),
                telegram_message_id=message_id if isinstance(message_id, int) else None,
                update_processed=update_processed,
                now_iso=now_iso,
            ),
            message=f"chore(state): record {tag} ({verified['versionCode']})",
        )
    except Exception as exc:
        warning = (
            f"⚠️ InstallerX AOSP {tag} 已成功发送到本私聊（message_id={message_id}），"
            f"但更新仓库 state.json 失败；请勿直接重跑失败 Job（以免重复发送），下次轮询前可先检查日志：{run_url or '(无链接)'}"
        )
        try:
            bot.send_text(token, chat_id, warning)
        except Exception as notify_exc:
            print(
                f"Warning: failed to send state-write warning: {bot.redact_token(str(notify_exc))}",
                file=sys.stderr,
            )
        raise RuntimeError(
            f"APK was delivered (message_id={message_id}) but state.json update failed: {exc}"
        ) from None

    append_step_summary(
        f"### Telegram Delivery\n"
        f"- File: `{apk_filename}`\n"
        f"- Telegram message ID: `{message_id}`\n"
        f"- State updated: `{update_processed}`\n"
    )


def handle_alert_failure(
    gh: GitHubClient,
    *,
    repo: str,
    branch: str,
    tag: str,
    sha: str,
    stage: str,
    force: bool,
    run_url: str,
    now: datetime | None = None,
    send_fn=None,
) -> str:
    """Send deduplicated failure alert, or run keepalive heartbeat if suppressed for >=35 days."""
    now_dt = now or datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    state, _ = gh.get_state(repo, branch)

    if not force and tag and sha and is_duplicate_alert(state, tag=tag, sha=sha, stage=stage):
        print(f"Duplicate failure alert suppressed for {tag} ({sha[:7]}) at stage={stage}.")
        if compute_needs_keepalive(state, now_dt):
            try:
                gh.update_state(
                    repo,
                    branch,
                    lambda st: {**st, "lastCheckedAt": now_iso},
                    message=f"chore(keepalive): heartbeat during ongoing failure {now_iso[:10]}",
                )
                print(f"Updated keepalive heartbeat during ongoing failure to {now_iso}.")
                return "suppressed_with_keepalive"
            except Exception as exc:
                print(f"Warning: keepalive update during failure failed: {exc}", file=sys.stderr)
        return "suppressed"

    stage_label = {
        "build": "构建阶段（拉取依赖、补丁校验、降级保护或 Gradle 编译）",
        "download": "中转下载阶段（下载构建产物 Artifact 失败）",
        "verify": "APK 校验阶段（包名、版本号或签名验证）",
    }.get(stage, stage)
    target_desc = f"{tag} ({sha[:7]})" if tag and sha else (tag or "unknown")
    message = (
        f"❌ InstallerX AOSP 失败\n"
        f"目标版本：{target_desc}\n"
        f"失败阶段：{stage_label}\n"
        f"日志：{run_url}"
    )

    if send_fn is not None:
        send_fn(message)
    else:
        token, chat_id = bot.load_credentials()
        bot.send_text(token, chat_id, message)
    print(f"Sent failure alert for {target_desc} at stage={stage}.")

    try:
        gh.update_state(
            repo,
            branch,
            lambda st: record_alert_in_state(st, tag=tag, sha=sha, stage=stage, now_iso=now_iso),
            message=f"chore(state): record failure alert for {tag or 'unknown'} ({stage})",
        )
    except Exception as exc:
        print(f"Warning: failed to persist alert in state.json: {exc}", file=sys.stderr)
    return "sent"


def cmd_alert_failure(stage: str) -> None:
    repo = os.environ["GITHUB_REPOSITORY"].strip()
    branch = os.environ.get("DEFAULT_BRANCH", "main").strip() or "main"
    tag = os.environ.get("TARGET_TAG", "").strip()
    sha = os.environ.get("TARGET_SHA", "").strip()
    force = os.environ.get("INPUT_FORCE", "false").strip().lower() == "true"
    run_url = os.environ.get("RUN_URL", "").strip()

    gh = GitHubClient()
    handle_alert_failure(
        gh,
        repo=repo,
        branch=branch,
        tag=tag,
        sha=sha,
        stage=stage,
        force=force,
        run_url=run_url,
    )


def cmd_keepalive() -> None:
    repo = os.environ["GITHUB_REPOSITORY"].strip()
    branch = os.environ.get("DEFAULT_BRANCH", "main").strip() or "main"
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    gh = GitHubClient()
    result = gh.update_state(
        repo,
        branch,
        lambda st: ({**st, "lastCheckedAt": now_iso} if compute_needs_keepalive(st, now_dt) else None),
        message=f"chore(keepalive): heartbeat {now_iso[:10]}",
    )
    if result is not None:
        print(f"Updated state.json keepalive heartbeat to {now_iso}.")
    else:
        print("State was already updated recently; skipped redundant keepalive commit.")


def cmd_delete_artifact() -> None:
    repo = os.environ["GITHUB_REPOSITORY"].strip()
    run_id = int(os.environ["GITHUB_RUN_ID"])
    gh = GitHubClient()
    deleted_ids = delete_trusted_run_artifacts(gh, repo, run_id=run_id)
    if deleted_ids:
        print(f"Deleted transfer artifact(s) for run {run_id}: {deleted_ids}")
    else:
        print(f"No matching transfer artifact found for run {run_id}.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_deliver = sub.add_parser("deliver", help="Send verified APK to Telegram and update state.json")
    p_deliver.add_argument("--verified-json", type=Path, required=True)

    p_alert = sub.add_parser("alert-failure", help="Send deduplicated failure alert to Telegram")
    p_alert.add_argument("--stage", required=True, choices=("build", "download", "verify"))

    sub.add_parser("keepalive", help="Record heartbeat in state.json to prevent 60-day schedule disable")
    sub.add_parser("delete-artifact", help="Delete short-lived APK transfer artifact owned by this run")

    args = parser.parse_args(argv)
    if args.command == "deliver":
        cmd_deliver(args.verified_json)
    elif args.command == "alert-failure":
        cmd_alert_failure(args.stage)
    elif args.command == "keepalive":
        cmd_keepalive()
    elif args.command == "delete-artifact":
        cmd_delete_artifact()


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, GitHubAPIError) as exc:
        print(f"ERROR: {bot.redact_token(str(exc))}", file=sys.stderr)
        sys.exit(1)
