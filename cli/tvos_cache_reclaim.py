#!/usr/bin/env python3
"""Apple TV Cache Reclaim CLI v1.1.0 (100% Apple-Public APIs, Zero External Dependencies).

Safely reclaims tvOS CacheDelete-marked purgeable system caches (such as
previously downloaded 4K HDR Aerial screensaver videos) using standard Xcode
tools (`xcrun devicectl`, `clang`, `actool`, `assetutil`, `codesign`, `security`)
and a temporary foreground tvOS app that applies bounded, stepped disk pressure.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import uuid
import zipfile

TOOL_VERSION = "1.1.0"
REPO_ROOT = Path(__file__).resolve().parent.parent
APP_DIR = REPO_ROOT / "app"

MIN_FLOOR_MIB = 128
MAX_FLOOR_MIB = 16384
MIN_PAUSE_MARGIN_MIB = 64
MAX_PAUSE_MIB = 32768
MIN_COOLDOWN_S = 15
MAX_COOLDOWN_S = 300
MIN_WAVES = 1
MAX_WAVES = 100
DEFAULT_BUNDLE_ID = "com.example.appletv.cachereclaim"
DEFAULT_DISPLAY_NAME = "CacheReclaim"
DEFAULT_EXECUTABLE = "TVStorageReclaim"
DEFAULT_MIN_OS = "16.0"


class ReclaimError(RuntimeError):
    """Domain error with a concise user-facing explanation."""


@dataclass(frozen=True)
class WaveConfig:
    """Configuration for one foreground CacheDelete pressure wave."""

    name: str
    mode: str = "temp"  # "temp" | "caches" | "prealloc"
    pause_mib: int = 256
    floor_mib: int = 160
    cooldown_s: int = 75
    max_waves: int = 24
    max_alloc_gb: int = 48

    def to_env(self, *, run_id: str, authorized: bool = True) -> Dict[str, str]:
        env = {
            "RECLAIM_MODE": self.mode,
            "PAUSE_MIB": str(self.pause_mib),
            "FLOOR_MIB": str(self.floor_mib),
            "COOLDOWN_S": str(self.cooldown_s),
            "MAX_WAVES": str(self.max_waves),
            "MAX_ALLOC_GB": str(self.max_alloc_gb),
            "RECLAIM_RUN_ID": run_id,
        }
        if authorized:
            env["RECLAIM_AUTHORIZED"] = "1"
        return env


def write_json_out(json_out: Optional[str], payload: Dict[str, Any]) -> None:
    """Atomically write structured machine-readable JSON report when --json-out is given."""
    if not json_out:
        return
    out_path = Path(json_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_path.replace(out_path)


def validate_wave_config(cfg: WaveConfig, *, strict: bool = False) -> WaveConfig:
    """Validate or safely clamp a WaveConfig (both lower and upper bounds)."""
    if cfg.mode not in ("temp", "caches", "prealloc"):
        raise ReclaimError(f"Unsupported mode '{cfg.mode}'. Expected temp, caches, or prealloc.")

    floor_mib = cfg.floor_mib
    pause_mib = cfg.pause_mib
    cooldown_s = cfg.cooldown_s
    max_waves = cfg.max_waves
    max_alloc_gb = cfg.max_alloc_gb

    if strict:
        if not (MIN_FLOOR_MIB <= floor_mib <= MAX_FLOOR_MIB):
            raise ReclaimError(
                f"Unsafe --floor-mib={floor_mib}: must be in [{MIN_FLOOR_MIB}, {MAX_FLOOR_MIB}] MiB."
            )
        min_pause = floor_mib + MIN_PAUSE_MARGIN_MIB
        if not (min_pause <= pause_mib <= MAX_PAUSE_MIB):
            raise ReclaimError(
                f"Unsafe --pause-mib={pause_mib}: must be in [{min_pause}, {MAX_PAUSE_MIB}] MiB."
            )
        if not (MIN_COOLDOWN_S <= cooldown_s <= MAX_COOLDOWN_S):
            raise ReclaimError(
                f"--cooldown-s={cooldown_s} out of safe range [{MIN_COOLDOWN_S}, {MAX_COOLDOWN_S}]."
            )
        if not (MIN_WAVES <= max_waves <= MAX_WAVES):
            raise ReclaimError(
                f"--max-waves={max_waves} out of range [{MIN_WAVES}, {MAX_WAVES}]."
            )
        if not (1 <= max_alloc_gb <= 120):
            raise ReclaimError(f"--max-alloc-gb={max_alloc_gb} out of range [1, 120].")
        return cfg

    floor_mib = max(MIN_FLOOR_MIB, min(MAX_FLOOR_MIB, floor_mib))
    pause_mib = max(floor_mib + MIN_PAUSE_MARGIN_MIB, min(MAX_PAUSE_MIB, pause_mib))
    cooldown_s = max(MIN_COOLDOWN_S, min(MAX_COOLDOWN_S, cooldown_s))
    max_waves = max(MIN_WAVES, min(MAX_WAVES, max_waves))
    max_alloc_gb = max(1, min(120, max_alloc_gb))
    return WaveConfig(
        name=cfg.name,
        mode=cfg.mode,
        pause_mib=pause_mib,
        floor_mib=floor_mib,
        cooldown_s=cooldown_s,
        max_waves=max_waves,
        max_alloc_gb=max_alloc_gb,
    )


def build_wave_plan(
    preset: str = "multi",
    *,
    mode: str = "temp",
    pause_mib: int = 256,
    floor_mib: int = 160,
    cooldown_s: int = 75,
    max_waves: int = 24,
    max_alloc_gb: int = 48,
) -> List[WaveConfig]:
    """Build the ordered stepped-pressure wave schedule."""
    if preset == "single":
        return [
            validate_wave_config(
                WaveConfig(
                    name="wave-1",
                    mode=mode,
                    pause_mib=pause_mib,
                    floor_mib=floor_mib,
                    cooldown_s=cooldown_s,
                    max_waves=max_waves,
                    max_alloc_gb=max_alloc_gb,
                ),
                strict=True,
            )
        ]
    if preset == "multi":
        final_cfg = validate_wave_config(
            WaveConfig(
                name="wave-4-sweep",
                mode=mode,
                pause_mib=pause_mib,
                floor_mib=floor_mib,
                cooldown_s=cooldown_s,
                max_waves=max_waves,
                max_alloc_gb=max_alloc_gb,
            ),
            strict=True,
        )
        return [
            validate_wave_config(
                WaveConfig(
                    name="wave-1-gentle",
                    mode="temp",
                    pause_mib=max(512, final_cfg.pause_mib),
                    floor_mib=max(256, final_cfg.floor_mib),
                    cooldown_s=final_cfg.cooldown_s,
                    max_waves=final_cfg.max_waves,
                    max_alloc_gb=final_cfg.max_alloc_gb,
                )
            ),
            validate_wave_config(
                WaveConfig(
                    name="wave-2-temp",
                    mode="temp",
                    pause_mib=max(256, final_cfg.pause_mib),
                    floor_mib=max(160, final_cfg.floor_mib),
                    cooldown_s=final_cfg.cooldown_s,
                    max_waves=final_cfg.max_waves,
                    max_alloc_gb=final_cfg.max_alloc_gb,
                )
            ),
            validate_wave_config(
                WaveConfig(
                    name="wave-3-caches",
                    mode="caches",
                    pause_mib=max(256, final_cfg.pause_mib),
                    floor_mib=max(160, final_cfg.floor_mib),
                    cooldown_s=final_cfg.cooldown_s,
                    max_waves=final_cfg.max_waves,
                    max_alloc_gb=final_cfg.max_alloc_gb,
                )
            ),
            final_cfg,
        ]
    raise ReclaimError(f"Unknown wave preset '{preset}'. Expected 'multi' or 'single'.")


def render_info_plist(
    template_path: Path,
    *,
    bundle_id: str,
    display_name: str,
    executable_name: str,
    min_os_version: str,
    sdk_version: str,
    sdk_name: str,
    version: str = "1.1.0",
    build_number: str = "2",
) -> str:
    """Render Info.plist.template and verify it produces a valid tvOS plist."""
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z0-9-]+$", bundle_id):
        raise ReclaimError(f"Invalid reverse-DNS bundle identifier: '{bundle_id}'.")

    text = template_path.read_text(encoding="utf-8")
    replacements = {
        "{{BUNDLE_ID}}": bundle_id,
        "{{DISPLAY_NAME}}": display_name,
        "{{EXECUTABLE_NAME}}": executable_name,
        "{{VERSION}}": version,
        "{{BUILD_NUMBER}}": build_number,
        "{{MIN_OS_VERSION}}": min_os_version,
        "{{SDK_VERSION}}": sdk_version,
        "{{SDK_NAME}}": sdk_name,
    }
    for key, value in replacements.items():
        text = text.replace(key, value)

    leftover = re.findall(r"\{\{[A-Z0-9_]+\}\}", text)
    if leftover:
        raise ReclaimError(f"Unresolved template placeholders in Info.plist: {leftover}")

    parsed = plistlib.loads(text.encode("utf-8"))
    if parsed.get("DTPlatformName") != "appletvos":
        raise ReclaimError("Rendered Info.plist must specify DTPlatformName = 'appletvos'.")
    if "LSRequiresIPhoneOS" in parsed:
        raise ReclaimError("Rendered tvOS Info.plist must NOT contain LSRequiresIPhoneOS.")
    if parsed.get("UIDeviceFamily") != [3]:
        raise ReclaimError("Rendered tvOS Info.plist must specify UIDeviceFamily = [3].")
    return text


def derive_signing_entitlements(profile_plist: Dict[str, Any], bundle_id: str) -> Dict[str, Any]:
    """Derive concrete codesign entitlements from a decoded .mobileprovision plist."""
    raw_ent = profile_plist.get("Entitlements")
    if not isinstance(raw_ent, dict):
        raise ReclaimError("Provisioning profile plist is missing an 'Entitlements' dictionary.")

    ent = dict(raw_ent)
    app_id_pattern = ent.get("application-identifier")
    if not isinstance(app_id_pattern, str) or "." not in app_id_pattern:
        raise ReclaimError("Provisioning profile Entitlements missing valid 'application-identifier'.")

    prefix, pattern_bid = app_id_pattern.split(".", 1)
    if pattern_bid == "*":
        concrete_app_id = f"{prefix}.{bundle_id}"
    elif pattern_bid.endswith(".*"):
        base = pattern_bid[:-1]
        if not bundle_id.startswith(base):
            raise ReclaimError(
                f"Bundle ID '{bundle_id}' does not match profile application-identifier '{app_id_pattern}'."
            )
        concrete_app_id = f"{prefix}.{bundle_id}"
    elif pattern_bid == bundle_id:
        concrete_app_id = app_id_pattern
    else:
        raise ReclaimError(
            f"Bundle ID '{bundle_id}' does not match profile application-identifier '{app_id_pattern}'."
        )

    ent["application-identifier"] = concrete_app_id
    if "keychain-access-groups" in ent and isinstance(ent["keychain-access-groups"], list):
        ent["keychain-access-groups"] = [
            f"{prefix}.{bundle_id}" if g == f"{prefix}.*" else g for g in ent["keychain-access-groups"]
        ]
    return ent


def inspect_app_bundle_id(app_bundle: Path) -> str:
    """Read CFBundleIdentifier from a .app bundle's Info.plist."""
    plist_path = app_bundle / "Info.plist"
    if not plist_path.is_file():
        raise ReclaimError(f"App bundle missing Info.plist: {app_bundle}")
    try:
        info = plistlib.loads(plist_path.read_bytes())
    except Exception as exc:
        raise ReclaimError(f"Failed to parse {plist_path}: {exc}") from exc
    bid = info.get("CFBundleIdentifier")
    if not isinstance(bid, str) or not bid.strip():
        raise ReclaimError(f"Missing CFBundleIdentifier in {plist_path}")
    return bid.strip()


