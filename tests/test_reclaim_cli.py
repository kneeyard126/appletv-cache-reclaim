"""Offline unit tests for appletv-cache-reclaim v1.1.0 CLI, templates, signing, batch summaries, and Skill metadata."""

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

import cli as cli_pkg  # noqa: E402
from cli import tvos_cache_reclaim as cli  # noqa: E402


class TestVersionAndWaveConfig(unittest.TestCase):
    def test_package_and_tool_version_1_1_0(self) -> None:
        self.assertEqual(cli_pkg.__version__, "1.1.0")
        self.assertEqual(cli.TOOL_VERSION, "1.1.0")

    def test_default_multi_wave_plan_respects_cooldown_and_floors(self) -> None:
        plan = cli.build_wave_plan("multi")
        self.assertEqual(len(plan), 4)
        self.assertEqual([w.mode for w in plan], ["temp", "temp", "caches", "temp"])
        for w in plan:
            self.assertGreaterEqual(w.floor_mib, cli.MIN_FLOOR_MIB)
            self.assertGreaterEqual(w.pause_mib, w.floor_mib + cli.MIN_PAUSE_MARGIN_MIB)
            self.assertEqual(w.cooldown_s, 75)

    def test_single_wave_plan_and_invalid_preset(self) -> None:
        single = cli.build_wave_plan("single", mode="caches", pause_mib=320, floor_mib=192, cooldown_s=60)
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0].mode, "caches")
        self.assertEqual(single[0].pause_mib, 320)
        with self.assertRaises(cli.ReclaimError):
            cli.build_wave_plan("bogus-preset")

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
        env_unauth = cfg.to_env(run_id="w1-unauth", authorized=False)
        self.assertNotIn("RECLAIM_AUTHORIZED", env_unauth)


class TestInfoPlistSigningAndIncrementalBuildStamps(unittest.TestCase):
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

    def test_derive_signing_entitlements_wildcard_prefix_and_mismatch(self) -> None:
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

        prefix_profile = {
            "Entitlements": {
                "application-identifier": "TEAM123456.com.example.*",
            }
        }
        ent2 = cli.derive_signing_entitlements(prefix_profile, "com.example.appletv.cachereclaim")
        self.assertEqual(ent2["application-identifier"], "TEAM123456.com.example.appletv.cachereclaim")

        exact_profile = {
            "Entitlements": {
                "application-identifier": "TEAM123456.com.other.app",
            }
        }
        with self.assertRaises(cli.ReclaimError):
            cli.derive_signing_entitlements(exact_profile, "com.example.appletv.cachereclaim")

    def test_resolve_installable_app_unpacks_ipa_and_rejects_zip_slip(self) -> None:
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

            evil_ipa = root / "evil.ipa"
            with zipfile.ZipFile(evil_ipa, "w") as zf:
                zf.writestr("../../escape.txt", b"bad")
            with self.assertRaises(cli.ReclaimError):
                cli.resolve_installable_app(evil_ipa, root / "unpacked-evil")

    def test_compute_build_stamps_invalidates_Selectively_on_source_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            icon_f = root / "make_icon.swift"
            main_f = root / "main.m"
            icon_f.write_text("// icon v1\n", encoding="utf-8")
            main_f.write_text("// main v1\n", encoding="utf-8")

            s1 = cli.compute_build_stamps(
                make_icon_path=icon_f,
                main_m_path=main_f,
                min_os="16.0",
                sdk_version="26.2",
                executable_name="TVStorageReclaim",
            )
            # Editing main.m MUST keep assets_stamp identical (Assets.car reused!) while changing binary_stamp
            main_f.write_text("// main v2\n", encoding="utf-8")
            s2 = cli.compute_build_stamps(
                make_icon_path=icon_f,
                main_m_path=main_f,
                min_os="16.0",
                sdk_version="26.2",
                executable_name="TVStorageReclaim",
            )
            self.assertEqual(s1["assets_stamp"], s2["assets_stamp"])
            self.assertNotEqual(s1["binary_stamp"], s2["binary_stamp"])

            # Changing min_os invalidates both stamps
            s3 = cli.compute_build_stamps(
                make_icon_path=icon_f,
                main_m_path=main_f,
                min_os="17.0",
                sdk_version="26.2",
                executable_name="TVStorageReclaim",
            )
            self.assertNotEqual(s2["assets_stamp"], s3["assets_stamp"])
            self.assertNotEqual(s2["binary_stamp"], s3["binary_stamp"])


