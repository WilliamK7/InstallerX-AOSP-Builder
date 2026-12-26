"""Preflight check for required Android SDK platform and Build Tools before Gradle runs."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


COMPILE_SDK_RE = re.compile(r"const\s+val\s+COMPILE_SDK\s*=\s*(\d+)")
COMPILE_SDK_MINOR_RE = re.compile(r"const\s+val\s+COMPILE_SDK_MINOR\s*=\s*(\d+)")
MIN_BT_RE = re.compile(r'minApksignerBuildTools\s*=\s*"([^"]+)"')


def version_parts(version: str) -> tuple[int, ...]:
    base = version.split("-", 1)[0]
    parts = [int(p) if p.isdigit() else 0 for p in base.split(".")]
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def detect_sdk_requirements(upstream_dir: Path) -> tuple[str, str]:
    """Read required Android platform ID and minimum build-tools version from upstream."""
    compile_sdk = 37
    compile_minor = 2
    min_bt = "37.0.0"

    build_config = upstream_dir / "build-plugins" / "src" / "main" / "kotlin" / "BuildConfig.kt"
    if build_config.is_file():
        text = build_config.read_text(encoding="utf-8")
        m_sdk = COMPILE_SDK_RE.search(text)
        if m_sdk:
            compile_sdk = int(m_sdk.group(1))
            m_minor = COMPILE_SDK_MINOR_RE.search(text)
            compile_minor = int(m_minor.group(1)) if m_minor else 0

    app_gradle = upstream_dir / "app" / "build.gradle.kts"
    if app_gradle.is_file():
        text = app_gradle.read_text(encoding="utf-8")
        m_bt = MIN_BT_RE.search(text)
        if m_bt:
            min_bt = m_bt.group(1)

    platform_id = f"android-{compile_sdk}.{compile_minor}" if compile_minor > 0 else f"android-{compile_sdk}"
    return platform_id, min_bt


def find_sdk_root() -> Path:
    for env_name in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        val = os.environ.get(env_name, "").strip()
        if val and Path(val).is_dir():
            return Path(val)
    raise RuntimeError("Neither ANDROID_HOME nor ANDROID_SDK_ROOT points to a valid SDK directory.")


def find_sdkmanager(sdk_root: Path) -> Path:
    candidates = sorted((sdk_root / "cmdline-tools").glob("*/bin/sdkmanager*"), reverse=True)
    for cand in candidates:
        if cand.is_file():
            return cand
    found = shutil.which("sdkmanager")
    if found:
        return Path(found)
    raise RuntimeError(f"sdkmanager not found under {sdk_root} or PATH.")


def has_valid_build_tools(sdk_root: Path, min_bt: str) -> Path | None:
    bt_root = sdk_root / "build-tools"
    if not bt_root.is_dir():
        return None
    min_tuple = version_parts(min_bt)
    matches = []
    for entry in bt_root.iterdir():
        if not entry.is_dir():
            continue
        if version_parts(entry.name) < min_tuple:
            continue
        if (entry / "lib" / "apksigner.jar").is_file() and (entry / "aapt2").is_file():
            matches.append(entry)
    if not matches:
        return None
    matches.sort(key=lambda p: version_parts(p.name))
    return matches[0]


def ensure_sdk_ready(upstream_dir: Path, sdk_root: Path | None = None) -> None:
    root = sdk_root or find_sdk_root()
    platform_id, min_bt = detect_sdk_requirements(upstream_dir)
    missing_packages: list[str] = []

    platform_dir = root / "platforms" / platform_id
    if not (platform_dir / "android.jar").is_file():
        missing_packages.append(f"platforms;{platform_id}")

    bt_dir = has_valid_build_tools(root, min_bt)
    if bt_dir is None:
        missing_packages.append(f"build-tools;{min_bt}")

    if not missing_packages:
        print(f"Android SDK preflight OK: platform={platform_id}, build-tools={bt_dir.name}")
        return

    print(f"Installing missing Android SDK packages: {', '.join(missing_packages)}")
    sdkmanager = find_sdkmanager(root)
    subprocess.run(
        [str(sdkmanager), f"--sdk_root={root}", "--licenses"],
        input=("y\n" * 20),
        text=True,
        check=False,
    )
    subprocess.run(
        [str(sdkmanager), f"--sdk_root={root}", *missing_packages],
        check=True,
    )

    # Re-verify after installation
    if not (platform_dir / "android.jar").is_file():
        raise RuntimeError(f"Platform {platform_id} still missing after sdkmanager install.")
    if has_valid_build_tools(root, min_bt) is None:
        raise RuntimeError(f"Build Tools >= {min_bt} with lib/apksigner.jar and aapt2 still missing.")
    print(f"Android SDK packages installed and verified: {', '.join(missing_packages)}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream_dir", type=Path, help="Path to checked-out upstream repo")
    args = parser.parse_args(argv)
    ensure_sdk_ready(args.upstream_dir)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