def resolve_installable_app(app_path: Path, extract_root: Path) -> Tuple[Path, str]:
    """Return a ready-to-install .app bundle path and its CFBundleIdentifier."""
    if not app_path.exists():
        raise ReclaimError(f"App bundle or IPA not found: {app_path}")

    if app_path.is_dir() and app_path.suffix == ".app":
        return app_path, inspect_app_bundle_id(app_path)

    if app_path.is_file() and app_path.suffix.lower() == ".ipa":
        extract_root.mkdir(parents=True, exist_ok=True)
        resolved_root = extract_root.resolve()
        with zipfile.ZipFile(app_path, "r") as zf:
            for member in zf.infolist():
                target = (resolved_root / member.filename).resolve()
                try:
                    target.relative_to(resolved_root)
                except ValueError as exc:
                    raise ReclaimError(f"Unsafe path in IPA archive: {member.filename}") from exc
            zf.extractall(resolved_root)

        payload_dir = resolved_root / "Payload"
        app_bundles = sorted(p for p in payload_dir.glob("*.app") if p.is_dir()) if payload_dir.is_dir() else []
        if len(app_bundles) != 1:
            raise ReclaimError(
                f"Expected exactly 1 .app bundle under Payload/ in {app_path.name}, found {len(app_bundles)}."
            )
        return app_bundles[0], inspect_app_bundle_id(app_bundles[0])

    raise ReclaimError(f"Unsupported --app target (expected .app directory or .ipa file): {app_path}")


def sha256_file(path: Path) -> Tuple[str, int]:
    """Compute hex SHA-256 digest and byte size of a file."""
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def compute_build_stamps(
    *,
    make_icon_path: Path,
    main_m_path: Path,
    min_os: str,
    sdk_version: str,
    executable_name: str,
) -> Dict[str, str]:
    """Compute deterministic SHA-256 build stamps for incremental Assets.car and binary caching."""
    icon_sha, _ = sha256_file(make_icon_path)
    main_sha, _ = sha256_file(main_m_path)
    assets_key = f"icon={icon_sha}|min_os={min_os}|sdk={sdk_version}"
    binary_key = f"main={main_sha}|min_os={min_os}|sdk={sdk_version}|exe={executable_name}"
    return {
        "assets_stamp": hashlib.sha256(assets_key.encode("utf-8")).hexdigest(),
        "binary_stamp": hashlib.sha256(binary_key.encode("utf-8")).hexdigest(),
    }


def _classify_container_file_records(
    bundle_id: str,
    records: Sequence[Tuple[str, int]],
    *,
    top_n: int = 5,
) -> Dict[str, Any]:
    """Aggregate (relative_path, byte_size) records into a structured container size breakdown."""
    total_bytes = 0
    caches_bytes = 0
    preferences_bytes = 0
    other_bytes = 0

    for rel, size in records:
        norm = rel.lstrip("/")
        total_bytes += size
        if norm.startswith("Library/Caches/") or norm.startswith("Caches/"):
            caches_bytes += size
        elif norm.startswith("Library/Preferences/") or norm.startswith("Preferences/"):
            preferences_bytes += size
        else:
            other_bytes += size

    largest = sorted(records, key=lambda item: (-item[1], item[0]))[:top_n]
    return {
        "bundle_id": bundle_id,
        "file_count": len(records),
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / 1e6, 3),
        "caches_bytes": caches_bytes,
        "caches_mb": round(caches_bytes / 1e6, 3),
        "preferences_bytes": preferences_bytes,
        "other_bytes": other_bytes,
        "largest_files": [{"path": p, "size_bytes": s} for p, s in largest],
    }