class TestBatchContainerSummariesAndAuditReport(unittest.TestCase):
    def test_summarize_local_containers_multi_bundle_breakdown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Bundle 1
            (root / "com.app.alpha" / "Library" / "Caches").mkdir(parents=True)
            (root / "com.app.alpha" / "Library" / "Preferences").mkdir(parents=True)
            (root / "com.app.alpha" / "Library" / "Caches" / "shader.bin").write_bytes(b"x" * 4000)
            (root / "com.app.alpha" / "Library" / "Caches" / "skip.img").write_bytes(b"y" * 9000)
            (root / "com.app.alpha" / "Library" / "Preferences" / "p.plist").write_bytes(b"z" * 500)
            # Bundle 2
            (root / "com.app.beta" / "Library" / "Caches").mkdir(parents=True)
            (root / "com.app.beta" / "Library" / "Caches" / "save.dat").write_bytes(b"s" * 2500)

            summary = cli.summarize_local_containers(
                root,
                ["com.app.alpha", "com.app.beta"],
                exclude_globs=["*.img"],
            )
            self.assertEqual(summary["bundle_count"], 2)
            self.assertEqual(summary["batch_file_count"], 3)
            self.assertEqual(summary["batch_total_bytes"], 7000)
            self.assertEqual(summary["batch_caches_bytes"], 6500)
            self.assertEqual(summary["batch_preferences_bytes"], 500)
            self.assertEqual(summary["bundles"][0]["bundle_id"], "com.app.alpha")
            self.assertEqual(summary["bundles"][0]["largest_files"][0]["size_bytes"], 4000)

    def test_parse_devicectl_files_summary_and_batch_aggregation(self) -> None:
        files_json_a = {
            "result": {
                "files": [
                    {"relativePath": "Library/Caches", "isDirectory": True, "size": 0},
                    {"relativePath": "Library/Caches/rom.bin", "isDirectory": False, "size": 3_000_000},
                    {"relativePath": "Library/Preferences/app.plist", "resources": {"isDirectory": False, "fileSize": 1200}},
                    {"relativePath": "Library/HTTPStorages/db.sqlite", "byteSize": 8000},
                ]
            }
        }
        files_json_b = {
            "result": {
                "files": [
                    {"relativePath": "Caches/profile.json", "size": 4500},
                ]
            }
        }
        sum_a = cli.parse_devicectl_files_summary("com.app.a", files_json_a)
        sum_b = cli.parse_devicectl_files_summary("com.app.b", files_json_b)
        self.assertEqual(sum_a["file_count"], 3)
        self.assertEqual(sum_a["caches_bytes"], 3_000_000)
        self.assertEqual(sum_a["preferences_bytes"], 1200)
        self.assertEqual(sum_a["other_bytes"], 8000)

        batch = cli.summarize_batch_containers([sum_a, sum_b])
        self.assertEqual(batch["bundle_count"], 2)
        self.assertEqual(batch["batch_file_count"], 4)
        self.assertEqual(batch["batch_caches_bytes"], 3_004_500)

    def test_build_audit_snapshot_computes_purgeable_gap_and_json_out(self) -> None:
        details = {
            "result": {
                "identifier": "CORE-UUID-1234",
                "deviceProperties": {"name": "Living Room Apple TV", "osVersionNumber": "26.2"},
                "hardwareProperties": {"marketingName": "Apple TV 4K (3rd generation)"},
            }
        }
        apps = {
            "result": {
                "apps": [
                    {"bundleIdentifier": "com.example.one"},
                    {"bundleIdentifier": "com.example.two"},
                ]
            }
        }
        lockdown = {
            "AmountDataAvailable": 6_000_000_000,
            "AmountRestoreAvailable": 35_000_000_000,
            "TotalDataAvailable": 41_000_000_000,
            "TotalDataCapacity": 54_341_648_384,
            "TotalSystemCapacity": 9_381_793_792,
        }
        snap = cli.build_audit_snapshot(details_json=details, apps_json=apps, lockdown_disk=lockdown)
        self.assertEqual(snap["schema_version"], "1.1.0")
        self.assertEqual(snap["installed_app_count"], 2)
        self.assertEqual(snap["purgeable_gap_bytes"], 35_000_000_000)
        self.assertAlmostEqual(snap["purgeable_gap_gb"], 35.0, places=3)

        with tempfile.TemporaryDirectory() as td:
            out_f = Path(td) / "reports" / "audit.json"
            cli.write_json_out(str(out_f), snap)
            loaded = json.loads(out_f.read_text(encoding="utf-8"))
            self.assertEqual(loaded["purgeable_gap_gb"], 35.0)


