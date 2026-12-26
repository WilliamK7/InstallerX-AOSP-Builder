"""Unit tests for the InstallerX AOSP Builder pipeline scripts."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest


SCRIPTS_DIR = Path(__file__).resolve().parent.parent / ".github" / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import bot  # noqa: E402
import common  # noqa: E402
import deliver  # noqa: E402
import detect  # noqa: E402
import patch_gradle  # noqa: E402
import sdk_preflight  # noqa: E402
import verify_apk  # noqa: E402


class FakeGitHubClient:
    """In-memory stub implementing the GitHubClient methods used by detect.py and deliver.py."""

    def __init__(
        self,
        releases: list[dict] | None = None,
        tag_shas: dict[str, str] | None = None,
        state: dict | None = None,
        run_artifacts: dict[int, list[dict]] | None = None,
    ) -> None:
        self._releases = releases or []
        self._tag_shas = tag_shas or {}
        self.state = state if state is not None else common.default_state()
        self._run_artifacts = run_artifacts or {}
        self.deleted_artifact_ids: list[int] = []
        self.state_commits: list[str] = []

    def list_releases(self, repo: str, per_page: int = 30, max_pages: int = 3) -> list[dict]:
        return list(self._releases)

    def resolve_tag_to_sha(self, repo: str, tag: str) -> str:
        if tag not in self._tag_shas:
            raise common.GitHubAPIError(404, f"Tag {tag} not found")
        return self._tag_shas[tag]

    def get_release_by_tag(self, repo: str, tag: str) -> dict | None:
        for rel in self._releases:
            if rel.get("tag_name") == tag and not rel.get("draft"):
                return rel
        return None

    def get_release_by_id(self, repo: str, release_id: int) -> dict | None:
        for rel in self._releases:
            if int(rel.get("id") or 0) == int(release_id) and not rel.get("draft"):
                return rel
        return None

    def get_state(self, repo: str, branch: str, path: str = common.STATE_PATH) -> tuple[dict, str | None]:
        return common.normalize_state(self.state), "blobsha"

    def update_state(self, repo: str, branch: str, mutator, message: str, **kwargs):
        updated = mutator(common.normalize_state(self.state))
        if updated is None:
            return None
        self.state = common.normalize_state(updated)
        self.state_commits.append(message)
        return self.state

    def list_run_artifacts(self, repo: str, run_id: int) -> list[dict]:
        return list(self._run_artifacts.get(int(run_id), []))

    def delete_artifact(self, repo: str, artifact_id: int) -> bool:
        self.deleted_artifact_ids.append(int(artifact_id))
        return True


class ValidationTests(unittest.TestCase):
    def test_tag_validation_allows_standard_tags_and_blocks_injection(self) -> None:
        self.assertEqual(common.validate_tag("26.12.4c51e23"), "26.12.4c51e23")
        self.assertEqual(common.validate_tag("26.09"), "26.09")
        self.assertEqual(common.validate_tag("v2.3.2"), "v2.3.2")
        for bad in ("", "../evil", "a/b", "tag;rm -rf /", "$(whoami)", "-flag", "a b"):
            with self.assertRaises(ValueError):
                common.validate_tag(bad)

    def test_flavor_fallback_handles_all_digit_preview_hash(self) -> None:
        self.assertEqual(common.infer_flavor_from_tag("26.09"), "Stable")
        self.assertEqual(common.infer_flavor_from_tag("26.05.01"), "Stable")
        self.assertEqual(common.infer_flavor_from_tag("v2.3.2"), "Stable")
        self.assertEqual(common.infer_flavor_from_tag("26.12.1234567"), "Preview")
        self.assertEqual(common.infer_flavor_from_tag("26.12.4c51e23"), "Preview")

    def test_apk_filename_validation(self) -> None:
        self.assertEqual(
            common.make_apk_filename("26.12.4c51e23"),
            "InstallerX-AOSP-26.12.4c51e23.apk",
        )
        for bad in ('evil".apk', "../a.apk", "a\r\nb.apk", "noext"):
            with self.assertRaises(ValueError):
                common.validate_apk_filename(bad)


class DetectTests(unittest.TestCase):
    SHA_A = "a" * 40
    SHA_B = "b" * 40

    def test_bootstrap_picks_only_single_newest_by_published_at(self) -> None:
        releases = [
            {
                "id": 10,
                "tag_name": "26.09",
                "draft": False,
                "prerelease": False,
                "created_at": "2026-09-30T04:00:00Z",
                "published_at": "2026-09-30T05:00:00Z",
                "html_url": "https://example.test/26.09",
            },
            {
                "id": 20,
                "tag_name": "26.12.4c51e23",
                "draft": False,
                "prerelease": True,
                "created_at": "2026-12-15T15:33:25Z",
                "published_at": "2026-12-15T16:16:35Z",
                "html_url": "https://example.test/26.12.4c51e23",
            },
            {
                "id": 30,
                "tag_name": "26.12-draft",
                "draft": True,
                "prerelease": False,
                "created_at": "2026-12-20T00:00:00Z",
                "published_at": "2026-12-20T00:00:00Z",
            },
        ]
        client = FakeGitHubClient(releases, {"26.09": self.SHA_A, "26.12.4c51e23": self.SHA_B})
        res = detect.select_target(client, common.default_state())
        self.assertEqual(res["should_build"], "true")
        self.assertEqual(res["tag"], "26.12.4c51e23")
        self.assertEqual(res["sha"], self.SHA_B)
        self.assertEqual(res["flavor"], "Preview")
        self.assertEqual(res["enforce_monotonic"], "true")

    def test_published_stable_draft_with_older_created_at_is_detected(self) -> None:
        state = common.default_state()
        state["latestVersionCode"] = 1000001648
        state["processed"] = [
            {
                "releaseId": 20,
                "tag": "26.12.4c51e23",
                "sha": self.SHA_B,
                "flavor": "Preview",
                "publishedAt": "2026-12-15T16:16:35Z",
                "deliveredAt": "2026-12-15T17:00:00Z",
            }
        ]
        releases = [
            {
                "id": 20,
                "tag_name": "26.12.4c51e23",
                "draft": False,
                "prerelease": True,
                "created_at": "2026-12-15T15:33:25Z",
                "published_at": "2026-12-15T16:16:35Z",
            },
            {
                "id": 25,
                "tag_name": "26.12",
                "draft": False,
                "prerelease": False,
                "created_at": "2026-12-14T10:00:00Z",
                "published_at": "2026-12-20T08:00:00Z",
            },
        ]
        client = FakeGitHubClient(releases, {"26.12.4c51e23": self.SHA_B, "26.12": self.SHA_B})
        res = detect.select_target(client, state)
        self.assertEqual(res["should_build"], "true")
        self.assertEqual(res["tag"], "26.12")
        self.assertEqual(res["flavor"], "Stable")

    def test_up_to_date_triggers_keepalive_after_35_days(self) -> None:
        state = common.default_state()
        state["lastCheckedAt"] = "2026-11-01T00:00:00Z"
        state["processed"] = [
            {
                "releaseId": 20,
                "tag": "26.12.4c51e23",
                "sha": self.SHA_B,
                "flavor": "Preview",
                "publishedAt": "2026-11-01T00:00:00Z",
                "deliveredAt": "2026-11-01T00:00:00Z",
            }
        ]
        releases = [
            {
                "id": 20,
                "tag_name": "26.12.4c51e23",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-11-01T00:00:00Z",
            }
        ]
        client = FakeGitHubClient(releases, {"26.12.4c51e23": self.SHA_B})
        res_early = detect.select_target(
            client,
            state,
            now=datetime(2026, 11, 20, tzinfo=timezone.utc),
        )
        self.assertEqual(res_early["should_build"], "false")
        self.assertEqual(res_early["needs_keepalive"], "false")

        res_due = detect.select_target(
            client,
            state,
            now=datetime(2026, 12, 10, tzinfo=timezone.utc),
        )
        self.assertEqual(res_due["should_build"], "false")
        self.assertEqual(res_due["needs_keepalive"], "true")

    def test_manual_historical_ref_respects_force_for_monotonic_check(self) -> None:
        state = common.default_state()
        state["latestVersionCode"] = 1000001648
        state["processed"] = [
            {
                "releaseId": 20,
                "tag": "26.12.4c51e23",
                "sha": self.SHA_B,
                "flavor": "Preview",
                "publishedAt": "2026-12-15T16:16:35Z",
                "deliveredAt": "2026-12-15T17:00:00Z",
            }
        ]
        releases = [
            {
                "id": 10,
                "tag_name": "26.09",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-09-30T05:00:00Z",
            }
        ]
        client = FakeGitHubClient(releases, {"26.09": self.SHA_A})

        # Without force=true, manual older tag must keep downgrade protection active.
        res_safe = detect.select_target(client, state, input_ref="26.09", force=False)
        self.assertEqual(res_safe["should_build"], "true")
        self.assertEqual(res_safe["update_state"], "false")
        self.assertEqual(res_safe["enforce_monotonic"], "true")

        # With force=true, monotonic downgrade check is explicitly disabled.
        res_forced = detect.select_target(client, state, input_ref="26.09", force=True)
        self.assertEqual(res_forced["should_build"], "true")
        self.assertEqual(res_forced["update_state"], "false")
        self.assertEqual(res_forced["enforce_monotonic"], "false")


class PatchGradleTests(unittest.TestCase):
    def test_patch_gradle_replaces_exact_version_code_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            app_dir.mkdir()
            gradle = app_dir / "build.gradle.kts"
            gradle.write_text(
                'android {\n'
                '    defaultConfig {\n'
                '        applicationId = project.findProperty("APP_ID") as String? ?: "com.rosan.installer.x.revived"\n'
                '        versionCode = project.getGitCommitCount()\n'
                '        versionName = project.getBaseVersionName()\n'
                '    }\n'
                '}\n',
                encoding="utf-8",
            )
            patch_gradle.patch_app_gradle(root)
            updated = gradle.read_text(encoding="utf-8")
            self.assertIn("        versionCode = 1000000000 + project.getGitCommitCount()", updated)

    def test_patch_gradle_rejects_unsupported_legacy_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app_dir = root / "app"
            app_dir.mkdir()
            (app_dir / "build.gradle.kts").write_text(
                'applicationId = project.findProperty("APP_ID")\nversionCode = BuildConfig.VERSION_CODE\n',
                encoding="utf-8",
            )
            with self.assertRaises(RuntimeError):
                patch_gradle.patch_app_gradle(root)

    def test_patch_gradle_rejects_unexpected_keystore_properties(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "keystore.properties").write_text("storeFile=bad.jks\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                patch_gradle.patch_app_gradle(root)


class VerifyApkTests(unittest.TestCase):
    SHA = "4c51e23f168384750a591a14038b8961268db32f"

    def test_validate_preview_and_stable_branches(self) -> None:
        preview_badging = verify_apk.parse_badging(
            "package: name='com.android.packageinstaller' versionCode='1000001648' "
            "versionName='26.12.4c51e23' platformBuildVersionName='17'\n"
            "sdkVersion:'26'\n"
            "targetSdkVersion:'37'\n"
        )
        self.assertEqual(preview_badging["packageName"], "com.android.packageinstaller")
        self.assertEqual(preview_badging["versionCode"], 1000001648)
        self.assertEqual(preview_badging["minSdk"], 26)

        # Cross-month Preview tag (27.01.4c51e23) with commit-date versionName (26.12.4c51e23) passes.
        verify_apk.validate_apk_metadata(
            preview_badging,
            tag="27.01.4c51e23",
            sha=self.SHA,
            flavor="Preview",
            expected_version_code=1000001648,
            latest_version_code=1000001648,
            enforce_monotonic=True,
        )

        # Stable branch: exact tag match passes, mismatch fails.
        stable_badging = dict(preview_badging, versionName="26.09")
        verify_apk.validate_apk_metadata(
            stable_badging,
            tag="26.09",
            sha=self.SHA,
            flavor="Stable",
            expected_version_code=1000001648,
        )
        with self.assertRaises(RuntimeError):
            verify_apk.validate_apk_metadata(
                dict(stable_badging, versionName="26.09.4c51e23"),
                tag="26.09",
                sha=self.SHA,
                flavor="Stable",
                expected_version_code=1000001648,
            )

        # Downgrade fails when enforce_monotonic=True.
        with self.assertRaises(RuntimeError):
            verify_apk.validate_apk_metadata(
                preview_badging,
                tag="26.12.4c51e23",
                sha=self.SHA,
                flavor="Preview",
                expected_version_code=1000001648,
                latest_version_code=1000001649,
                enforce_monotonic=True,
            )

        # Unknown git hash fallback must be rejected.
        with self.assertRaises(RuntimeError):
            verify_apk.validate_apk_metadata(
                dict(preview_badging, versionName="26.12.unknown"),
                tag="26.12.4c51e23",
                sha=self.SHA,
                flavor="Preview",
                expected_version_code=1000001648,
            )

    def test_parse_cert_digests(self) -> None:
        out = (
            "Verified using v2 scheme (APK Signature Scheme v2): true\n"
            "Signer #1 certificate SHA-256 digest: " + "AB" * 32 + "\n"
            "Signer #1 certificate SHA-256 digest: " + "ab" * 32 + "\n"
        )
        self.assertEqual(verify_apk.parse_cert_digests(out), ["ab" * 32])


class DeliverAndResilienceTests(unittest.TestCase):
    SHA_A = "a" * 40
    SHA_B = "b" * 40

    def test_caption_stays_strictly_within_1024_chars(self) -> None:
        caption = deliver.build_caption(
            tag="26.12.4c51e23",
            flavor="Preview",
            version_name="26.12.4c51e23",
            version_code=1000001648,
            sha="4c51e23" + "0" * 33,
            html_url="https://github.com/wxxsfxyzm/InstallerX-Revived/releases/tag/26.12.4c51e23",
            release_body="## 更新日志\n" + ("- 修复若干问题与优化界面体验\n" * 120),
        )
        self.assertLessEqual(len(caption), bot.MAX_CAPTION_LENGTH)
        self.assertTrue(caption.endswith("…"))

    def test_multi_stage_alert_dedup_targeted_clear_and_keepalive(self) -> None:
        state = common.default_state()
        client = FakeGitHubClient(state=state)
        sent: list[str] = []

        # Build failure alert sent once
        r1 = deliver.handle_alert_failure(
            client,
            repo="owner/repo",
            branch="main",
            tag="26.12.4c51e23",
            sha=self.SHA_A,
            stage="build",
            force=False,
            run_url="https://example.test/run/1",
            now=datetime(2026, 11, 1, tzinfo=timezone.utc),
            send_fn=sent.append,
        )
        self.assertEqual(r1, "sent")
        self.assertEqual(len(sent), 1)

        # Alternating verify failure also alerts once, without erasing build alert
        r2 = deliver.handle_alert_failure(
            client,
            repo="owner/repo",
            branch="main",
            tag="26.12.4c51e23",
            sha=self.SHA_A,
            stage="verify",
            force=False,
            run_url="https://example.test/run/2",
            now=datetime(2026, 11, 2, tzinfo=timezone.utc),
            send_fn=sent.append,
        )
        self.assertEqual(r2, "sent")
        self.assertEqual(len(sent), 2)

        # Subsequent build failure is STILL deduplicated even after verify failure!
        r3 = deliver.handle_alert_failure(
            client,
            repo="owner/repo",
            branch="main",
            tag="26.12.4c51e23",
            sha=self.SHA_A,
            stage="build",
            force=False,
            run_url="https://example.test/run/3",
            now=datetime(2026, 11, 3, tzinfo=timezone.utc),
            send_fn=sent.append,
        )
        self.assertEqual(r3, "suppressed")
        self.assertEqual(len(sent), 2)

        # After >= 35 days of ongoing failure, suppressed alert triggers keepalive heartbeat!
        r4 = deliver.handle_alert_failure(
            client,
            repo="owner/repo",
            branch="main",
            tag="26.12.4c51e23",
            sha=self.SHA_A,
            stage="build",
            force=False,
            run_url="https://example.test/run/4",
            now=datetime(2026, 12, 15, tzinfo=timezone.utc),
            send_fn=sent.append,
        )
        self.assertEqual(r4, "suppressed_with_keepalive")
        self.assertEqual(len(sent), 2)
        self.assertEqual(client.state["lastCheckedAt"], "2026-12-15T00:00:00Z")

        # Delivering a DIFFERENT version (SHA_B) must NOT clear unresolved SHA_A alerts
        updated_other = deliver.apply_delivered_state(
            common.normalize_state(client.state),
            release_id=99,
            tag="26.09",
            sha=self.SHA_B,
            flavor="Stable",
            prerelease=False,
            published_at="2026-09-30T05:00:00Z",
            version_name="26.09",
            version_code=1000001500,
            apk_sha256="1" * 64,
            cert_sha256="2" * 64,
            telegram_message_id=77,
            update_processed=False,
            now_iso="2026-12-16T00:00:00Z",
        )
        self.assertEqual(len(updated_other["alerts"]), 2)

        # Delivering SHA_A clears SHA_A alerts
        updated_resolved = deliver.apply_delivered_state(
            updated_other,
            release_id=20,
            tag="26.12.4c51e23",
            sha=self.SHA_A,
            flavor="Preview",
            prerelease=True,
            published_at="2026-12-15T16:16:35Z",
            version_name="26.12.4c51e23",
            version_code=1000001648,
            apk_sha256="1" * 64,
            cert_sha256="2" * 64,
            telegram_message_id=99,
            update_processed=True,
            now_iso="2026-12-17T00:00:00Z",
        )
        self.assertEqual(updated_resolved["alerts"], [])
        self.assertEqual(updated_resolved["latestVersionCode"], 1000001648)

    def test_pre_send_live_state_check_blocks_stale_rerun_duplicates_superseded_and_downgrades(self) -> None:
        live = common.default_state()
        live["latestVersionCode"] = 1000001650
        live["processed"] = [
            {
                "releaseId": 25,
                "tag": "26.12",
                "sha": self.SHA_A,
                "flavor": "Stable",
                "publishedAt": "2026-12-20T08:00:00Z",
            }
        ]
        # Exact duplicate re-run is skipped cleanly
        skip_dup = deliver.check_live_state_before_delivery(
            live,
            release_id=25,
            tag="26.12",
            sha=self.SHA_A,
            flavor="Stable",
            version_code=1000001650,
            published_at="2026-12-20T08:00:00Z",
            update_processed=True,
            enforce_monotonic=True,
            force=False,
        )
        self.assertIsNotNone(skip_dup)

        # Superseded earlier Preview on the SAME commit (same versionCode!) is skipped cleanly
        skip_superseded = deliver.check_live_state_before_delivery(
            live,
            release_id=20,
            tag="26.12.4c51e23",
            sha=self.SHA_A,
            flavor="Preview",
            version_code=1000001650,
            published_at="2026-12-15T16:16:35Z",
            update_processed=True,
            enforce_monotonic=True,
            force=False,
        )
        self.assertIsNotNone(skip_superseded)
        self.assertIn("watermark", skip_superseded)

        # Older versionCode re-run is blocked
        with self.assertRaises(RuntimeError):
            deliver.check_live_state_before_delivery(
                live,
                release_id=19,
                tag="26.12.old",
                sha=self.SHA_B,
                flavor="Preview",
                version_code=1000001640,
                published_at="2026-12-21T00:00:00Z",
                update_processed=True,
                enforce_monotonic=True,
                force=False,
            )

    def test_delete_trusted_run_artifacts_scoped_to_current_run_and_name(self) -> None:
        client = FakeGitHubClient(
            run_artifacts={
                500: [
                    {"id": 11, "name": "apk-transfer-500", "expired": False},
                    {"id": 12, "name": "other-artifact", "expired": False},
                    {"id": 13, "name": "apk-transfer-500-stale", "expired": False},
                ],
                501: [
                    {"id": 99, "name": "apk-transfer-501", "expired": False},
                ],
            }
        )
        deleted = deliver.delete_trusted_run_artifacts(client, "owner/repo", run_id=500)
        self.assertEqual(deleted, [11])
        self.assertEqual(client.deleted_artifact_ids, [11])

    def test_fetch_matching_release_notes_checks_immutable_id_and_tag(self) -> None:
        client = FakeGitHubClient(
            releases=[
                {"id": 20, "tag_name": "26.12.4c51e23", "draft": False, "body": "Real notes"},
                {"id": 21, "tag_name": "26.12.other", "draft": False, "body": "Wrong tag notes"},
            ]
        )
        self.assertEqual(
            deliver.fetch_matching_release_notes(client, "up/repo", release_id=20, tag="26.12.4c51e23"),
            "Real notes",
        )
        self.assertEqual(
            deliver.fetch_matching_release_notes(client, "up/repo", release_id=21, tag="26.12.4c51e23"),
            "",
        )

    def test_update_state_retries_transient_get_and_put_errors_and_respects_retry_after(self) -> None:
        sleeps: list[float] = []

        class FlakyClient(common.GitHubClient):
            def __init__(self) -> None:
                super().__init__(token="tok", sleep_fn=sleeps.append)
                self.calls = 0

            def request_json(self, method: str, path: str, payload=None):
                self.calls += 1
                if self.calls == 1:
                    raise common.GitHubAPIError(None, "transient GET timeout")
                if method == "GET":
                    import base64, json
                    raw = json.dumps(common.default_state()).encode("utf-8")
                    return {"encoding": "base64", "content": base64.b64encode(raw).decode("ascii"), "sha": "abc"}
                if self.calls == 3:
                    raise common.GitHubAPIError(429, "rate limited", retry_after=12.0)
                return {"content": {"sha": "def"}}

        flaky = FlakyClient()
        res = flaky.update_state(
            "owner/repo",
            "main",
            lambda st: {**st, "lastCheckedAt": "2026-12-26T12:00:00Z"},
            message="test retry",
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["lastCheckedAt"], "2026-12-26T12:00:00Z")
        self.assertEqual(flaky.calls, 5)
        self.assertEqual(sleeps, [2.0, 12.0])

    def test_sdk_preflight_parses_non_default_upstream_build_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bc = root / "build-plugins" / "src" / "main" / "kotlin" / "BuildConfig.kt"
            bc.parent.mkdir(parents=True)
            bc.write_text("const val COMPILE_SDK = 38\nconst val COMPILE_SDK_MINOR = 1\n", encoding="utf-8")
            ag = root / "app" / "build.gradle.kts"
            ag.parent.mkdir(parents=True)
            ag.write_text('private val minApksignerBuildTools = "38.0.1"\n', encoding="utf-8")
            self.assertEqual(sdk_preflight.detect_sdk_requirements(root), ("android-38.1", "38.0.1"))

            # Minor == 0 yields android-39 without dot suffix
            bc.write_text("const val COMPILE_SDK = 39\nconst val COMPILE_SDK_MINOR = 0\n", encoding="utf-8")
            self.assertEqual(sdk_preflight.detect_sdk_requirements(root), ("android-39", "38.0.1"))

    def test_bot_token_redaction(self) -> None:
        secret = "123456:ABCDEF_secret_token"
        self.assertEqual(
            bot.redact_token(f"Failed calling https://api.telegram.org/bot{secret}/sendDocument", secret),
            "Failed calling https://api.telegram.org/bot[redacted]/sendDocument",
        )


if __name__ == "__main__":
    unittest.main()
