# appletv-cache-reclaim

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

[English Guide](#english-guide) · [🎮 Apple TV 4K & Switch Porting Use Case](#-built-for-apple-tv-4k-gaming--switch-game-ports) · [中文说明](#中文说明) · [Deep Dive (`HOW-IT-WORKS.md`)](./docs/HOW-IT-WORKS.md)

---

## English Guide

### Why Does Apple TV Run Out of Space?

Even after you set **Settings → Screen Saver → Download Frequency → Never**, tvOS **does not delete** the 20–30 GB of 4K HDR Aerial `.mov` videos it previously downloaded into system-isolated `/private/var` containers. Instead, those files remain on flash as **Purgeable** (`TotalDataAvailable - AmountDataAvailable`) until the system daemon `deleted` (`CacheDelete`) receives real low-storage pressure from a foreground app.

`appletv-cache-reclaim` triggers that official reclamation path safely:
- **100% Apple-public APIs**: `UIKit`, `Foundation`, POSIX `open`/`write`/`unlink`/`statfs`, and standard Xcode (`xcrun devicectl`, `clang`, `actool`, `assetutil`).
- **Mandatory Phase 0 Backup Gate**: Refuses to run reclamation until you verify a SHA-256 backup manifest (`--backup-manifest`) or explicitly pass `--acknowledge-no-backup`.
- **Empirical `deleted` Cooldown Handling**: Waits **`75s`** (`--cooldown-s 75`) at the low-water mark (`--pause-mib 256`, hard safety floor `--floor-mib 160`, clamped `>= 128 MiB`) to bridge tvOS `deleted`'s observed **~32–35 second** batch cooldown.
- **Zero Residue**: Unlinks 100% of temporary files after every wave, automatically uninstalls the temporary utility app in a `finally` block, and supports optional normal full reboot (`--reboot`) to flush APFS extents.

### 🎮 Built for Apple TV 4K Gaming & Switch Game Ports

Apple TV 4K (A15 Bionic) is a surprisingly capable living-room micro-console: with native Metal translation layers and sideloaded builds, it can run **Nintendo Switch game ports at a locked 60 fps**, alongside emulators and media apps.

However, the **64 GB Apple TV 4K** quickly hits a wall when tvOS silently holds **25–30 GB of hidden system cache**:
- Large 3D Switch ports require **3–6 GB each** for `RomFS` assets and pre-warmed Metal shader caches (PSO caches).
- When real physical free space (`AmountDataAvailable`) drops too low, tvOS `CacheDelete` starts **silently evicting sideloaded apps' `Library/Caches/`**, wiping multi-GB game assets mid-week.
- With **`appletv-cache-reclaim`**, reclaiming **`+23.31 GB`** turns a cramped 64 GB Apple TV 4K into a spacious gaming box capable of keeping **3+ full-size 3D Switch ports installed side-by-side** (with all saves, shaders, and settings intact) while still leaving **~24.5 GB** of headroom — no factory reset, no re-pairing, no jailbreak.

> **Disclaimer**: This repository is strictly a clean, open-source tvOS storage-reclamation utility. It does **not** include, distribute, or link to any copyrighted game files, ROMs, firmware, or encryption keys.

### Verified Real-World Result (Anonymized 64 GB Apple TV 4K)

| Stage | Physical Free (`AmountDataAvailable`) | Net Change |
|---|---:|---:|
| Before reclamation (baseline) | `5.95 GB` | — |
| After 4 stepped `CacheDelete` waves + uninstall + reboot | **`29.26 GB`** | **`+23.31 GB` (>96% of purgeable system cache reclaimed)** |

### Warning: Back Up Important `Library/Caches` First

Under low-storage pressure, tvOS `CacheDelete` is allowed to purge **any** app's `Library/Caches/` directory. While system Aerial caches are usually evicted first, some media apps or sideloaded apps keep local profiles, caches, or saves inside `Library/Caches/`. **Always run Phase 0 `backup` before `reclaim`.**

### Requirements

- macOS with **Xcode** installed (tvOS SDK + `xcrun devicectl`, `clang`, `actool`, `assetutil`, `swift`)
- Python 3.9+ (standard library only — **zero pip dependencies**)
- Apple TV paired with Xcode (`Window → Devices and Simulators`)
- Optional: `pymobiledevice3` on `PATH` for reading Lockdown `com.apple.disk_usage` (`AmountDataAvailable` / `TotalDataAvailable`)
- Code signing identity + tvOS provisioning profile (or any external signing command via `--sign-cmd`)

### CLI Quick Start

```bash
# 1. Inspect available commands
python3 cli/tvos_cache_reclaim.py --help

# 2. Phase 0: Audit current storage & installed apps (read-only)
python3 cli/tvos_cache_reclaim.py audit \
  --device "Living Room Apple TV" \
  --json-out ./backups/before-audit.json

# 3. Phase 0: Back up any app containers that hold important data in Library/Caches
python3 cli/tvos_cache_reclaim.py backup \
  --device "Living Room Apple TV" \
  --bundle-id "com.example.mediaapp" \
  --exclude-glob "*.img" \
  --out ./backups/pre-purge

# 4. Build the temporary foreground tvOS reclaim utility (includes compiled Assets.car icons)
#    Use --unsigned to test compilation without signing:
python3 cli/tvos_cache_reclaim.py build \
  --out ./build \
  --bundle-id "com.example.appletv.cachereclaim" \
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

### Installing as an Agent Skill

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

### Running Offline Unit Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## 中文说明

### 为什么 Apple TV 明明没装几个应用却空间告急？

在 Apple TV 设置里把航拍屏保改成**「永不下载」**，只会阻止**以后**下载新视频，**不会**立刻删除过去已经下载到系统隔离区（`/private/var`）里的 20–30 GB 4K HDR 航拍 `.mov` 缓存。这部分空间被系统登记为 `CacheDelete` 可清除空间（`TotalDataAvailable - AmountDataAvailable`），只有当前台应用真正触发低空间水位时，tvOS 系统守护进程 `deleted` 才会按批次回收它们。

本工具完全基于**苹果 100% 公开合规 API**（无越狱、无漏洞、无私有框架）：
- **强制 Phase 0 备份闸门**：开始回收前强制校验备份清单 `SHA-256`（`--backup-manifest`），或由用户显式声明 `--acknowledge-no-backup`。
- **针对 tvOS `deleted` 冷却规律优化**：真机实测发现 `deleted` 每批清理航拍缓存之间有约 **32–35 秒**内部冷却期，因此默认使用 **`--cooldown-s 75`**、`--pause-mib 256`、`--floor-mib 160`（代码硬限底线 `>= 128 MiB`，绝不把磁盘写死到 `0 B`）。
- **零残留收尾**：每轮结束自动 `unlink` 全部临时文件，`reclaim` 在 `finally` 中自动卸载临时工具 App，并支持 `--reboot` 执行一次正常重启刷新 APFS 块分配。

### 🎮 专为 Apple TV 4K 大型侧载与 Switch 移植游戏打造

Apple TV 4K（A15 芯片）其实是台被严重低估的客厅游戏机——配合原生 Metal 翻译层与自签侧载方案，在 Apple TV 4K 上已经可以 **满血 60 fps 流畅运行多款 Nintendo Switch 移植大作**（以及各类主机模拟器与 4K 影音库）。

但 **64 GB 版 Apple TV 4K** 最大的绊脚石就是存储焦虑：
- 大型 3D Switch 移植游戏单款就需要 **3–6 GB** 存放 `RomFS` 资源与预热 Metal 着色器缓存（PSO 缓存）；
- 当 tvOS 系统隔离区悄悄占满 25–30 GB 航拍屏保缓存、物理可用空间见底时，`CacheDelete` 会开始**静默清理侧载应用的 `Library/Caches/`**，导致刚传好的大体积游戏资源莫名其妙被删掉；
- 用 **`appletv-cache-reclaim`** 一键安全释放 **`+23.31 GB`** 后，**不用还原出厂设置、不用重新配对登录、不用越狱、存档零丢失**，64 GB Apple TV 4K 立刻可以同时常驻 **3 款以上大型 3D Switch 移植大作**，并且依然保留约 **24.5 GB** 充裕余量！

> **合规声明**：本仓库仅为纯粹的开源 tvOS 存储空间回收工具与 Agent Skill，**不提供、不包含、也不链接任何游戏 ROM、固件或密钥文件**。

### 真机匿名实测效果（64 GB Apple TV 4K）

- **清理前物理空闲（`AmountDataAvailable`）**：`5.95 GB`（系统隔离区占用约 `28.9 GB`）
- **多波阶梯回收 + 卸载临时 App + 正常重启后**：**`29.26 GB`**
- **净释放真实可用空间**：**`+23.31 GB`**（非应用可清除系统隔离缓存回收率 **>96%**）

### 适用痛点与常见场景

- Apple TV 4K 显示存储空间不足，但「管理储存空间」里所有已装 App 加起来只有几 GB；
- 已经把 Apple TV 航拍屏保改成「永不下载」，但系统数据 / 系统隔离区（Purgeable Cache）依然死占 20–30 GB 释放不出来；
- 在 Apple TV 4K 上玩 **Switch 移植游戏**、主机模拟器或侧载大型应用时，应用缓存 / `RomFS` 反复被 tvOS `CacheDelete` 静默清除；
- 希望直接作为 **Agent Skill** 安装给 Antigravity / Claude Code / Codex，由 AI 助手全自动完成「审计 → 备份校验 → 多波回收 → 重启复核」。

### 安全提醒

触发 tvOS `CacheDelete` 期间，系统有权清理**任意**应用容器的 `Library/Caches/`。部分播放器或自签应用可能会把配置、缓存或存档放在 `Library/Caches/` 内。执行 `reclaim` 前**务必先执行 Phase 0 `backup`** 保留 `SHA256SUMS.txt` 与 `manifest.json`，结束后通过 `verify` 逐字节复核。

### 深度原理文档

详见 [docs/HOW-IT-WORKS.md](./docs/HOW-IT-WORKS.md)。

## License

[MIT](./LICENSE)
