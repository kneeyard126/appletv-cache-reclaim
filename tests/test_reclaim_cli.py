"""Offline unit tests for appletv-cache-reclaim CLI, templates, signing, and Skill metadata."""

from __future__ import annotations

import io
import json
import plistlib
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cli import tvos_cache_reclaim as cli  # noqa: E402


class TestWaveConfigAndPlan(unittest.TestCase):
    def test_default_multi_wave_plan_respects_cooldown_and_floors(self) -> None:
        plan = cli.build_wave_plan("multi")
        self.assertEqual(len(plan), 4)
        self.assertEqual([w.mode for w in plan], ["temp", "temp", "caches", "temp"])
        for w in plan:
            self.assertGreaterEqual(w.floor_mib, cli.MIN_FLOOR_MIB)
            self.assertGreaterEqual(w.pause_mib, w.floor_mib + cli.MIN_PAUSE_MARGIN_MIB)
            self.assertEqual(w.cooldown_s, 75)

    def test_strict_validation_rejects_unsafe_lower_and_upper_bounds(self) -> None:
        with self.assertRaises(cli.ReclaimError):
            cli.validate_wave_config(cli.WaveConfig(name="bad", floor_mib=64, pause_mib=256), strict=True)
        with self.assertRaises(cli.ReclaimError):
            cli.validate_wave_config(cli.WaveConfig(name="bad", floor_mib=160, pause_mib=200), strict=True)
        with self.assertRaises(cli.ReclaimError):
            cli.validate_wave_config(cli.WaveConfig(name="overflow", floor_mib=999999, pause_mib=1000500), strict=True)
        with self.assertRaises(cli.ReclaimError):
            cli.validate_wave_config(cli.WaveConfig(name="overflow-pause", floor_mib=160, pause_mib=999999), strict=True)
        with self.assertRaises(cli.ReclaimError):
            cli.validate_wave_config(cli.WaveConfig(name="bad", cooldown_s=5), strict=True)
        with self.assertRaises(cli.ReclaimError):
            cli.validate_wave_config(cli.WaveConfig(name="bad", mode="invalid"), strict=True)

    def test_non_strict_clamping_enforces_hard_safety_bounds(self) -> None:
        clamped = cli.validate_wave_config(
            cli.WaveConfig(name="clamped", floor_mib=10, pause_mib=20, cooldown_s=3, max_waves=999),
            strict=False,
        )
        self.assertEqual(clamped.floor_mib, 128)
        self.assertEqual(clamped.pause_mib, 192)
        self.assertEqual(clamped.cooldown_s, 15)
        self.assertEqual(clamped.max_waves, 100)

        upper = cli.validate_wave_config(
            cli.WaveConfig(name="upper", floor_mib=999999, pause_mib=999999),
            strict=False,
        )
        self.assertEqual(upper.floor_mib, cli.MAX_FLOOR_MIB)
        self.assertEqual(upper.pause_mib, cli.MAX_PAUSE_MIB)

    def test_wave_env_includes_cli_authorization_and_run_id(self) -> None:
        cfg = cli.WaveConfig(name="w1")
        env = cfg.to_env(run_id="w1-abc12345", authorized=True)
        self.assertEqual(env["RECLAIM_AUTHORIZED"], "1")
        self.assertEqual(env["RECLAIM_RUN_ID"], "w1-abc12345")


