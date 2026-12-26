"""Shared constants, validation helpers, and GitHub REST API utilities."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import os
import re
import secrets
import time
from typing import Any, Callable
from urllib import error, parse, request


UPSTREAM_REPO = "wxxsfxyzm/InstallerX-Revived"
APP_ID = "com.android.packageinstaller"
VERSION_CODE_OFFSET = 1_000_000_000
MIN_VALID_VERSION_CODE = VERSION_CODE_OFFSET + 500
MAX_VALID_VERSION_CODE = 2_147_483_647
MAX_PROCESSED_ENTRIES = 30
MAX_ALERT_ENTRIES = 20
KEEPALIVE_INTERVAL_DAYS = 35
STATE_PATH = "state.json"

TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# Stable tags are numeric like 26.09, 26.05.01, or v2.3.2 (patch <= 3 digits).
# Preview tags end with a 7+ hex commit hash (including all-digit 7-char hashes).
STABLE_TAG_RE = re.compile(r"^v?[0-9]{1,4}\.[0-9]{1,3}(?:\.[0-9]{1,3})?$")
SAFE_APK_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.apk$")
TRANSIENT_HTTP_STATUSES = frozenset({None, 409, 422, 429, 500, 502, 503, 504})


class GitHubAPIError(RuntimeError):
    """Raised when a GitHub REST API request fails."""

    def __init__(self, status: int | None, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp, returning None if empty or invalid."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_tag(tag: str) -> str:
    """Validate an upstream release tag against strict allowlist rules."""
    cleaned = tag.strip()
    if not cleaned or ".." in cleaned or not TAG_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid tag format: {tag!r}")
    return cleaned


def validate_sha(sha: str) -> str:
    """Validate a lowercase 40-character Git commit SHA."""
    cleaned = sha.strip().lower()
    if not SHA_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid 40-char commit SHA: {sha!r}")
    return cleaned


def validate_apk_filename(name: str) -> str:
    """Validate an APK filename for safe filesystem and multipart header usage."""
    cleaned = name.strip()
    if not cleaned or ".." in cleaned or not SAFE_APK_FILENAME_RE.fullmatch(cleaned):
        raise ValueError(f"Unsafe APK filename: {name!r}")
    return cleaned


def infer_flavor_from_tag(tag: str) -> str:
    """Fallback flavor inference when no GitHub Release object is available."""
    cleaned = validate_tag(tag)
    return "Stable" if STABLE_TAG_RE.fullmatch(cleaned) else "Preview"


def make_apk_filename(tag: str) -> str:
    """Build and validate the Telegram delivery APK filename for a tag."""
    cleaned = validate_tag(tag)
    return validate_apk_filename(f"InstallerX-AOSP-{cleaned}.apk")


def make_transfer_artifact_name(run_id: str | int) -> str:
    """Compute the trusted transfer artifact name strictly from GitHub run_id."""
    rid = str(run_id).strip()
    if not rid.isdigit():
        raise ValueError(f"Invalid GitHub run_id={run_id!r}.")
    return f"apk-transfer-{rid}"


def default_state() -> dict[str, Any]:
    """Return an empty initial state structure."""
    return {
        "schemaVersion": 1,
        "lastCheckedAt": None,
        "latestVersionCode": 0,
        "processed": [],
        "alerts": [],
    }


def normalize_state(raw: Any) -> dict[str, Any]:
    """Validate and normalize loaded state.json content."""
    if not isinstance(raw, dict):
        raise ValueError("state.json must contain a JSON object.")
    state = default_state()
    state["schemaVersion"] = int(raw.get("schemaVersion") or 1)
    last_checked = raw.get("lastCheckedAt")
    state["lastCheckedAt"] = last_checked if isinstance(last_checked, str) else None
    latest_vc = raw.get("latestVersionCode", 0)
    if not isinstance(latest_vc, int) or isinstance(latest_vc, bool) or latest_vc < 0:
        raise ValueError("state.json latestVersionCode must be a non-negative integer.")
    state["latestVersionCode"] = latest_vc

    processed = raw.get("processed", [])
    if not isinstance(processed, list):
        raise ValueError("state.json processed must be a JSON list.")
    state["processed"] = [item for item in processed if isinstance(item, dict)]

    alerts = raw.get("alerts")
    if alerts is None:
        # Backward compatibility if an older single lastAlert object exists.
        legacy = raw.get("lastAlert")
        alerts = [legacy] if isinstance(legacy, dict) else []
    if not isinstance(alerts, list):
        raise ValueError("state.json alerts must be a JSON list.")
    state["alerts"] = [item for item in alerts if isinstance(item, dict)][-MAX_ALERT_ENTRIES:]
    return state


def get_watermark_published_at(state: dict[str, Any]) -> str | None:
    """Return the latest publishedAt timestamp across processed entries."""
    timestamps = [
        item["publishedAt"]
        for item in state.get("processed", [])
        if isinstance(item.get("publishedAt"), str) and item["publishedAt"].strip()
    ]
    if not timestamps:
        return None
    return max(
        timestamps,
        key=lambda ts: parse_iso_utc(ts) or datetime.min.replace(tzinfo=timezone.utc),
    )


def compute_needs_keepalive(state: dict[str, Any], now: datetime) -> bool:
    """Return True when state.json has not been updated for >= KEEPALIVE_INTERVAL_DAYS."""
    timestamps: list[datetime] = []
    last_checked = parse_iso_utc(state.get("lastCheckedAt"))
    if last_checked is not None:
        timestamps.append(last_checked)
    for entry in state.get("processed", []):
        delivered = parse_iso_utc(entry.get("deliveredAt"))
        if delivered is not None:
            timestamps.append(delivered)
    for alert in state.get("alerts", []):
        alerted = parse_iso_utc(alert.get("alertedAt"))
        if alerted is not None:
            timestamps.append(alerted)
    if not timestamps:
        return False
    latest_activity = max(timestamps)
    return (now - latest_activity) >= timedelta(days=KEEPALIVE_INTERVAL_DAYS)


def is_release_processed(
    state: dict[str, Any],
    *,
    release_id: int,
    tag: str,
    sha: str,
    flavor: str,
) -> bool:
    """Check whether an exact (releaseId, tag, sha, flavor) tuple was already delivered."""
    for entry in state.get("processed", []):
        if (
            int(entry.get("releaseId") or 0) == int(release_id)
            and entry.get("tag") == tag
            and entry.get("sha") == sha
            and entry.get("flavor") == flavor
        ):
            return True
    return False


def write_github_output(values: dict[str, str], output_path: str | None = None) -> None:
    """Write key-value pairs safely to GITHUB_OUTPUT."""
    target = output_path or os.environ.get("GITHUB_OUTPUT")
    if not target:
        return
    with open(target, "a", encoding="utf-8", newline="\n") as handle:
        for key, raw_value in values.items():
            value = str(raw_value)
            if "\n" in value or "\r" in value:
                delimiter = f"EOF_{secrets.token_hex(12)}"
                handle.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")
            else:
                handle.write(f"{key}={value}\n")


def append_step_summary(markdown: str, summary_path: str | None = None) -> None:
    """Append markdown lines to GITHUB_STEP_SUMMARY if configured."""
    target = summary_path or os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return
    with open(target, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(markdown.rstrip("\n") + "\n")


class GitHubClient:
    """Minimal stdlib GitHub REST API client."""

    def __init__(
        self,
        token: str | None = None,
        api_base: str = "https://api.github.com",
        timeout: int = 30,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.token = (token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self._sleep = sleep_fn

    def request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.api_base}/{path.lstrip('/')}"
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "InstallerX-AOSP-Builder",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = request.Request(url, data=data, headers=headers, method=method)
        try:
            with request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                if not raw:
                    return None
                return json.loads(raw.decode("utf-8"))
        except error.HTTPError as exc:
            detail = ""
            retry_after: float | None = None
            raw_ra = exc.headers.get("Retry-After") if exc.headers else None
            if raw_ra and raw_ra.strip().isdigit():
                retry_after = min(float(int(raw_ra.strip())), 60.0)
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
                parsed = json.loads(err_body)
                if isinstance(parsed, dict) and parsed.get("message"):
                    detail = str(parsed["message"])
            except Exception:
                detail = ""
            msg = f"GitHub API {method} {path} failed (HTTP {exc.code})"
            if detail:
                msg = f"{msg}: {detail}"
            raise GitHubAPIError(exc.code, msg, retry_after=retry_after) from None
        except (error.URLError, TimeoutError, OSError) as exc:
            raise GitHubAPIError(None, f"GitHub API {method} {path} network error: {exc}") from None
        except ValueError:
            raise GitHubAPIError(None, f"GitHub API {method} {path} returned invalid JSON.") from None

    def get_state(self, repo: str, branch: str, path: str = STATE_PATH) -> tuple[dict[str, Any], str | None]:
        """Read live state.json via GitHub Contents API, returning (state, blob_sha)."""
        encoded_path = parse.quote(path, safe="/")
        query = parse.urlencode({"ref": branch})
        try:
            payload = self.request_json("GET", f"repos/{repo}/contents/{encoded_path}?{query}")
        except GitHubAPIError as exc:
            if exc.status == 404:
                return default_state(), None
            raise

        if not isinstance(payload, dict) or payload.get("encoding") != "base64":
            raise GitHubAPIError(None, f"Unexpected Contents API response for {path}.")
        raw_bytes = base64.b64decode(payload["content"])
        state = normalize_state(json.loads(raw_bytes.decode("utf-8")))
        blob_sha = payload.get("sha")
        if not isinstance(blob_sha, str) or not blob_sha:
            raise GitHubAPIError(None, f"Missing blob SHA in Contents API response for {path}.")
        return state, blob_sha

    def update_state(
        self,
        repo: str,
        branch: str,
        mutator: Callable[[dict[str, Any]], dict[str, Any] | None],
        message: str,
        *,
        path: str = STATE_PATH,
        max_retries: int = 4,
    ) -> dict[str, Any] | None:
        """Atomically read-modify-write state.json via Contents API with transient & conflict retries."""
        encoded_path = parse.quote(path, safe="/")
        last_error: GitHubAPIError | None = None
        for attempt in range(1, max_retries + 1):
            try:
                current, blob_sha = self.get_state(repo, branch, path=path)
                updated = mutator(json.loads(json.dumps(current)))
                if updated is None:
                    return None
                normalized = normalize_state(updated)
                serialized = json.dumps(normalized, indent=2, ensure_ascii=False) + "\n"
                body: dict[str, Any] = {
                    "message": message,
                    "content": base64.b64encode(serialized.encode("utf-8")).decode("ascii"),
                    "branch": branch,
                    "committer": {
                        "name": "github-actions[bot]",
                        "email": "41898282+github-actions[bot]@users.noreply.github.com",
                    },
                }
                if blob_sha is not None:
                    body["sha"] = blob_sha
                self.request_json("PUT", f"repos/{repo}/contents/{encoded_path}", payload=body)
                return normalized
            except GitHubAPIError as exc:
                last_error = exc
                if exc.status in TRANSIENT_HTTP_STATUSES and attempt < max_retries:
                    delay = float(2 ** attempt)
                    if exc.retry_after is not None:
                        delay = max(delay, exc.retry_after)
                    self._sleep(delay)
                    continue
                raise
        assert last_error is not None
        raise last_error

    def resolve_tag_to_sha(self, repo: str, tag: str) -> str:
        """Resolve refs/tags/<tag> (lightweight or annotated) to a 40-char commit SHA."""
        cleaned_tag = validate_tag(tag)
        encoded = parse.quote(cleaned_tag, safe="")
        ref = self.request_json("GET", f"repos/{repo}/git/ref/tags/{encoded}")
        if not isinstance(ref, dict) or not isinstance(ref.get("object"), dict):
            raise GitHubAPIError(None, f"Unexpected git ref response for tag {cleaned_tag!r}.")

        obj = ref["object"]
        for _ in range(5):
            obj_type = obj.get("type")
            obj_sha = obj.get("sha")
            if not isinstance(obj_sha, str):
                raise GitHubAPIError(None, f"Missing object SHA while resolving tag {cleaned_tag!r}.")
            if obj_type == "commit":
                return validate_sha(obj_sha)
            if obj_type == "tag":
                tag_obj = self.request_json("GET", f"repos/{repo}/git/tags/{obj_sha}")
                if not isinstance(tag_obj, dict) or not isinstance(tag_obj.get("object"), dict):
                    raise GitHubAPIError(None, f"Unexpected annotated tag object for {cleaned_tag!r}.")
                obj = tag_obj["object"]
                continue
            raise GitHubAPIError(None, f"Unsupported git object type {obj_type!r} for tag {cleaned_tag!r}.")
        raise GitHubAPIError(None, f"Too many annotated tag hops resolving {cleaned_tag!r}.")

    def get_release_by_tag(self, repo: str, tag: str) -> dict[str, Any] | None:
        """Fetch a published GitHub release by exact tag, returning None on 404."""
        cleaned_tag = validate_tag(tag)
        encoded = parse.quote(cleaned_tag, safe="")
        try:
            payload = self.request_json("GET", f"repos/{repo}/releases/tags/{encoded}")
        except GitHubAPIError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(payload, dict) or payload.get("draft") is True:
            return None
        return payload

    def get_release_by_id(self, repo: str, release_id: int) -> dict[str, Any] | None:
        """Fetch a published GitHub release by immutable release ID, returning None on 404."""
        try:
            payload = self.request_json("GET", f"repos/{repo}/releases/{int(release_id)}")
        except GitHubAPIError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(payload, dict) or payload.get("draft") is True:
            return None
        return payload

    def list_releases(self, repo: str, per_page: int = 30, max_pages: int = 3) -> list[dict[str, Any]]:
        """List recent GitHub releases across up to max_pages pages."""
        collected: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            payload = self.request_json("GET", f"repos/{repo}/releases?per_page={per_page}&page={page}")
            if not isinstance(payload, list):
                raise GitHubAPIError(None, f"Unexpected releases list response for {repo}.")
            items = [item for item in payload if isinstance(item, dict)]
            collected.extend(items)
            if len(payload) < per_page:
                break
        return collected

    def delete_artifact(self, repo: str, artifact_id: int) -> bool:
        """Delete a GitHub Actions artifact by ID; returns False if already absent."""
        try:
            self.request_json("DELETE", f"repos/{repo}/actions/artifacts/{int(artifact_id)}")
            return True
        except GitHubAPIError as exc:
            if exc.status == 404:
                return False
            raise

    def list_run_artifacts(self, repo: str, run_id: int) -> list[dict[str, Any]]:
        """List artifacts belonging to a specific workflow run."""
        payload = self.request_json("GET", f"repos/{repo}/actions/runs/{int(run_id)}/artifacts")
        if not isinstance(payload, dict) or not isinstance(payload.get("artifacts"), list):
            return []
        return [item for item in payload["artifacts"] if isinstance(item, dict)]