class TestBackupManifestAndSafetyGate(unittest.TestCase):
    def test_manifest_creation_includes_container_summary_and_tamper_detection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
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
            self.assertEqual(manifest["container_summary"]["bundle_count"], 1)
            self.assertEqual(manifest["container_summary"]["batch_file_count"], 2)
            manifest_path = root / "manifest.json"

            ok, report = cli.verify_backup_manifest(manifest_path, expected_device_identifier="devhash-aaaa1111")
            self.assertTrue(ok)
            self.assertEqual(report["matched"], 2)

            ok_wrong_dev, _ = cli.verify_backup_manifest(manifest_path, expected_device_identifier="devhash-bbbb2222")
            self.assertFalse(ok_wrong_dev)
            with self.assertRaises(cli.ReclaimError):
                cli.enforce_backup_safety_gate(
                    manifest_path, False, expected_device_identifier="devhash-bbbb2222"
                )

            save.write_bytes(b"corrupted-save-data")
            ok2, report2 = cli.verify_backup_manifest(manifest_path)
            self.assertFalse(ok2)
            self.assertEqual(report2["mismatches"][0]["reason"], "SHA256_MISMATCH")

            save.unlink()
            ok3, report3 = cli.verify_backup_manifest(manifest_path)
            self.assertFalse(ok3)
            self.assertEqual(report3["mismatches"][0]["reason"], "MISSING")

    def test_verify_backup_manifest_rejects_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mpath = root / "manifest.json"
            mpath.write_text(
                json.dumps(
                    {
                        "file_count": 1,
                        "files": [{"path": "../outside.txt", "sha256": "0" * 64, "size": 1}],
                    }
                ),
                encoding="utf-8",
            )
            ok, rep = cli.verify_backup_manifest(mpath)
            self.assertFalse(ok)
            self.assertEqual(rep["mismatches"][0]["reason"], "PATH_TRAVERSAL_REJECTED")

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

    def test_extract_device_identity_and_installed_bundles(self) -> None:
        details = {"result": {"identifier": "CORE-1", "hardwareProperties": {"udid": "UDID-XYZ"}}}
        stable, udid = cli.extract_device_identity(details)
        self.assertEqual(stable, "UDID-XYZ")
        self.assertEqual(udid, "UDID-XYZ")

        bundles = cli.extract_installed_bundles(
            {"result": {"apps": [{"bundleIdentifier": "com.b"}, {"bundleIdentifier": "com.a"}, {"bundleIdentifier": "com.b"}]}}
        )
        self.assertEqual(bundles, ["com.a", "com.b"])

    def test_cli_reclaim_dry_run_writes_json_out_and_checks_bundle_mismatch(self) -> None:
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
            plan_json_path = root / "plan.json"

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
                        "--json-out",
                        str(plan_json_path),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertTrue(plan_json_path.is_file())
            payload = json.loads(plan_json_path.read_text(encoding="utf-8"))
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["tool_version"], "1.1.0")
            self.assertEqual(payload["safety_gate"]["gate"], "BACKUP_MANIFEST_VERIFIED")
            self.assertEqual(len(payload["waves"]), 4)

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
        rc = cli.main(["reclaim", "--device", "Test-AppleTV", "--dry-run"])
        self.assertEqual(rc, 2)

    def test_cli_subcommands_accept_json_out_and_incremental_flags(self) -> None:
        parser = cli.build_parser()
        a = parser.parse_args(["audit", "--device", "TV", "--bundle-id", "com.a", "--bundle-id", "com.b", "--json-out", "a.json"])
        self.assertEqual(a.bundle_id, ["com.a", "com.b"])
        self.assertEqual(a.json_out, "a.json")

        b = parser.parse_args(["build", "--out", "./build", "--incremental", "--unsigned", "--json-out", "b.json"])
        self.assertTrue(b.incremental)
        self.assertEqual(b.json_out, "b.json")

        b2 = parser.parse_args(["build", "--output", "./test.ipa", "--unsigned"])
        self.assertEqual(b2.out, "./test.ipa")

        v = parser.parse_args(["verify", "--device", "TV", "--json-out", "v.json"])
        self.assertEqual(v.json_out, "v.json")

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


class TestSkillAndAppSourceInvariants(unittest.TestCase):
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

    def test_bilingual_readmes_have_language_switcher(self) -> None:
        en = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        zh = (REPO_ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
        self.assertIn("README.zh-CN.md", en)
        self.assertIn("README.md", zh)
        self.assertIn("--incremental", en)
        self.assertIn("--incremental", zh)

    def test_tvos_main_m_adds_detail_label_and_home_screen_idle_guard(self) -> None:
        src = (REPO_ROOT / "app" / "main.m").read_text(encoding="utf-8")
        self.assertIn("[self.view addSubview:self.detailLabel];", src)
        self.assertIn("RECLAIM_AUTHORIZED", src)
        self.assertIn("RECLAIM_FAILED", src)


if __name__ == "__main__":
    unittest.main()