class TestInfoPlistAndSigningHelpers(unittest.TestCase):
    def test_renders_valid_tvos_plist_without_placeholders(self) -> None:
        rendered = cli.render_info_plist(
            REPO_ROOT / "app" / "Info.plist.template",
            bundle_id="com.example.appletv.cachereclaim",
            display_name="CacheReclaim",
            executable_name="TVStorageReclaim",
            min_os_version="16.0",
            sdk_version="26.2",
            sdk_name="appletvos26.2",
        )
        self.assertNotIn("{{", rendered)
        parsed = plistlib.loads(rendered.encode("utf-8"))
        self.assertEqual(parsed["CFBundleIdentifier"], "com.example.appletv.cachereclaim")
        self.assertEqual(parsed["DTPlatformName"], "appletvos")
        self.assertEqual(parsed["DTSDKName"], "appletvos26.2")
        self.assertEqual(parsed["UIDeviceFamily"], [3])
        self.assertNotIn("LSRequiresIPhoneOS", parsed)
        self.assertEqual(parsed["CFBundleIcons"]["CFBundlePrimaryIcon"], "App Icon")

    def test_rejects_invalid_bundle_id(self) -> None:
        with self.assertRaises(cli.ReclaimError):
            cli.render_info_plist(
                REPO_ROOT / "app" / "Info.plist.template",
                bundle_id="not_a_bundle_id",
                display_name="CacheReclaim",
                executable_name="TVStorageReclaim",
                min_os_version="16.0",
                sdk_version="26.2",
                sdk_name="appletvos26.2",
            )

    def test_derive_signing_entitlements_wildcard_and_mismatch(self) -> None:
        profile = {
            "Entitlements": {
                "application-identifier": "TEAM123456.*",
                "com.apple.developer.team-identifier": "TEAM123456",
                "get-task-allow": True,
                "keychain-access-groups": ["TEAM123456.*"],
            }
        }
        ent = cli.derive_signing_entitlements(profile, "com.example.appletv.cachereclaim")
        self.assertEqual(ent["application-identifier"], "TEAM123456.com.example.appletv.cachereclaim")
        self.assertEqual(ent["keychain-access-groups"], ["TEAM123456.com.example.appletv.cachereclaim"])

        exact_profile = {
            "Entitlements": {
                "application-identifier": "TEAM123456.com.other.app",
            }
        }
        with self.assertRaises(cli.ReclaimError):
            cli.derive_signing_entitlements(exact_profile, "com.example.appletv.cachereclaim")

    def test_resolve_installable_app_unpacks_ipa_and_reads_bundle_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ipa_path = root / "signed.ipa"
            plist_bytes = plistlib.dumps({"CFBundleIdentifier": "com.example.appletv.cachereclaim"})
            with zipfile.ZipFile(ipa_path, "w") as zf:
                zf.writestr("Payload/TVStorageReclaim.app/Info.plist", plist_bytes)
                zf.writestr("Payload/TVStorageReclaim.app/TVStorageReclaim", b"bin")

            app_bundle, bid = cli.resolve_installable_app(ipa_path, root / "unpacked")
            self.assertEqual(app_bundle.name, "TVStorageReclaim.app")
            self.assertEqual(bid, "com.example.appletv.cachereclaim")


