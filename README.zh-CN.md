# appletv-cache-reclaim

<p align="center">
  <a href="./README.md">English</a> | <strong>简体中文</strong>
</p>

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Platform](https://img.shields.io/badge/Platform-macOS%20%7C%20tvOS-black.svg)](#环境要求)
[![Dependencies](https://img.shields.io/badge/Python-Zero%20Dependencies-green.svg)](#命令行快速开始)
[![API](https://img.shields.io/badge/Apple%20API-100%25%20Public-brightgreen.svg)](#为什么-apple-tv-明明没装几个应用却空间告急)
[![Agent Skill](https://img.shields.io/badge/Agent%20Skill-Antigravity%20%7C%20Claude%20Code%20%7C%20Codex-purple.svg)](#安装为-agent-skill)

在**不还原出厂设置、不越狱、不使用任何私有 API**的前提下，一键安全回收 Apple TV 4K 系统隔离区中被 tvOS `CacheDelete` 占用的 **20+ GB 可清除缓存**（例如此前下载的 4K HDR 航拍屏保视频）。

专为 Apple TV 4K 进阶玩家、自签侧载用户，以及 **Apple TV 4K Switch 移植游戏 / 主机模拟器玩家**打造，帮 64 GB 机器抢回每一 GB 真实闪存空间。

本项目同时打包为：
1. **零依赖 macOS Python 3 命令行工具**（`cli/tvos_cache_reclaim.py`）+ **纯 Xcode 编译的 tvOS 前台回收应用**（`app/`）；
2. **标准 Agent Skill**（`SKILL.md` 与 `skills/appletv-cache-reclaim/SKILL.md`），可直接装入 **Antigravity**、**Claude Code** 和 **Codex** 全自动执行。

---

## 为什么 Apple TV 明明没装几个应用却空间告急？

在 Apple TV 设置里把航拍屏保改成**「永不下载」**，只会阻止**以后**下载新视频，**不会**立刻删除过去已经下载到系统隔离区（`/private/var`）里的 20–30 GB 4K HDR 航拍 `.mov` 缓存。这部分空间被系统登记为 `CacheDelete` 可清除空间（`TotalDataAvailable - AmountDataAvailable`），只有当前台应用真正触发低空间水位时，tvOS 系统守护进程 `deleted` 才会按批次回收它们。

`appletv-cache-reclaim` 通过苹果官方合规路径安全触发这套回收机制：
- **100% 苹果公开合规 API**：仅使用 `UIKit`、`Foundation`、POSIX `open`/`write`/`unlink`/`statfs` 与标准 Xcode 工具链（`xcrun devicectl`、`clang`、`actool`、`assetutil`）。
- **强制 Phase 0 备份闸门**：开始回收前强制校验备份清单 `SHA-256`（`--backup-manifest`），或由用户显式声明 `--acknowledge-no-backup`。
- **针对 tvOS `deleted` 冷却规律优化**：真机实测发现 `deleted` 每批清理航拍缓存之间有约 **32–35 秒**内部冷却期，因此默认使用 **`--cooldown-s 75`**、`--pause-mib 256`、`--floor-mib 160`（代码硬限底线 `>= 128 MiB`，绝不把磁盘写死到 `0 B`）。
- **零残留收尾**：每轮结束自动 `unlink` 全部临时文件，`reclaim` 在 `finally` 中自动卸载临时工具 App，并支持 `--reboot` 执行一次正常重启刷新 APFS 块分配。

## 专为 Apple TV 4K 大型侧载与 Switch 移植游戏打造

Apple TV 4K（A15 芯片）其实是台被严重低估的客厅游戏机——配合原生 Metal 翻译层与自签侧载方案，在 Apple TV 4K 上已经可以 **满血 60 fps 流畅运行多款 Nintendo Switch 移植大作**（以及各类主机模拟器与 4K 影音库）。

但 **64 GB 版 Apple TV 4K** 最大的绊脚石就是存储焦虑：
- 大型 3D Switch 移植游戏单款就需要 **3–6 GB** 存放 `RomFS` 资源与预热 Metal 着色器缓存（PSO 缓存）；
- 当 tvOS 系统隔离区悄悄占满 25–30 GB 航拍屏保缓存、物理可用空间见底时，`CacheDelete` 会开始**静默清理侧载应用的 `Library/Caches/`**，导致刚传好的大体积游戏资源莫名其妙被删掉；
- 用 **`appletv-cache-reclaim`** 一键安全释放 **`+23.31 GB`** 后，**不用还原出厂设置、不用重新配对登录、不用越狱、存档零丢失**，64 GB Apple TV 4K 立刻可以同时常驻 **3 款以上大型 3D Switch 移植大作**，并且依然保留约 **24.5 GB** 充裕余量！

> **合规声明**：本仓库仅为纯粹的开源 tvOS 存储空间回收工具与 Agent Skill，**不提供、不包含、也不链接任何游戏 ROM、固件或密钥文件**。

## 真机匿名实测效果（64 GB Apple TV 4K）

| 阶段 | 物理可用空间（`AmountDataAvailable`） | 净变化 |
|---|---:|---:|
| 清理前（基线，系统隔离区占用约 `28.9 GB`） | `5.95 GB` | — |
| 多波阶梯 `CacheDelete` 回收 + 卸载临时 App + 正常重启后 | **`29.26 GB`** | **`+23.31 GB`（非应用可清除系统缓存回收率 >96%）** |

## 适用痛点与常见场景

- Apple TV 4K 提示存储空间不足，但「管理储存空间」里所有已装 App 加起来只有几 GB；
- 已经把 Apple TV 航拍屏保改成「永不下载」，但系统数据 / 系统隔离区（Purgeable Cache）依然死占 20–30 GB 释放不出来；
- 在 Apple TV 4K 上玩 **Switch 移植游戏**、主机模拟器或侧载大型应用时，应用缓存 / `RomFS` 反复被 tvOS `CacheDelete` 静默清除；
- 希望直接作为 **Agent Skill** 安装给 Antigravity / Claude Code / Codex，由 AI 助手全自动完成「审计 → 备份校验 → 多波回收 → 重启复核」。

## 安全提醒：务必先备份关键应用的 `Library/Caches`

触发 tvOS `CacheDelete` 低空间压力期间，系统有权清理**任意**应用容器的 `Library/Caches/`。尽管系统通常会优先淘汰航拍屏保缓存，但部分影音播放器、模拟器或自签应用可能会把配置、缓存甚至存档放在 `Library/Caches/` 内。执行 `reclaim` 前**务必先运行 Phase 0 `backup`**，生成 `SHA256SUMS.txt` 与 `manifest.json`，结束后通过 `verify` 逐字节复核。

## 环境要求

- 安装了 **Xcode** 的 macOS（包含 tvOS SDK、`xcrun devicectl`、`clang`、`actool`、`assetutil`、`swift`）
- Python 3.9+（仅依赖标准库，**无需 `pip install` 任何第三方包**）
- Apple TV 已与 Xcode 完成配对（`Window → Devices and Simulators`）
- 可选：`PATH` 中有 `pymobiledevice3`，用于读取 Lockdown `com.apple.disk_usage`（`AmountDataAvailable` / `TotalDataAvailable`）
- Apple Development 签名证书 + tvOS 描述文件（或通过 `--sign-cmd` 接入你现有的外部签名工具）

## 命令行快速开始

```bash
# 1. 查看所有子命令说明
python3 cli/tvos_cache_reclaim.py --help

# 2. Phase 0：只读审计当前空间、已装应用及多容器批量容量汇总
python3 cli/tvos_cache_reclaim.py audit \
  --device "Living Room Apple TV" \
  --bundle-id "com.example.mediaapp" \
  --bundle-id "com.example.gameport" \
  --json-out ./backups/before-audit.json

# 3. Phase 0：备份把重要数据放在 Library/Caches 里的应用容器（输出批量容器大小 JSON）
python3 cli/tvos_cache_reclaim.py backup \
  --device "Living Room Apple TV" \
  --bundle-id "com.example.mediaapp" \
  --exclude-glob "*.img" \
  --out ./backups/pre-purge \
  --json-out ./backups/backup-report.json

# 4. 编译临时前台 tvOS 回收工具（自动编译分层 Assets.car 图标）
#    支持 --incremental 基于 SHA-256 指纹增量复用未改动的 Assets.car 与二进制：
python3 cli/tvos_cache_reclaim.py build \
  --out ./build \
  --bundle-id "com.example.appletv.cachereclaim" \
  --incremental \
  --unsigned

#    或直接使用 Apple Development 证书和描述文件签名：
python3 cli/tvos_cache_reclaim.py build \
  --out ./build \
  --bundle-id "com.example.appletv.cachereclaim" \
  --identity "Apple Development: Your Name (TEAMID)" \
  --profile /path/to/tvos.mobileprovision

# 5. Phase 1：先 --dry-run 演练，确认安全闸门与多波参数
python3 cli/tvos_cache_reclaim.py reclaim \
  --device "Living Room Apple TV" \
  --app ./build/Payload/TVStorageReclaim.app \
  --bundle-id "com.example.appletv.cachereclaim" \
  --backup-manifest ./backups/pre-purge/manifest.json \
  --dry-run

# 6. Phase 1：正式执行多波阶梯 CacheDelete 回收 + 自动卸载临时 App + 正常重启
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

# 7. Phase 2：重启后核验临时 App 已卸载、统计净释放 GB，并逐字节校验备份 SHA-256
python3 cli/tvos_cache_reclaim.py verify \
  --device "Living Room Apple TV" \
  --bundle-id "com.example.appletv.cachereclaim" \
  --before-json ./backups/before-audit.json \
  --backup-manifest ./backups/pre-purge/manifest.json
```

## 安装为 Agent Skill

由于该 Skill 会调用 `cli/tvos_cache_reclaim.py` 并编译 `app/`，推荐直接将整个仓库克隆到 Skill 目录（或通过 `APPLETV_CACHE_RECLAIM_DIR` 指向本地仓库路径）：

```bash
# 方式 A：直接克隆整个仓库到 Skill 目录（最简单，推荐）
git clone https://github.com/kneeyard126/appletv-cache-reclaim.git ~/.gemini/config/skills/appletv-cache-reclaim

# 方式 B：仓库放任意路径，通过环境变量指向它
git clone https://github.com/kneeyard126/appletv-cache-reclaim.git /path/to/appletv-cache-reclaim
export APPLETV_CACHE_RECLAIM_DIR="/path/to/appletv-cache-reclaim"
cp -R "${APPLETV_CACHE_RECLAIM_DIR}/skills/appletv-cache-reclaim" ~/.gemini/config/skills/
```

支持的 Skill 目录：
- **Antigravity（工作区级）**：`<project>/.agents/skills/appletv-cache-reclaim/`
- **Antigravity（全局）**：`~/.gemini/config/skills/appletv-cache-reclaim/`
- **Claude Code / Codex**：`~/.claude/skills/appletv-cache-reclaim/` 或 `~/.codex/skills/appletv-cache-reclaim/`

## 运行离线单元测试

```bash
python3 -m unittest discover -s tests -v
```

## 深度技术原理

完整原理解析（tvOS `CacheDelete` / `deleted` 32–35 秒冷却机制、安全水位边界与容器核验逻辑）请见 [docs/HOW-IT-WORKS.md](./docs/HOW-IT-WORKS.md)。

## 开源协议

[MIT](./LICENSE)
