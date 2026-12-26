# appletv-cache-reclaim

<p align="center">
  <strong>English</strong> | <a href="./README.zh-CN.md">简体中文</a>
</p>

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Platform](https://img.shields.io/badge/Platform-macOS%20%7C%20tvOS-black.svg)](#requirements)
[![Dependencies](https://img.shields.io/badge/Python-Zero%20Dependencies-green.svg)](#cli-quick-start)
[![API](https://img.shields.io/badge/Apple%20API-100%25%20Public-brightgreen.svg)](#why-does-apple-tv-run-out-of-space)
[![Agent Skill](https://img.shields.io/badge/Agent%20Skill-Antigravity%20%7C%20Claude%20Code%20%7C%20Codex-purple.svg)](#installing-as-an-agent-skill)

Reclaim **20+ GB** of hidden tvOS `CacheDelete`-marked **Purgeable system cache** (such as previously downloaded 4K HDR Aerial screensaver videos) on Apple TV 4K — **without factory resetting, jailbreaking, or using private APIs**.

Built for Apple TV 4K power users, sideloading enthusiasts, and **Apple TV 4K Switch game porting / emulation** setups that need every gigabyte of flash storage for large multi-GB games (`RomFS`, shader caches, and media libraries).

Packaged as both:
1. A **zero-dependency macOS Python 3 CLI** (`cli/tvos_cache_reclaim.py`) + **pure-Xcode tvOS foreground utility** (`app/`), and
2. A standards-compliant **Agent Skill** (`SKILL.md` & `skills/appletv-cache-reclaim/SKILL.md`) for **Antigravity**, **Claude Code**, and **Codex**.

---

## Why Does Apple TV Run Out of Space?

Even after you set **Settings → Screen Saver → Download Frequency → Never**, tvOS **does not delete** the 20–30 GB of 4K HDR Aerial `.mov` videos it previously downloaded into system-isolated `/private/var` containers. Instead, those files remain on flash as **Purgeable** (`TotalDataAvailable - AmountDataAvailable`) until the system daemon `deleted` (`CacheDelete`) receives real low-storage pressure from a foreground app.

`appletv-cache-reclaim` triggers that official reclamation path safely:
- **100% Apple-public APIs**: `UIKit`, `Foundation`, POSIX `open`/`write`/`unlink`/`statfs`, and standard Xcode (`xcrun devicectl`, `clang`, `actool`, `assetutil`).
- **Mandatory Phase 0 Backup Gate**: Refuses to run reclamation until you verify a SHA-256 backup manifest (`--backup-manifest`) or explicitly pass `--acknowledge-no-backup`.
- **Empirical `deleted` Cooldown Handling**: Waits **`75s`** (`--cooldown-s 75`) at the low-water mark (`--pause-mib 256`, hard safety floor `--floor-mib 160`, clamped `>= 128 MiB`) to bridge tvOS `deleted`'s observed **~32–35 second** batch cooldown.
- **Zero Residue**: Unlinks 100% of temporary files after every wave, automatically uninstalls the temporary utility app in a `finally` block, and supports optional normal full reboot (`--reboot`) to flush APFS extents.

## Built for Apple TV 4K Gaming & Switch Game Ports

Apple TV 4K (A15 Bionic) is a surprisingly capable living-room micro-console: with native Metal translation layers and sideloaded builds, it can run **Nintendo Switch game ports at a locked 60 fps**, alongside emulators and 4K media apps.

However, the **64 GB Apple TV 4K** quickly hits a wall when tvOS silently holds **25–30 GB of hidden system cache**:
- Large 3D Switch ports require **3–6 GB each** for `RomFS` assets and pre-warmed Metal shader caches (PSO caches).
- When real physical free space (`AmountDataAvailable`) drops too low, tvOS `CacheDelete` starts **silently evicting sideloaded apps' `Library/Caches/`**, wiping multi-GB game assets mid-week.
- With **`appletv-cache-reclaim`**, reclaiming **`+23.31 GB`** turns a cramped 64 GB Apple TV 4K into a spacious gaming box capable of keeping **3+ full-size 3D Switch ports installed side-by-side** (with all saves, shaders, and settings intact) while still leaving **~24.5 GB** of headroom — no factory reset, no re-pairing, no jailbreak.

> **Disclaimer**: This repository is strictly a clean, open-source tvOS storage-reclamation utility. It does **not** include, distribute, or link to any copyrighted game files, ROMs, firmware, or encryption keys.

## Verified Real-World Result (Anonymized 64 GB Apple TV 4K)

| Stage | Physical Free (`AmountDataAvailable`) | Net Change |
|---|---:|---:|
| Before reclamation (baseline) | `5.95 GB` | — |
| After 4 stepped `CacheDelete` waves + uninstall + reboot | **`29.26 GB`** | **`+23.31 GB` (>96% of purgeable system cache reclaimed)** |

## Warning: Back Up Important `Library/Caches` First

Under low-storage pressure, tvOS `CacheDelete` is allowed to purge **any** app's `Library/Caches/` directory. While system Aerial caches are usually evicted first, some media apps or sideloaded apps keep local profiles, caches, or saves inside `Library/Caches/`. **Always run Phase 0 `backup` before `reclaim`.**

## Requirements

- macOS with **Xcode** installed (tvOS SDK + `xcrun devicectl`, `clang`, `actool`, `assetutil`, `swift`)
- Python 3.9+ (standard library only — **zero pip dependencies**)
- Apple TV paired with Xcode (`Window → Devices and Simulators`)
- Optional: `pymobiledevice3` on `PATH` for reading Lockdown `com.apple.disk_usage` (`AmountDataAvailable` / `TotalDataAvailable`)
- Code signing identity + tvOS provisioning profile (or any external signing command via `--sign-cmd`)

## CLI Quick Start

```bash
# 1. Inspect available commands
python3 cli/tvos_cache_reclaim.py --help

# 2. Phase 0: Audit current storage, installed apps, & optional batch container sizes (read-only)
python3 cli/tvos_cache_reclaim.py audit \
  --device "Living Room Apple TV" \
  --bundle-id "com.example.mediaapp" \
  --bundle-id "com.example.gameport" \
  --json-out ./backups/before-audit.json

# 3. Phase 0: Back up any app containers that hold important data in Library/Caches
python3 cli/tvos_cache_reclaim.py backup \
  --device "Living Room Apple TV" \
  --bundle-id "com.example.mediaapp" \
  --exclude-glob "*.img" \
  --out ./backups/pre-purge \
  --json-out ./backups/backup-report.json

# 4. Build the temporary foreground tvOS reclaim utility (includes compiled Assets.car icons)
#    Add --incremental to reuse unchanged Assets.car & arm64 binary via SHA-256 build stamps:
python3 cli/tvos_cache_reclaim.py build \
  --out ./build \
  --bundle-id "com.example.appletv.cachereclaim" \
  --incremental \
  --unsigned

#    Or sign directly with your Apple Development identity & provisioning profile:
python3 cli/tvos_cache_reclaim.py build \
  --out ./build \
  --bundle-id "com.example.appletv.cachereclaim" \
  --identity "Apple Development: Your Name (TEAMID)" \
  --profile /path/to/tvos.mobileprovision

# 5. Phase 1: Dry-run first to inspect safety gate & wave schedule
python3 cli/tvos_cache_reclaim.py reclaim \
  --device "Living Room Apple TV" \
  --app ./build/Payload/TVStorageReclaim.app \
  --bundle-id "com.example.appletv.cachereclaim" \
  --backup-manifest ./backups/pre-purge/manifest.json \
  --dry-run

# 6. Phase 1: Execute stepped CacheDelete reclamation + automatic uninstall + reboot
python3 cli/tvos_cache_reclaim.py reclaim \
  --device "Living Room Apple TV" \
  --app ./build/Payload/TVStorageReclaim.app \
  --bundle-id "com.example.appletv.cachereclaim" \
  --backup-manifest ./backups/pre-purge/manifest.json \
  --waves-preset multi \
  --pause-mib 256 \
  --floor-mib 160 \
  --cooldown-s 75 \
  --reboot

# 7. Phase 2: Verify temp app is removed, inspect reclaimed GB, and check backup SHA-256
python3 cli/tvos_cache_reclaim.py verify \
  --device "Living Room Apple TV" \
  --bundle-id "com.example.appletv.cachereclaim" \
  --before-json ./backups/before-audit.json \
  --backup-manifest ./backups/pre-purge/manifest.json
```

## Installing as an Agent Skill

Because the skill invokes `cli/tvos_cache_reclaim.py` and compiles `app/`, keep the repository checkout accessible (or copy `cli/`, `app/`, and `docs/` alongside `SKILL.md` inside the skill folder):

```bash
# Option A: Clone the repository and install the entire folder as a skill
git clone https://github.com/kneeyard126/appletv-cache-reclaim.git ~/.gemini/config/skills/appletv-cache-reclaim

# Option B: Keep the repo anywhere and set APPLETV_CACHE_RECLAIM_DIR
git clone https://github.com/kneeyard126/appletv-cache-reclaim.git /path/to/appletv-cache-reclaim
export APPLETV_CACHE_RECLAIM_DIR="/path/to/appletv-cache-reclaim"
cp -R "${APPLETV_CACHE_RECLAIM_DIR}/skills/appletv-cache-reclaim" ~/.gemini/config/skills/
```

Supported skill roots:
- **Antigravity (workspace)**: `<project>/.agents/skills/appletv-cache-reclaim/`
- **Antigravity (global)**: `~/.gemini/config/skills/appletv-cache-reclaim/`
- **Claude Code / Codex**: `~/.claude/skills/appletv-cache-reclaim/` or `~/.codex/skills/appletv-cache-reclaim/`

## Running Offline Unit Tests

```bash
python3 -m unittest discover -s tests -v
```

## Deep Dive

For full technical details on tvOS `CacheDelete` / `deleted` cooldown behavior, safety bounds, and container verification, see [docs/HOW-IT-WORKS.md](./docs/HOW-IT-WORKS.md).

## License

[MIT](./LICENSE)