class TestBackupManifestAndSafetyGate(unittest.TestCase):
    def test_manifest_creation_verification_device_binding_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Stale unrelated file outside selected bundles must NOT be counted
            (root / "unrelated.txt").write_bytes(b"stale")
            (root / "com.example.app" / "Library" / "Preferences").mkdir(parents=True)
            (root / "com.example.app" / "Library" / "Caches").mkdir(parents=True)
            pref = root / "com.example.app" / "Library" / "Preferences" / "prefs.plist"
            save = root / "com.example.app" / "Library" / "Caches" / "save.dat"
            big = root / "com.example.app" / "Library" / "Caches" / "huge.img"
            pref.write_bytes(b"plist-bytes-123")
            save.write_bytes(b"important-save-data")
            big.write_bytes(b"excluded-large-image")

            manifest = cli.create_backup_manifest(
                root,
                bundles=["com.example.app"],
                device_identifier="devhash-aaaa1111",
                source="Library/Caches",
                exclude_globs=["*.img"],
            )
            self.assertEqual(manifest["file_count"], 2)
            self.assertEqual(manifest["source"], "Library/Caches")
            self.assertEqual(manifest["device_identifier"], "devhash-aaaa1111")
            manifest_path = root / "manifest.json"

            ok, report = cli.verify_backup_manifest(manifest_path, expected_device_identifier="devhash-aaaa1111")
            self.assertTrue(ok)
            self.assertEqual(report["matched"], 2)
            self.assertEqual(report["source"], "Library/Caches")

            # Wrong Apple TV device must be rejected!
            ok_wrong_dev, _ = cli.verify_backup_manifest(manifest_path, expected_device_identifier="devhash-bbbb2222")
            self.assertFalse(ok_wrong_dev)
            with self.assertRaises(cli.ReclaimError):
                cli.enforce_backup_safety_gate(
                    manifest_path, False, expected_device_identifier="devhash-bbbb2222"
                )

            # Tamper a file -> verification and gate MUST fail
            save.write_bytes(b"corrupted-save-data")
            ok2, report2 = cli.verify_backup_manifest(manifest_path)
            self.assertFalse(ok2)
            self.assertEqual(report2["mismatches"][0]["reason"], "SHA256_MISMATCH")
            with self.assertRaises(cli.ReclaimError):
                cli.enforce_backup_safety_gate(manifest_path, False)

            # Delete a file -> verification detects MISSING
            save.unlink()
            ok3, report3 = cli.verify_backup_manifest(manifest_path)
            self.assertFalse(ok3)
            self.assertEqual(report3["mismatches"][0]["reason"], "MISSING")

    def test_empty_backup_manifest_rejected_by_safety_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "com.example.app").mkdir()
            cli.create_backup_manifest(root, bundles=["com.example.app"])
            with self.assertRaises(cli.ReclaimError):
                cli.enforce_backup_safety_gate(root / "manifest.json", False)

    def test_safety_gate_blocks_without_manifest_or_ack(self) -> None:
        with self.assertRaises(cli.ReclaimError):
            cli.enforce_backup_safety_gate(None, False)

        ack = cli.enforce_backup_safety_gate(None, True)
        self.assertEqual(ack["gate"], "ACKNOWLEDGED_NO_BACKUP")
        self.assertIn("warning", ack)