def summarize_batch_containers(per_bundle: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate multiple per-bundle container summaries into a batch report."""
    batch_total = sum(int(b.get("total_bytes", 0)) for b in per_bundle)
    batch_caches = sum(int(b.get("caches_bytes", 0)) for b in per_bundle)
    batch_prefs = sum(int(b.get("preferences_bytes", 0)) for b in per_bundle)
    batch_files = sum(int(b.get("file_count", 0)) for b in per_bundle)
    return {
        "bundle_count": len(per_bundle),
        "batch_file_count": batch_files,
        "batch_total_bytes": batch_total,
        "batch_total_mb": round(batch_total / 1e6, 3),
        "batch_total_gb": round(batch_total / 1e9, 3),
        "batch_caches_bytes": batch_caches,
        "batch_caches_mb": round(batch_caches / 1e6, 3),
        "batch_preferences_bytes": batch_prefs,
        "bundles": list(per_bundle),
    }


def summarize_local_containers(
    root_dir: Path,
    bundles: Sequence[str],
    *,
    exclude_globs: Sequence[str] = (),
) -> Dict[str, Any]:
    """Compute a multi-bundle batch container size summary from local backed-up directories."""
    per_bundle: List[Dict[str, Any]] = []
    for bid in sorted(set(bundles)):
        bdir = root_dir / bid
        records: List[Tuple[str, int]] = []
        if bdir.is_dir():
            for fp in sorted(bdir.rglob("*")):
                if not fp.is_file():
                    continue
                rel = fp.relative_to(bdir).as_posix()
                if any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(fp.name, pat) for pat in exclude_globs):
                    continue
                records.append((rel, fp.stat().st_size))
        per_bundle.append(_classify_container_file_records(bid, records))
    return summarize_batch_containers(per_bundle)


def parse_devicectl_files_summary(bundle_id: str, files_json: Dict[str, Any]) -> Dict[str, Any]:
    """Parse `devicectl device info files --json-output` for one appDataContainer."""
    raw_files = files_json.get("result", {}).get("files", [])
    records: List[Tuple[str, int]] = []
    if isinstance(raw_files, list):
        for item in raw_files:
            if not isinstance(item, dict):
                continue
            res = item.get("resources") if isinstance(item.get("resources"), dict) else {}
            is_dir = item.get("isDirectory")
            if is_dir is None:
                is_dir = res.get("isDirectory")
            if is_dir is True:
                continue
            rel = item.get("relativePath") or item.get("path") or item.get("name")
            size = item.get("size")
            if size is None:
                size = item.get("byteSize")
            if size is None:
                size = res.get("fileSize") or res.get("totalFileAllocatedSize") or 0
            if isinstance(rel, str) and rel:
                try:
                    records.append((rel, max(0, int(size))))
                except (TypeError, ValueError):
                    records.append((rel, 0))
    return _classify_container_file_records(bundle_id, records)


def create_backup_manifest(
    backup_dir: Path,
    *,
    bundles: Sequence[str],
    device_identifier: Optional[str] = None,
    source: str = "Library",
    exclude_globs: Sequence[str] = (),
) -> Dict[str, Any]:
    """Hash backed-up files under each selected bundle directory and write SHA256SUMS.txt + manifest.json."""
    if not backup_dir.is_dir():
        raise ReclaimError(f"Backup directory does not exist: {backup_dir}")
    if not bundles:
        raise ReclaimError("At least one bundle ID is required to create a backup manifest.")

    entries: List[Dict[str, Any]] = []
    sha_lines: List[str] = []
    total_bytes = 0
    bundle_file_counts: Dict[str, int] = {}

    sorted_bundles = sorted(set(bundles))
    for bid in sorted_bundles:
        bdir = backup_dir / bid
        count = 0
        if bdir.is_dir():
            for fp in sorted(bdir.rglob("*")):
                if not fp.is_file():
                    continue
                rel = fp.relative_to(backup_dir).as_posix()
                if any(fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(fp.name, pat) for pat in exclude_globs):
                    continue
                digest, size = sha256_file(fp)
                total_bytes += size
                count += 1
                entries.append({"path": rel, "size": size, "sha256": digest})
                sha_lines.append(f"{digest}  {size:>12d}  {rel}")
        bundle_file_counts[bid] = count

    container_summary = summarize_local_containers(backup_dir, sorted_bundles, exclude_globs=exclude_globs)

    manifest: Dict[str, Any] = {
        "schema_version": 2,
        "tool_version": TOOL_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "device_identifier": device_identifier,
        "source": source,
        "bundles": sorted_bundles,
        "bundle_file_counts": bundle_file_counts,
        "container_summary": container_summary,
        "file_count": len(entries),
        "total_bytes": total_bytes,
        "files": entries,
    }

    (backup_dir / "SHA256SUMS.txt").write_text("\n".join(sha_lines) + ("\n" if sha_lines else ""), encoding="utf-8")
    (backup_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest


def verify_backup_manifest(
    manifest_path: Path,
    *,
    compare_root: Optional[Path] = None,
    expected_device_identifier: Optional[str] = None,
    require_non_empty: bool = True,
) -> Tuple[bool, Dict[str, Any]]:
    """Verify every file listed in manifest.json exists and matches size + SHA-256."""
    if not manifest_path.is_file():
        return False, {"error": f"Manifest file not found: {manifest_path}", "matched": 0, "mismatches": []}

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, {"error": f"Failed to parse manifest JSON: {exc}", "matched": 0, "mismatches": []}

    files = manifest.get("files")
    if not isinstance(files, list):
        return False, {"error": "Manifest missing 'files' list.", "matched": 0, "mismatches": []}

    if require_non_empty and len(files) == 0:
        return False, {
            "error": "Manifest contains 0 backed-up files; an empty backup cannot satisfy the Phase 0 safety gate.",
            "matched": 0,
            "mismatches": [],
        }

    manifest_device = manifest.get("device_identifier")
    if expected_device_identifier and manifest_device and manifest_device != expected_device_identifier:
        return False, {
            "error": (
                "Backup manifest was captured for a different Apple TV device than the selected target. "
                "Run Phase 0 backup on the target device first."
            ),
            "matched": 0,
            "mismatches": [],
        }

    root = compare_root if compare_root is not None else manifest_path.parent
    matched = 0
    mismatches: List[Dict[str, Any]] = []

    for entry in files:
        rel = entry.get("path")
        expected_sha = entry.get("sha256")
        expected_size = entry.get("size")
        if not isinstance(rel, str) or not isinstance(expected_sha, str):
            mismatches.append({"path": str(rel), "reason": "INVALID_ENTRY"})
            continue
        fp = (root / rel).resolve()
        try:
            fp.relative_to(root.resolve())
        except ValueError:
            mismatches.append({"path": rel, "reason": "PATH_TRAVERSAL_REJECTED"})
            continue
        if not fp.is_file():
            mismatches.append({"path": rel, "reason": "MISSING"})
            continue
        actual_sha, actual_size = sha256_file(fp)
        if actual_sha != expected_sha or (expected_size is not None and actual_size != expected_size):
            mismatches.append(
                {
                    "path": rel,
                    "reason": "SHA256_MISMATCH",
                    "expected_size": expected_size,
                    "actual_size": actual_size,
                }
            )
            continue
        matched += 1

    ok = len(mismatches) == 0 and manifest.get("file_count", len(files)) == len(files)
    return ok, {
        "total": len(files),
        "matched": matched,
        "mismatches": mismatches,
        "bundles": manifest.get("bundles", []),
        "source": manifest.get("source", "Library"),
        "device_identifier": manifest_device,
    }


def enforce_backup_safety_gate(
    backup_manifest: Optional[Path],
    acknowledge_no_backup: bool,
    *,
    expected_device_identifier: Optional[str] = None,
) -> Dict[str, Any]:
    """Mandatory Phase 0 backup gate before applying any CacheDelete disk pressure."""
    if backup_manifest is not None:
        ok, report = verify_backup_manifest(
            backup_manifest,
            expected_device_identifier=expected_device_identifier,
            require_non_empty=True,
        )
        if not ok:
            detail = report.get("error") or f"{len(report.get('mismatches', []))} file mismatch(es)"
            raise ReclaimError(
                "Phase 0 backup safety gate FAILED: backup manifest verification failed "
                f"({detail}). "
                "Re-run `backup` before applying disk pressure."
            )
        return {"gate": "BACKUP_MANIFEST_VERIFIED", "report": report}

    if acknowledge_no_backup:
        return {
            "gate": "ACKNOWLEDGED_NO_BACKUP",
            "warning": (
                "Running without a verified backup manifest. tvOS CacheDelete MAY evict "
                "any app's Library/Caches directory during low-storage reclamation."
            ),
        }

    raise ReclaimError(
        "Phase 0 backup safety gate BLOCKED execution: you MUST provide a verified "
        "--backup-manifest <manifest.json> created by `backup`, OR explicitly pass "
        "--acknowledge-no-backup if you have no important data inside any app's Library/Caches."
    )


def parse_reclaim_status(text: str, *, expected_run_id: Optional[str] = None) -> Dict[str, Any]:
    """Parse reclaim_status.txt emitted by the tvOS foreground reclaim app."""
    waves = 0
    done = False
    failed = False
    failure_reason: Optional[str] = None
    run_id_seen: Optional[str] = None
    peak_alloc_gb: Optional[float] = None
    before_gb: Optional[float] = None
    after_gb: Optional[float] = None
    net_gain_gb: Optional[float] = None
    last_line = ""

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        m_run = re.search(r"run_id=(\S+)", line)
        line_run_id = m_run.group(1) if m_run else None
        if expected_run_id is not None and line_run_id != expected_run_id:
            continue

        last_line = line
        if line_run_id:
            run_id_seen = line_run_id

        m_wave = re.search(r"REBOUND\s+(?:run_id=\S+\s+)?wave=(\d+)", line)
        if m_wave:
            waves = max(waves, int(m_wave.group(1)))

        m_fail = re.search(
            r"RECLAIM_FAILED\s+run_id=(\S+).*?reason=(\S+)",
            line,
        )
        if m_fail:
            failed = True
            done = False
            run_id_seen = m_fail.group(1)
            failure_reason = m_fail.group(2)
            continue

        m_done = re.search(
            r"RECLAIM_DONE\s+(?:run_id=(\S+)\s+)?mode=\S+\s+waves=(\d+)\s+peak_alloc=([\d.]+)\s+GB\s+\|\s+"
            r"BEFORE=([\d.]+)\s+GB\s+\|\s+AFTER=([\d.]+)\s+GB\s+\|\s+NET_GAIN=([+-]?[\d.]+)\s+GB",
            line,
        )
        if m_done:
            done = True
            failed = False
            if m_done.group(1):
                run_id_seen = m_done.group(1)
            waves = int(m_done.group(2))
            peak_alloc_gb = float(m_done.group(3))
            before_gb = float(m_done.group(4))
            after_gb = float(m_done.group(5))
            net_gain_gb = float(m_done.group(6))

    return {
        "run_id": run_id_seen,
        "done": done,
        "failed": failed,
        "failure_reason": failure_reason,
        "waves": waves,
        "peak_alloc_gb": peak_alloc_gb,
        "before_gb": before_gb,
        "after_gb": after_gb,
        "net_gain_gb": net_gain_gb,
        "last_line": last_line,
    }


def summarize_storage_delta(before: Dict[str, Any], after: Dict[str, Any]) -> Dict[str, Any]:
    """Calculate decimal-GB storage reclamation delta between two audit snapshots."""
    b_avail = before.get("amount_data_available_bytes")
    a_avail = after.get("amount_data_available_bytes")
    b_total_avail = before.get("total_data_available_bytes")
    a_total_avail = after.get("total_data_available_bytes")

    delta_bytes = (a_avail - b_avail) if (isinstance(a_avail, int) and isinstance(b_avail, int)) else None
    before_purgeable = (
        (b_total_avail - b_avail)
        if (isinstance(b_total_avail, int) and isinstance(b_avail, int))
        else None
    )
    after_purgeable = (
        (a_total_avail - a_avail)
        if (isinstance(a_total_avail, int) and isinstance(a_avail, int))
        else None
    )

    return {
        "before_available_bytes": b_avail,
        "after_available_bytes": a_avail,
        "reclaimed_bytes": delta_bytes,
        "reclaimed_gb": round(delta_bytes / 1e9, 3) if delta_bytes is not None else None,
        "before_purgeable_gap_gb": round(before_purgeable / 1e9, 3) if before_purgeable is not None else None,
        "after_purgeable_gap_gb": round(after_purgeable / 1e9, 3) if after_purgeable is not None else None,
    }


def build_audit_snapshot(
    *,
    details_json: Dict[str, Any],
    apps_json: Dict[str, Any],
    lockdown_disk: Optional[Dict[str, Any]],
    container_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Construct the structured v1.1.0 machine-readable audit report dictionary."""
    stable_id, _ = extract_device_identity(details_json)
    dev_props = details_json.get("result", {}).get("deviceProperties", {})
    hw_props = details_json.get("result", {}).get("hardwareProperties", {})
    installed = extract_installed_bundles(apps_json)

    amt_avail = (lockdown_disk or {}).get("AmountDataAvailable")
    amt_restore = (lockdown_disk or {}).get("AmountRestoreAvailable")
    tot_avail = (lockdown_disk or {}).get("TotalDataAvailable")
    tot_cap = (lockdown_disk or {}).get("TotalDataCapacity")
    sys_cap = (lockdown_disk or {}).get("TotalSystemCapacity")

    purgeable_bytes = (
        (tot_avail - amt_avail)
        if (isinstance(tot_avail, int) and isinstance(amt_avail, int))
        else None
    )

    snapshot: Dict[str, Any] = {
        "schema_version": "1.1.0",
        "tool_version": TOOL_VERSION,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "device_name": dev_props.get("name"),
        "os_version": dev_props.get("osVersionNumber"),
        "model": hw_props.get("marketingName") or hw_props.get("productType"),
        "device_id_hash": hashlib.sha256(stable_id.encode("utf-8")).hexdigest()[:16] if stable_id else None,
        "installed_app_count": len(installed),
        "installed_bundles": installed,
        "amount_data_available_bytes": amt_avail,
        "amount_data_available_gb": round(amt_avail / 1e9, 3) if isinstance(amt_avail, int) else None,
        "amount_restore_available_bytes": amt_restore,
        "total_data_available_bytes": tot_avail,
        "total_data_available_gb": round(tot_avail / 1e9, 3) if isinstance(tot_avail, int) else None,
        "purgeable_gap_bytes": purgeable_bytes,
        "purgeable_gap_gb": round(purgeable_bytes / 1e9, 3) if isinstance(purgeable_bytes, int) else None,
        "total_data_capacity_bytes": tot_cap,
        "total_system_capacity_bytes": sys_cap,
        "container_summary": container_summary,
    }
    return snapshot


def run_cmd(
    cmd: Sequence[str],
    *,
    timeout: int = 120,
    env: Optional[Dict[str, str]] = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a subprocess safely without shell=True."""
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        timeout=timeout,
        env=merged_env,
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ReclaimError(f"Command failed (rc={proc.returncode}): {' '.join(cmd)}\n{detail}")
    return proc


def devicectl_json(args: Sequence[str], *, timeout: int = 60) -> Dict[str, Any]:
    """Execute `xcrun devicectl ... --json-output <tmp>` and return parsed JSON."""
    with tempfile.TemporaryDirectory(prefix="tvos-reclaim-ctl-") as td:
        out_json = Path(td) / "out.json"
        cmd = ["xcrun", "devicectl", *args, "--json-output", str(out_json)]
        run_cmd(cmd, timeout=timeout, check=True)
        if not out_json.is_file():
            raise ReclaimError(f"devicectl did not produce JSON output for: {' '.join(args)}")
        return json.loads(out_json.read_text(encoding="utf-8"))


def extract_device_identity(details_json: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Extract (stable_device_identifier, udid) from `devicectl device info details` JSON."""
    res = details_json.get("result", {})
    hw = res.get("hardwareProperties", {}) if isinstance(res, dict) else {}
    udid = hw.get("udid") if isinstance(hw, dict) else None
    core_id = res.get("identifier") if isinstance(res, dict) else None
    stable = udid or core_id
    return (str(stable) if stable else None), (str(udid) if udid else None)


def query_lockdown_disk_usage(udid: Optional[str]) -> Optional[Dict[str, Any]]:
    """Query com.apple.disk_usage via `pymobiledevice3 lockdown get` ONLY for a verified UDID."""
    if not udid:
        return None
    pmd3 = shutil.which("pymobiledevice3")
    if not pmd3:
        return None
    cmd = [pmd3, "lockdown", "get", "com.apple.disk_usage", "--udid", udid]
    proc = run_cmd(cmd, timeout=20, check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed = json.loads(proc.stdout)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def extract_installed_bundles(apps_json: Dict[str, Any]) -> List[str]:
    """Extract sorted bundle identifiers from `devicectl device info apps` JSON."""
    apps = apps_json.get("result", {}).get("apps", [])
    bundles: List[str] = []
    for item in apps:
        bid = item.get("bundleIdentifier")
        if isinstance(bid, str) and bid:
            bundles.append(bid)
    return sorted(set(bundles))


def inspect_remote_containers(device: str, bundles: Sequence[str]) -> Dict[str, Any]:
    """Inspect multiple appDataContainers read-only via `devicectl device info files`."""
    per_bundle: List[Dict[str, Any]] = []
    for bid in sorted(set(bundles)):
        files_json = devicectl_json(
            [
                "device",
                "info",
                "files",
                "--device",
                device,
                "--domain-type",
                "appDataContainer",
                "--domain-identifier",
                bid,
                "--recurse",
            ],
            timeout=90,
        )
        per_bundle.append(parse_devicectl_files_summary(bid, files_json))
    return summarize_batch_containers(per_bundle)


def cmd_audit(args: argparse.Namespace) -> int:
    details = devicectl_json(["device", "info", "details", "--device", args.device], timeout=45)
    apps_json = devicectl_json(
        ["device", "info", "apps", "--include-all-apps", "--device", args.device],
        timeout=45,
    )
    _, resolved_udid = extract_device_identity(details)
    target_udid = args.udid or resolved_udid
    lockdown_disk = query_lockdown_disk_usage(target_udid)

    container_summary = (
        inspect_remote_containers(args.device, args.bundle_id)
        if getattr(args, "bundle_id", None)
        else None
    )
    snapshot = build_audit_snapshot(
        details_json=details,
        apps_json=apps_json,
        lockdown_disk=lockdown_disk,
        container_summary=container_summary,
    )
    write_json_out(args.json_out, snapshot)
    print(json.dumps(snapshot, indent=2, sort_keys=True))
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    details = devicectl_json(["device", "info", "details", "--device", args.device], timeout=45)
    stable_id, _ = extract_device_identity(details)
    device_fingerprint = hashlib.sha256(stable_id.encode("utf-8")).hexdigest()[:16] if stable_id else None

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    bundles: List[str] = sorted(set(args.bundle_id))

    for bid in bundles:
        dest = out_dir / bid
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True, exist_ok=True)
        cmd = [
            "xcrun",
            "devicectl",
            "device",
            "copy",
            "from",
            "--device",
            args.device,
            "--domain-type",
            "appDataContainer",
            "--domain-identifier",
            bid,
            "--source",
            args.source,
            "--destination",
            str(dest),
        ]
        run_cmd(cmd, timeout=300, check=True)
        if args.exclude_glob:
            for fp in list(dest.rglob("*")):
                if fp.is_file() and any(
                    fnmatch.fnmatch(fp.name, pat) or fnmatch.fnmatch(fp.relative_to(dest).as_posix(), pat)
                    for pat in args.exclude_glob
                ):
                    fp.unlink()

    manifest = create_backup_manifest(
        out_dir,
        bundles=bundles,
        device_identifier=device_fingerprint,
        source=args.source,
        exclude_globs=args.exclude_glob or (),
    )
    if manifest["file_count"] == 0:
        raise ReclaimError(
            f"Backup copied 0 files from source '{args.source}' for bundles {bundles}. "
            "Verify the bundle IDs and --source path."
        )
    report = {
        "status": "BACKUP_OK",
        "backup_dir": str(out_dir),
        "manifest_path": str(out_dir / "manifest.json"),
        "bundle_count": len(bundles),
        "file_count": manifest["file_count"],
        "total_bytes": manifest["total_bytes"],
        "container_summary": manifest["container_summary"],
    }
    write_json_out(args.json_out, report)
    print(
        f"BACKUP_OK dir={out_dir} bundles={len(bundles)} files={manifest['file_count']} "
        f"bytes={manifest['total_bytes']} ({manifest['container_summary']['batch_total_mb']} MB) "
        f"manifest={out_dir / 'manifest.json'}"
    )
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    raw_target = Path(args.out).resolve()
    explicit_ipa_out: Optional[Path] = None
    if raw_target.suffix.lower() == ".ipa":
        explicit_ipa_out = raw_target
        out_dir = raw_target.parent / f".build-{raw_target.stem}"
    else:
        out_dir = raw_target
    out_dir.mkdir(parents=True, exist_ok=True)

    sdk_path = run_cmd(["xcrun", "--sdk", "appletvos", "--show-sdk-path"], timeout=30).stdout.strip()
    sdk_version = run_cmd(["xcrun", "--sdk", "appletvos", "--show-sdk-version"], timeout=30).stdout.strip()
    sdk_name = f"appletvos{sdk_version}"

    payload_dir = out_dir / "Payload"
    app_bundle = payload_dir / f"{args.executable_name}.app"
    assets_src = out_dir / "Assets.xcassets"
    partial_plist = out_dir / "assetcatalog_generated_info.plist"
    unsigned_ipa = out_dir / f"{args.executable_name}-unsigned.ipa"
    stamp_file = out_dir / ".build_stamp.json"

    current_stamps = compute_build_stamps(
        make_icon_path=APP_DIR / "make_icon.swift",
        main_m_path=APP_DIR / "main.m",
        min_os=args.min_os,
        sdk_version=sdk_version,
        executable_name=args.executable_name,
    )

    prev_stamps: Dict[str, Any] = {}
    if args.incremental and stamp_file.is_file():
        try:
            prev_stamps = json.loads(stamp_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            prev_stamps = {}

    if not args.incremental:
        shutil.rmtree(payload_dir, ignore_errors=True)
    shutil.rmtree(assets_src, ignore_errors=True)
    if unsigned_ipa.exists():
        unsigned_ipa.unlink()
    app_bundle.mkdir(parents=True, exist_ok=True)

    assets_car_path = app_bundle / "Assets.car"
    binary_path = app_bundle / args.executable_name

    assets_reused = bool(
        args.incremental
        and assets_car_path.is_file()
        and prev_stamps.get("assets_stamp") == current_stamps["assets_stamp"]
    )
    binary_reused = bool(
        args.incremental
        and binary_path.is_file()
        and prev_stamps.get("binary_stamp") == current_stamps["binary_stamp"]
    )

    if not assets_reused:
        # 1. Generate layered tvOS icon + Top Shelf assets via CoreGraphics Swift script.
        run_cmd(["swift", str(APP_DIR / "make_icon.swift"), str(assets_src)], timeout=60)

        # 2. Compile Assets.xcassets -> Assets.car using standard Xcode actool.
        run_cmd(
            [
                "xcrun",
                "actool",
                "--compile",
                str(app_bundle),
                "--platform",
                "appletvos",
                "--target-device",
                "tv",
                "--minimum-deployment-target",
                args.min_os,
                "--app-icon",
                "AppIcon",
                "--output-partial-info-plist",
                str(partial_plist),
                "--errors",
                "--warnings",
                str(assets_src),
            ],
            timeout=90,
        )

    # 3. Always verify Assets.car contains real compiled App Icon assets.
    asset_info = run_cmd(["xcrun", "assetutil", "--info", str(assets_car_path)], timeout=30).stdout
    if '"App Icon"' not in asset_info:
        raise ReclaimError("Compiled Assets.car is missing expected 'App Icon' entries.")

    # 4. Render & validate tvOS Info.plist.
    plist_xml = render_info_plist(
        APP_DIR / "Info.plist.template",
        bundle_id=args.bundle_id,
        display_name=args.display_name,
        executable_name=args.executable_name,
        min_os_version=args.min_os,
        sdk_version=sdk_version,
        sdk_name=sdk_name,
    )
    info_plist_path = app_bundle / "Info.plist"
    info_plist_path.write_text(plist_xml, encoding="utf-8")
    run_cmd(["plutil", "-lint", str(info_plist_path)], timeout=20)

    # 5. Compile arm64 appletvos binary using pure public frameworks (unless incrementally cached).
    if not binary_reused:
        run_cmd(
            [
                "xcrun",
                "--sdk",
                "appletvos",
                "clang",
                "-arch",
                "arm64",
                "-isysroot",
                sdk_path,
                f"-mtvos-version-min={args.min_os}",
                "-fobjc-arc",
                "-O2",
                "-Wall",
                "-Wextra",
                "-framework",
                "UIKit",
                "-framework",
                "Foundation",
                str(APP_DIR / "main.m"),
                "-o",
                str(binary_path),
            ],
            timeout=90,
        )

    # Remove any stale code signature when producing an --unsigned build over an incremental cache.
    if args.unsigned:
        shutil.rmtree(app_bundle / "_CodeSignature", ignore_errors=True)
        emb = app_bundle / "embedded.mobileprovision"
        if emb.exists():
            emb.unlink()

    # Optional direct codesign with derived provisioning entitlements.
    if not args.unsigned and args.identity:
        if not args.profile:
            raise ReclaimError("--profile <path/to/tvos.mobileprovision> is required when signing with --identity.")
        profile_path = Path(args.profile).resolve()
        if not profile_path.is_file():
            raise ReclaimError(f"Provisioning profile not found: {profile_path}")
        shutil.copy2(profile_path, app_bundle / "embedded.mobileprovision")

        decoded_xml = run_cmd(["security", "cms", "-D", "-i", str(profile_path)], timeout=30).stdout
        profile_plist = plistlib.loads(decoded_xml.encode("utf-8"))
        entitlements = derive_signing_entitlements(profile_plist, args.bundle_id)
        with tempfile.TemporaryDirectory(prefix="tvos-reclaim-ent-") as ent_td:
            ent_path = Path(ent_td) / "entitlements.plist"
            ent_path.write_bytes(plistlib.dumps(entitlements, fmt=plistlib.FMT_XML))
            run_cmd(
                [
                    "codesign",
                    "--force",
                    "--sign",
                    args.identity,
                    "--entitlements",
                    str(ent_path),
                    "--timestamp=none",
                    str(app_bundle),
                ],
                timeout=60,
            )

    # 6. Package IPA cleanly with Python zipfile.
    with zipfile.ZipFile(unsigned_ipa, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fp in sorted(payload_dir.rglob("*")):
            if fp.is_file():
                zf.write(fp, fp.relative_to(out_dir).as_posix())

    final_ipa = unsigned_ipa
    if not args.unsigned and args.sign_cmd:
        signed_ipa = out_dir / f"{args.executable_name}-signed.ipa"
        tokens = [
            tok.replace("{unsigned_ipa}", str(unsigned_ipa))
            .replace("{signed_ipa}", str(signed_ipa))
            .replace("{app_bundle}", str(app_bundle))
            for tok in shlex.split(args.sign_cmd)
        ]
        run_cmd(tokens, timeout=180)
        final_ipa = signed_ipa

    if explicit_ipa_out is not None:
        explicit_ipa_out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(final_ipa, explicit_ipa_out)
        final_ipa = explicit_ipa_out

    # Persist incremental build stamp only when --incremental was requested.
    if args.incremental:
        stamp_file.write_text(json.dumps(current_stamps, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    elif stamp_file.exists():
        stamp_file.unlink()

    # Keep output directory tidy (remove intermediate source catalog).
    shutil.rmtree(assets_src, ignore_errors=True)
    if partial_plist.exists():
        partial_plist.unlink()

    result = {
        "status": "BUILD_OK",
        "tool_version": TOOL_VERSION,
        "bundle_id": args.bundle_id,
        "sdk": sdk_name,
        "app_bundle": str(app_bundle),
        "ipa": str(final_ipa),
        "assets_car_bytes": assets_car_path.stat().st_size,
        "binary_bytes": binary_path.stat().st_size,
        "incremental": bool(args.incremental),
        "incremental_cache": {
            "assets_reused": assets_reused,
            "binary_reused": binary_reused,
        },
    }
    write_json_out(args.json_out, result)
    print(json.dumps(result, indent=2))
    return 0


def _poll_wave_status(
    device: str,
    bundle_id: str,
    *,
    expected_run_id: str,
    timeout_s: int = 540,
    poll_interval_s: int = 10,
) -> Dict[str, Any]:
    """Poll Library/Caches/reclaim_status.txt via devicectl until expected_run_id finishes."""
    deadline = time.monotonic() + timeout_s
    last_parsed: Dict[str, Any] = {
        "run_id": None,
        "done": False,
        "failed": False,
        "failure_reason": None,
        "waves": 0,
        "last_line": "",
    }

    with tempfile.TemporaryDirectory(prefix="tvos-reclaim-status-") as td:
        local_status = Path(td) / "reclaim_status.txt"
        while time.monotonic() < deadline:
            time.sleep(poll_interval_s)
            if local_status.exists():
                local_status.unlink()
            proc = run_cmd(
                [
                    "xcrun",
                    "devicectl",
                    "device",
                    "copy",
                    "from",
                    "--device",
                    device,
                    "--domain-type",
                    "appDataContainer",
                    "--domain-identifier",
                    bundle_id,
                    "--source",
                    "Library/Caches/reclaim_status.txt",
                    "--destination",
                    str(local_status),
                ],
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and local_status.is_file():
                parsed = parse_reclaim_status(
                    local_status.read_text(encoding="utf-8", errors="replace"),
                    expected_run_id=expected_run_id,
                )
                if parsed.get("run_id") == expected_run_id:
                    last_parsed = parsed
                    print(f"  status: {last_parsed.get('last_line', '')}", flush=True)
                    if last_parsed.get("done") or last_parsed.get("failed"):
                        return last_parsed
    return last_parsed


def cmd_reclaim(args: argparse.Namespace) -> int:
    waves = build_wave_plan(
        args.waves_preset,
        mode=args.mode,
        pause_mib=args.pause_mib,
        floor_mib=args.floor_mib,
        cooldown_s=args.cooldown_s,
        max_waves=args.max_waves,
        max_alloc_gb=args.max_alloc_gb,
    )

    if args.dry_run:
        gate = enforce_backup_safety_gate(
            Path(args.backup_manifest) if args.backup_manifest else None,
            args.acknowledge_no_backup,
        )
        resolved_bid = args.bundle_id
        if args.app:
            with tempfile.TemporaryDirectory(prefix="tvos-reclaim-inspect-") as td:
                _, app_bid = resolve_installable_app(Path(args.app).resolve(), Path(td))
                if args.bundle_id and args.bundle_id != app_bid:
                    raise ReclaimError(
                        f"--bundle-id '{args.bundle_id}' does not match app Info.plist CFBundleIdentifier '{app_bid}'."
                    )
                resolved_bid = app_bid
        plan = {
            "dry_run": True,
            "tool_version": TOOL_VERSION,
            "device": args.device,
            "app_path": args.app,
            "bundle_id": resolved_bid,
            "safety_gate": gate,
            "waves": [asdict(w) for w in waves],
            "uninstall_after": not args.keep_installed,
            "reboot_after": args.reboot,
        }
        write_json_out(args.json_out, plan)
        print(json.dumps(plan, indent=2))
        return 0

    if not args.app:
        raise ReclaimError("--app <path-to-signed-.app-or-.ipa> is required when not using --dry-run.")

    details = devicectl_json(["device", "info", "details", "--device", args.device], timeout=45)
    stable_id, _ = extract_device_identity(details)
    device_fingerprint = hashlib.sha256(stable_id.encode("utf-8")).hexdigest()[:16] if stable_id else None

    enforce_backup_safety_gate(
        Path(args.backup_manifest) if args.backup_manifest else None,
        args.acknowledge_no_backup,
        expected_device_identifier=device_fingerprint,
    )

    with tempfile.TemporaryDirectory(prefix="tvos-reclaim-app-") as unpack_td:
        installable_app, app_bundle_id = resolve_installable_app(Path(args.app).resolve(), Path(unpack_td))
        if args.bundle_id and args.bundle_id != app_bundle_id:
            raise ReclaimError(
                f"Refusing to install: --bundle-id '{args.bundle_id}' does not match "
                f"{installable_app.name} CFBundleIdentifier '{app_bundle_id}'."
            )
        target_bid = app_bundle_id

        apps_json = devicectl_json(
            ["device", "info", "apps", "--include-all-apps", "--device", args.device],
            timeout=45,
        )
        installed_before = set(extract_installed_bundles(apps_json))
        if target_bid in installed_before and not args.allow_reinstall:
            raise ReclaimError(
                f"App '{target_bid}' is already installed on '{args.device}'. "
                "Refusing to overwrite or uninstall an existing app without --allow-reinstall."
            )

        installed_by_run = False
        wave_results: List[Dict[str, Any]] = []
        primary_error: Optional[Exception] = None
        try:
            print(f"[1/4] Installing temporary reclaim app {installable_app.name} ({target_bid})...", flush=True)
            run_cmd(
                ["xcrun", "devicectl", "device", "install", "app", "--device", args.device, str(installable_app)],
                timeout=180,
            )
            installed_by_run = True

            print(f"[2/4] Executing {len(waves)} stepped CacheDelete reclaim wave(s)...", flush=True)
            for idx, wave in enumerate(waves, start=1):
                run_id = f"{wave.name}-{uuid.uuid4().hex[:8]}"
                print(
                    f"--- Wave {idx}/{len(waves)} ({wave.name}, run_id={run_id}): mode={wave.mode} "
                    f"pause={wave.pause_mib}MiB floor={wave.floor_mib}MiB cooldown={wave.cooldown_s}s ---",
                    flush=True,
                )
                run_cmd(
                    [
                        "xcrun",
                        "devicectl",
                        "device",
                        "process",
                        "launch",
                        "--device",
                        args.device,
                        "--terminate-existing",
                        "--environment-variables",
                        json.dumps(wave.to_env(run_id=run_id, authorized=True)),
                        target_bid,
                    ],
                    timeout=60,
                )
                result = _poll_wave_status(
                    args.device,
                    target_bid,
                    expected_run_id=run_id,
                    timeout_s=args.wave_timeout_s,
                )
                wave_results.append({"wave": wave.name, **result})
                if result.get("failed"):
                    raise ReclaimError(
                        f"Wave '{wave.name}' (run_id={run_id}) reported worker failure: "
                        f"{result.get('failure_reason') or 'unknown_error'}."
                    )
                if not result.get("done"):
                    raise ReclaimError(
                        f"Wave '{wave.name}' (run_id={run_id}) did not reach RECLAIM_DONE within "
                        f"{args.wave_timeout_s}s."
                    )
                if result.get("waves", 0) == 0 and idx >= 2:
                    print(f"  No further CacheDelete rebounds in {wave.name}; stopping early.", flush=True)
                    break
        except Exception as exc:
            primary_error = exc
            raise
        finally:
            if installed_by_run and not args.keep_installed:
                print(f"[3/4] Uninstalling temporary reclaim app {target_bid}...", flush=True)
                uninstall_proc = run_cmd(
                    ["xcrun", "devicectl", "device", "uninstall", "app", "--device", args.device, target_bid],
                    timeout=90,
                    check=False,
                )
                if uninstall_proc.returncode != 0:
                    detail = (uninstall_proc.stderr or uninstall_proc.stdout or "").strip()
                    msg = (
                        f"Failed to uninstall temporary reclaim app '{target_bid}' (rc={uninstall_proc.returncode}). "
                        f"Run manually: xcrun devicectl device uninstall app --device {args.device} {target_bid}\n{detail}"
                    )
                    if primary_error is None:
                        raise ReclaimError(msg)
                    print(f"WARNING: {msg}", file=sys.stderr)

    if args.reboot:
        print("[4/4] Requesting normal full reboot to flush deferred APFS extents...", flush=True)
        run_cmd(["xcrun", "devicectl", "device", "reboot", "--device", args.device, "--style", "full"], timeout=45)

    final_payload = {
        "status": "RECLAIM_COMPLETE",
        "tool_version": TOOL_VERSION,
        "bundle_id": target_bid,
        "waves": wave_results,
    }
    write_json_out(args.json_out, final_payload)
    print(json.dumps(final_payload, indent=2))
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    details = devicectl_json(["device", "info", "details", "--device", args.device], timeout=45)
    stable_id, resolved_udid = extract_device_identity(details)
    device_fingerprint = hashlib.sha256(stable_id.encode("utf-8")).hexdigest()[:16] if stable_id else None

    apps_json = devicectl_json(
        ["device", "info", "apps", "--include-all-apps", "--device", args.device],
        timeout=45,
    )
    installed = extract_installed_bundles(apps_json)
    temp_app_present = any(
        b == args.bundle_id or b.startswith(args.bundle_id + ".") for b in installed
    )

    target_udid = args.udid or resolved_udid
    lockdown_disk = query_lockdown_disk_usage(target_udid)
    after_snapshot = {
        "amount_data_available_bytes": (lockdown_disk or {}).get("AmountDataAvailable"),
        "total_data_available_bytes": (lockdown_disk or {}).get("TotalDataAvailable"),
    }

    delta = None
    if args.before_json:
        before_snapshot = json.loads(Path(args.before_json).read_text(encoding="utf-8"))
        delta = summarize_storage_delta(before_snapshot, after_snapshot)

    backup_report = None
    container_summary = None
    backup_ok = True
    if args.backup_manifest:
        manifest_path = Path(args.backup_manifest)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        backup_source = manifest.get("source") or "Library"
        bundles = manifest.get("bundles", [])
        with tempfile.TemporaryDirectory(prefix="tvos-reclaim-verify-") as td:
            tmp_root = Path(td)
            for bid in bundles:
                dest = tmp_root / bid
                dest.mkdir(parents=True, exist_ok=True)
                run_cmd(
                    [
                        "xcrun",
                        "devicectl",
                        "device",
                        "copy",
                        "from",
                        "--device",
                        args.device,
                        "--domain-type",
                        "appDataContainer",
                        "--domain-identifier",
                        bid,
                        "--source",
                        backup_source,
                        "--destination",
                        str(dest),
                    ],
                    timeout=240,
                    check=False,
                )
            backup_ok, backup_report = verify_backup_manifest(
                manifest_path,
                compare_root=tmp_root,
                expected_device_identifier=device_fingerprint,
                require_non_empty=True,
            )
            container_summary = summarize_local_containers(tmp_root, bundles)

    result = {
        "status": "PASS" if (not temp_app_present and backup_ok) else "FAIL",
        "tool_version": TOOL_VERSION,
        "temp_reclaim_app_present": temp_app_present,
        "installed_app_count": len(installed),
        "storage_delta": delta,
        "backup_verification": backup_report,
        "container_summary": container_summary,
    }
    write_json_out(args.json_out, result)
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "PASS" else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tvos_cache_reclaim",
        description=(
            "Legitimately reclaim tvOS CacheDelete-marked purgeable system caches on Apple TV "
            "using 100% Apple-public APIs and standard Xcode tools."
        ),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {TOOL_VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    # audit
    p_audit = sub.add_parser("audit", help="Inspect Apple TV storage, installed apps, and optional app containers (read-only).")
    p_audit.add_argument("--device", required=True, help="CoreDevice identifier, name, or UUID for xcrun devicectl.")
    p_audit.add_argument("--udid", help="Optional device UDID override for pymobiledevice3 lockdown get.")
    p_audit.add_argument(
        "--bundle-id",
        action="append",
        default=[],
        help="Optional app bundle ID to inspect container file/cache size in batch (repeatable).",
    )
    p_audit.add_argument("--json-out", help="Optional path to write structured machine-readable audit JSON report.")
    p_audit.set_defaults(func=cmd_audit)

    # backup
    p_backup = sub.add_parser(
        "backup",
        help="Phase 0: Back up app containers via devicectl and generate SHA256SUMS.txt + manifest.json.",
    )
    p_backup.add_argument("--device", required=True, help="CoreDevice identifier, name, or UUID.")
    p_backup.add_argument(
        "--bundle-id",
        action="append",
        required=True,
        help="App bundle identifier to back up (repeatable).",
    )
    p_backup.add_argument("--out", required=True, help="Output directory for backed-up files and manifest.")
    p_backup.add_argument("--source", default="Library", help="Container subdirectory to back up (default: Library).")
    p_backup.add_argument(
        "--exclude-glob",
        action="append",
        default=[],
        help="Optional filename/path glob to exclude from backup manifest (repeatable, e.g. '*.img').",
    )
    p_backup.add_argument("--json-out", help="Optional path to write structured backup & batch container summary JSON.")
    p_backup.set_defaults(func=cmd_backup)

    # build
    p_build = sub.add_parser(
        "build",
        help="Compile the 100%% public-API tvOS reclaim utility (.app + .ipa) with layered Assets.car icons.",
    )
    p_build.add_argument(
        "--out",
        "--output",
        dest="out",
        required=True,
        help="Output directory for build artifacts, or direct .ipa output file path.",
    )
    p_build.add_argument("--bundle-id", default=DEFAULT_BUNDLE_ID, help=f"App bundle ID (default: {DEFAULT_BUNDLE_ID}).")
    p_build.add_argument("--display-name", default=DEFAULT_DISPLAY_NAME, help=f"Display name (default: {DEFAULT_DISPLAY_NAME}).")
    p_build.add_argument("--executable-name", default=DEFAULT_EXECUTABLE, help=f"Executable name (default: {DEFAULT_EXECUTABLE}).")
    p_build.add_argument("--min-os", default=DEFAULT_MIN_OS, help=f"Minimum tvOS version (default: {DEFAULT_MIN_OS}).")
    p_build.add_argument(
        "--incremental",
        action="store_true",
        help="Reuse unchanged Assets.car and arm64 binary via SHA-256 build stamps for fast incremental builds.",
    )
    p_build.add_argument("--unsigned", action="store_true", help="Skip code signing and emit an unsigned .app/.ipa.")
    p_build.add_argument("--team-id", help="Optional Apple Developer Team ID (informational/metadata).")
    p_build.add_argument("--identity", help="Optional codesign signing identity (requires --profile when not --unsigned).")
    p_build.add_argument("--profile", help="Path to tvOS .mobileprovision (entitlements are derived automatically).")
    p_build.add_argument(
        "--sign-cmd",
        help="Optional external signing command template supporting {unsigned_ipa}, {signed_ipa}, {app_bundle}.",
    )
    p_build.add_argument("--json-out", help="Optional path to write structured build metadata JSON.")
    p_build.set_defaults(func=cmd_build)

    # reclaim
    p_reclaim = sub.add_parser(
        "reclaim",
        help="Phase 1: Apply bounded stepped CacheDelete pressure, then cleanly uninstall the temp app.",
    )
    p_reclaim.add_argument("--device", required=True, help="CoreDevice identifier, name, or UUID.")
    p_reclaim.add_argument("--app", help="Path to signed .app bundle or signed .ipa to install temporarily.")
    p_reclaim.add_argument(
        "--bundle-id",
        help="Optional expected bundle ID (validated against --app Info.plist CFBundleIdentifier).",
    )
    p_reclaim.add_argument(
        "--backup-manifest",
        help="Path to Phase 0 manifest.json (verified for SHA-256, non-empty content, and device match).",
    )
    p_reclaim.add_argument(
        "--acknowledge-no-backup",
        action="store_true",
        help="Explicitly bypass the Phase 0 backup gate (use only if no app stores important data in Library/Caches).",
    )
    p_reclaim.add_argument(
        "--allow-reinstall",
        action="store_true",
        help="Allow reinstalling/uninstalling if the reclaim app bundle ID is already present on the device.",
    )
    p_reclaim.add_argument("--waves-preset", choices=("multi", "single"), default="multi", help="Wave schedule preset.")
    p_reclaim.add_argument("--mode", choices=("temp", "caches", "prealloc"), default="temp", help="Target allocation mode.")
    p_reclaim.add_argument("--pause-mib", type=int, default=256, help="Low-water pause threshold in MiB (default: 256).")
    p_reclaim.add_argument("--floor-mib", type=int, default=160, help="Hard safety floor in MiB (range: 128-16384, default: 160).")
    p_reclaim.add_argument(
        "--cooldown-s",
        type=int,
        default=75,
        help="Seconds to wait for tvOS deleted (~32-35s batch cooldown; default: 75).",
    )
    p_reclaim.add_argument("--max-waves", type=int, default=24, help="Max CacheDelete rebound waves per launch (default: 24).")
    p_reclaim.add_argument("--max-alloc-gb", type=int, default=48, help="Safety cap on peak temporary allocation in GB.")
    p_reclaim.add_argument("--wave-timeout-s", type=int, default=540, help="Per-wave polling timeout in seconds.")
    p_reclaim.add_argument("--reboot", action="store_true", help="Request a normal full reboot after uninstall to flush APFS.")
    p_reclaim.add_argument("--keep-installed", action="store_true", help="Do not uninstall the temp reclaim app after completion.")
    p_reclaim.add_argument("--dry-run", action="store_true", help="Validate gates & print wave plan without touching any device.")
    p_reclaim.add_argument("--json-out", help="Optional path to write structured reclaim plan or completion JSON.")
    p_reclaim.set_defaults(func=cmd_reclaim)

    # verify
    p_verify = sub.add_parser(
        "verify",
        help="Phase 2: Verify temp app is uninstalled, compare storage before/after, and check backup SHA-256.",
    )
    p_verify.add_argument("--device", required=True, help="CoreDevice identifier, name, or UUID.")
    p_verify.add_argument("--udid", help="Optional device UDID override for pymobiledevice3 lockdown get.")
    p_verify.add_argument("--bundle-id", default=DEFAULT_BUNDLE_ID, help="Temporary reclaim app bundle ID to verify absent.")
    p_verify.add_argument("--before-json", help="Optional audit JSON captured prior to reclamation.")
    p_verify.add_argument("--backup-manifest", help="Optional Phase 0 manifest.json to re-verify against live device.")
    p_verify.add_argument("--json-out", help="Optional path to write structured verification report JSON.")
    p_verify.set_defaults(func=cmd_verify)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ReclaimError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
