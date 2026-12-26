"""Apply minimal, strictly validated versionCode patch to upstream app/build.gradle.kts."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

from common import VERSION_CODE_OFFSET


VERSION_CODE_LINE_RE = re.compile(
    r"(?m)^([ \t]*)versionCode[ \t]*=[ \t]*project\.getGitCommitCount\(\)[ \t]*$"
)
APP_ID_PROP_RE = re.compile(r'project\.findProperty\(\s*"APP_ID"\s*\)')


def patch_app_gradle(upstream_dir: Path, offset: int = VERSION_CODE_OFFSET) -> None:
    """Patch upstream/app/build.gradle.kts versionCode and assert build invariants."""
    keystore_props = upstream_dir / "keystore.properties"
    if keystore_props.exists():
        raise RuntimeError(
            "Unexpected keystore.properties inside upstream checkout; refusing to build."
        )

    gradle_file = upstream_dir / "app" / "build.gradle.kts"
    if not gradle_file.is_file():
        raise RuntimeError(f"Expected upstream Gradle file not found: {gradle_file}")

    source = gradle_file.read_text(encoding="utf-8")

    if not APP_ID_PROP_RE.search(source):
        raise RuntimeError(
            'Upstream app/build.gradle.kts no longer reads project.findProperty("APP_ID"); '
            "review upstream build changes before building."
        )

    patched, count = VERSION_CODE_LINE_RE.subn(
        lambda m: f"{m.group(1)}versionCode = {offset} + project.getGitCommitCount()",
        source,
    )
    if count != 1:
        raise RuntimeError(
            f"Expected exactly 1 'versionCode = project.getGitCommitCount()' assignment in "
            f"app/build.gradle.kts, found {count}. Pre-26.09 tags or modified upstream Gradle "
            f"scripts are not supported automatically."
        )

    gradle_file.write_text(patched, encoding="utf-8")
    print(f"Patched {gradle_file} with versionCode offset {offset}.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream_dir", type=Path, help="Path to checked-out upstream repo")
    args = parser.parse_args(argv)
    patch_app_gradle(args.upstream_dir)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
