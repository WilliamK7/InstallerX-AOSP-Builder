"""Verify the built AOSP APK via aapt2 dump badging and apksigner verify."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from common import (
    APP_ID,
    MAX_VALID_VERSION_CODE,
    MIN_VALID_VERSION_CODE,
    append_step_summary,
    validate_sha,
    validate_tag,
)


MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
PACKAGE_LINE_RE = re.compile(
    r"^package:\s+name='([^']+)'\s+versionCode='(\d+)'\s+versionName='([^']*)'"
)
MIN_SDK_RE = re.compile(r"^sdkVersion:'(\d+)'$", re.MULTILINE)
TARGET_SDK_RE = re.compile(r"^targetSdkVersion:'(\d+)'$", re.MULTILINE)
CERT_SHA256_RE = re.compile(r"certificate SHA-256 digest:\s*([0-9a-fA-F]{64})\b")


def version_parts(version: str) -> tuple[int, ...]:
    base = version.split("-", 1)[0]
    parts = [int(p) if p.isdigit() else 0 for p in base.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def find_build_tools_dir(sdk_root: Path | None = None, min_preferred: str = "37.0.0") -> Path:
    root = sdk_root
    if root is None:
        for env_name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
            val = os.environ.get(env_name, "").strip()
            if val and Path(val).is_dir():
                root = Path(val)
                break
    if root is None:
        raise RuntimeError("ANDROID_HOME / ANDROID_SDK_ROOT is not set.")

    bt_root = root / "build-tools"
    if not bt_root.is_dir():
        raise RuntimeError(f"Android build-tools directory not found under {root}.")

    all_valid: list[Path] = []
    preferred: list[Path] = []
    min_tuple = version_parts(min_preferred)
    for entry in bt_root.iterdir():
        if not entry.is_dir():
            continue
        has_aapt2 = (entry / "aapt2").is_file() or (entry / "aapt2.exe").is_file()
        has_apksigner = (entry / "apksigner").is_file() or (entry / "apksigner.bat").is_file()
        if not (has_aapt2 and has_apksigner):
            continue
        all_valid.append(entry)
        if version_parts(entry.name) >= min_tuple:
            preferred.append(entry)

    if preferred:
        preferred.sort(key=lambda p: version_parts(p.name))
        return preferred[0]
    if all_valid:
        all_valid.sort(key=lambda p: version_parts(p.name), reverse=True)
        return all_valid[0]
    raise RuntimeError(f"No Android build-tools directory with both aapt2 and apksigner found under {bt_root}.")


def parse_badging(output: str) -> dict[str, Any]:
    """Parse package metadata from `aapt2 dump badging` output."""
    pkg_match = None
    for line in output.splitlines():
        pkg_match = PACKAGE_LINE_RE.match(line.strip())
        if pkg_match:
            break
    if pkg_match is None:
        raise RuntimeError("Could not parse package header from aapt2 dump badging output.")

    min_sdk_m = MIN_SDK_RE.search(output)
    target_sdk_m = TARGET_SDK_RE.search(output)
    return {
        "packageName": pkg_match.group(1),
        "versionCode": int(pkg_match.group(2)),
        "versionName": pkg_match.group(3),
        "minSdk": int(min_sdk_m.group(1)) if min_sdk_m else None,
        "targetSdk": int(target_sdk_m.group(1)) if target_sdk_m else None,
    }


def parse_cert_digests(output: str) -> list[str]:
    """Extract unique sorted lowercase SHA-256 signing certificate digests."""
    digests = sorted({m.group(1).lower() for m in CERT_SHA256_RE.finditer(output)})
    if not digests:
        raise RuntimeError("apksigner verify succeeded but reported no SHA-256 certificate digest.")
    return digests


def validate_apk_metadata(
    badging: dict[str, Any],
    *,
    tag: str,
    sha: str,
    flavor: str,
    expected_version_code: int,
    latest_version_code: int = 0,
    enforce_monotonic: bool = False,
) -> None:
    """Enforce strict invariants on package name, versionCode, and versionName."""
    cleaned_tag = validate_tag(tag)
    cleaned_sha = validate_sha(sha)

    if badging["packageName"] != APP_ID:
        raise RuntimeError(
            f"Unexpected APK package name: expected {APP_ID!r}, got {badging['packageName']!r}."
        )

    vc = int(badging["versionCode"])
    if not (MIN_VALID_VERSION_CODE <= vc <= MAX_VALID_VERSION_CODE):
        raise RuntimeError(f"APK versionCode {vc} is outside valid bounds.")
    if vc != expected_version_code:
        raise RuntimeError(
            f"APK versionCode mismatch: expected {expected_version_code}, got {vc}."
        )
    if enforce_monotonic and latest_version_code > 0 and vc < latest_version_code:
        raise RuntimeError(
            f"APK versionCode {vc} is lower than already-delivered latestVersionCode {latest_version_code}."
        )

    vname = str(badging["versionName"]).strip()
    if not vname or "unknown" in vname.lower():
        raise RuntimeError(f"Invalid APK versionName: {vname!r}.")
    if flavor == "Preview":
        expected_suffix = f".{cleaned_sha[:7]}"
        if not vname.endswith(expected_suffix):
            raise RuntimeError(
                f"Preview APK versionName {vname!r} does not end with commit suffix {expected_suffix!r}."
            )
    elif flavor == "Stable":
        if vname != cleaned_tag:
            raise RuntimeError(
                f"Stable APK versionName mismatch: expected {cleaned_tag!r}, got {vname!r}."
            )
    else:
        raise RuntimeError(f"Unsupported flavor: {flavor!r}.")


def locate_single_apk(artifact_dir: Path) -> Path:
    apks = sorted(p for p in artifact_dir.rglob("*.apk") if p.is_file())
    if len(apks) != 1:
        raise RuntimeError(f"Expected exactly 1 APK in {artifact_dir}, found {len(apks)}.")
    return apks[0]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_apk(
    artifact_dir: Path,
    *,
    tag: str,
    sha: str,
    flavor: str,
    expected_version_code: int,
    latest_version_code: int = 0,
    enforce_monotonic: bool = False,
    sdk_root: Path | None = None,
) -> dict[str, Any]:
    apk_path = locate_single_apk(artifact_dir)
    size_bytes = apk_path.stat().st_size
    if not (0 < size_bytes <= MAX_DOCUMENT_BYTES):
        raise RuntimeError(
            f"APK size {size_bytes} bytes is outside Telegram Bot API limit (1..{MAX_DOCUMENT_BYTES})."
        )

    bt_dir = find_build_tools_dir(sdk_root)
    aapt2_bin = bt_dir / ("aapt2.exe" if (bt_dir / "aapt2.exe").is_file() else "aapt2")
    apksigner_bin = bt_dir / ("apksigner.bat" if (bt_dir / "apksigner.bat").is_file() else "apksigner")

    badging_proc = subprocess.run(
        [str(aapt2_bin), "dump", "badging", str(apk_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    badging = parse_badging(badging_proc.stdout)
    validate_apk_metadata(
        badging,
        tag=tag,
        sha=sha,
        flavor=flavor,
        expected_version_code=expected_version_code,
        latest_version_code=latest_version_code,
        enforce_monotonic=enforce_monotonic,
    )

    sig_proc = subprocess.run(
        [str(apksigner_bin), "verify", "--verbose", "--print-certs", str(apk_path)],
        capture_output=True,
        text=True,
        check=True,
    )
    certs = parse_cert_digests(sig_proc.stdout + "\n" + sig_proc.stderr)
    file_sha256 = sha256_file(apk_path)

    result = {
        "apkPath": str(apk_path),
        "sizeBytes": size_bytes,
        "packageName": badging["packageName"],
        "versionCode": badging["versionCode"],
        "versionName": badging["versionName"],
        "minSdk": badging["minSdk"],
        "targetSdk": badging["targetSdk"],
        "apkSha256": file_sha256,
        "certSha256": certs[0],
        "buildTools": bt_dir.name,
    }
    append_step_summary(
        f"### APK Verification\n"
        f"- Package: `{result['packageName']}`\n"
        f"- Version: `{result['versionName']}` (`versionCode={result['versionCode']}`)\n"
        f"- SDK: `minSdk={result['minSdk']}`, `targetSdk={result['targetSdk']}`\n"
        f"- Size: `{size_bytes / (1024 * 1024):.2f} MiB`\n"
        f"- APK SHA-256: `{file_sha256}`\n"
        f"- Ephemeral Cert SHA-256: `{certs[0]}`\n"
        f"- Verified with Build Tools: `{bt_dir.name}`\n"
    )
    print(f"Verified APK {apk_path.name}: {result['packageName']} {result['versionName']} ({result['versionCode']})")
    return result


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact_dir", type=Path, help="Directory containing the downloaded APK")
    parser.add_argument("--out", type=Path, required=True, help="Output path for verified metadata JSON")
    args = parser.parse_args(argv)

    tag = os.environ["TARGET_TAG"]
    sha = os.environ["TARGET_SHA"]
    flavor = os.environ["TARGET_FLAVOR"]
    expected_vc = int(os.environ["EXPECTED_VERSION_CODE"])
    latest_vc = int(os.environ.get("LATEST_VERSION_CODE", "0") or "0")
    enforce_monotonic = os.environ.get("ENFORCE_MONOTONIC", "false").strip().lower() == "true"

    result = verify_apk(
        args.artifact_dir,
        tag=tag,
        sha=sha,
        flavor=flavor,
        expected_version_code=expected_vc,
        latest_version_code=latest_vc,
        enforce_monotonic=enforce_monotonic,
    )
    args.out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        detail = str(exc)
        if isinstance(exc, subprocess.CalledProcessError):
            stderr = (exc.stderr or "").strip()
            if stderr:
                detail = f"{detail}\n{stderr}"
        print(f"ERROR: {detail}", file=sys.stderr)
        sys.exit(1)