class TestStatusParserAndDryRunCLI(unittest.TestCase):
    def test_parse_reclaim_status_filters_by_run_id_and_handles_failure(self) -> None:
        sample = "\n".join(
            [
                "[19:50:00] RECLAIM_DONE run_id=old-run mode=temp waves=1 peak_alloc=5.000 GB | BEFORE=6.000 GB | AFTER=10.000 GB | NET_GAIN=4.000 GB",
                "[19:51:00] START run_id=new-run mode=temp pause=256MiB floor=160MiB cooldown=75s max_waves=24 avail=10.000 GB",
                "[19:51:40] REBOUND run_id=new-run wave=2 after=34s avail=1.900 GB (+1.650 GB) alloc=22.100 GB",
                "[19:52:45] RECLAIM_DONE run_id=new-run mode=temp waves=2 peak_alloc=29.041 GB | BEFORE=20.879 GB | AFTER=29.400 GB | NET_GAIN=8.521 GB",
            ]
        )
        # Asking for a fresh run_id that has not written yet MUST NOT accept old-run's RECLAIM_DONE
        stale = cli.parse_reclaim_status(sample, expected_run_id="brand-new-run")
        self.assertFalse(stale["done"])
        self.assertIsNone(stale["run_id"])

        parsed = cli.parse_reclaim_status(sample, expected_run_id="new-run")
        self.assertTrue(parsed["done"])
        self.assertFalse(parsed["failed"])
        self.assertEqual(parsed["waves"], 2)
        self.assertAlmostEqual(parsed["net_gain_gb"], 8.521, places=3)

        failed_text = "[19:53:00] RECLAIM_FAILED run_id=err-run mode=temp waves=0 peak_alloc=0.500 GB | BEFORE=10.000 GB | AFTER=10.000 GB | reason=write_errno_5"
        failed = cli.parse_reclaim_status(failed_text, expected_run_id="err-run")
        self.assertTrue(failed["failed"])
        self.assertFalse(failed["done"])
        self.assertEqual(failed["failure_reason"], "write_errno_5")

    def test_summarize_storage_delta(self) -> None:
        before = {
            "amount_data_available_bytes": 5_947_473_920,
            "total_data_available_bytes": 41_073_942_528,
        }
        after = {
            "amount_data_available_bytes": 29_257_592_832,
            "total_data_available_bytes": 42_226_286_592,
        }
        delta = cli.summarize_storage_delta(before, after)
        self.assertAlmostEqual(delta["reclaimed_gb"], 23.310, places=3)
        self.assertAlmostEqual(delta["before_purgeable_gap_gb"], 35.126, places=3)
        self.assertAlmostEqual(delta["after_purgeable_gap_gb"], 12.969, places=3)

    def test_cli_reclaim_dry_run_validates_app_bundle_id_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "com.example.app").mkdir()
            (root / "com.example.app" / "prefs.plist").write_bytes(b"ok")
            cli.create_backup_manifest(root, bundles=["com.example.app"])

            app_dir = root / "TVStorageReclaim.app"
            app_dir.mkdir()
            (app_dir / "Info.plist").write_bytes(
                plistlib.dumps({"CFBundleIdentifier": "com.example.appletv.cachereclaim"})
            )

            # Matching bundle ID passes dry-run
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(
                    [
                        "reclaim",
                        "--device",
                        "Test-AppleTV",
                        "--app",
                        str(app_dir),
                        "--bundle-id",
                        "com.example.appletv.cachereclaim",
                        "--backup-manifest",
                        str(root / "manifest.json"),
                        "--waves-preset",
                        "multi",
                        "--pause-mib",
                        "256",
                        "--floor-mib",
                        "160",
                        "--cooldown-s",
                        "75",
                        "--reboot",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["safety_gate"]["gate"], "BACKUP_MANIFEST_VERIFIED")
            self.assertEqual(len(payload["waves"]), 4)

            # Mismatched bundle ID MUST fail with rc=2!
            rc_mismatch = cli.main(
                [
                    "reclaim",
                    "--device",
                    "Test-AppleTV",
                    "--app",
                    str(app_dir),
                    "--bundle-id",
                    "com.unrelated.victim.app",
                    "--backup-manifest",
                    str(root / "manifest.json"),
                    "--dry-run",
                ]
            )
            self.assertEqual(rc_mismatch, 2)

    def test_cli_reclaim_blocks_without_backup_gate(self) -> None:
        rc = cli.main(
            [
                "reclaim",
                "--device",
                "Test-AppleTV",
                "--dry-run",
            ]
        )
        self.assertEqual(rc, 2)

    def test_cli_help_formats_cleanly_for_all_subcommands(self) -> None:
        parser = cli.build_parser()
        root_help = parser.format_help()
        self.assertIn("tvos_cache_reclaim", root_help)
        self.assertIn("100% Apple-public APIs", root_help)
        self.assertNotIn("100%%", root_help)
        for subcmd in ("audit", "backup", "build", "reclaim", "verify"):
            buf = io.StringIO()
            with self.assertRaises(SystemExit) as cm:
                with redirect_stdout(buf):
                    parser.parse_args([subcmd, "--help"])
            self.assertEqual(cm.exception.code, 0)
            self.assertNotIn("100%%", buf.getvalue())


class TestSkillMetadata(unittest.TestCase):
    def test_skill_frontmatter_present_in_root_and_subdir(self) -> None:
        for rel in ("SKILL.md", "skills/appletv-cache-reclaim/SKILL.md"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertTrue(text.startswith("---\n"), f"{rel} missing YAML frontmatter start")
            parts = text.split("---\n", 2)
            self.assertGreaterEqual(len(parts), 3, f"{rel} missing closing frontmatter delimiter")
            fm = parts[1]
            self.assertIn("name: appletv-cache-reclaim", fm)
            self.assertIn("description:", fm)
            self.assertIn("--cooldown-s 75", text)
            self.assertIn("100% Apple-public APIs", text)


if __name__ == "__main__":
    unittest.main()
