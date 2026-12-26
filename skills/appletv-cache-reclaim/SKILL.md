---
name: appletv-cache-reclaim
description: >-
  Safely reclaim gigabytes of tvOS CacheDelete-marked purgeable system cache
  (such as previously downloaded 4K HDR Aerial screensaver videos) on Apple TV
  using 100% Apple-public APIs and standard Xcode tools. Use when an Apple TV
  shows low usable free space despite few installed apps, or when the user asks
  to clear system-isolated / purgeable cache without factory resetting or
  jailbreaking.
---

# Apple TV Cache Reclaim Skill

> **Strict Compliance Boundary**: This workflow uses **100% Apple-public APIs**
> (`UIKit`, `Foundation`, POSIX `open`/`write`/`unlink`/`statfs`, and standard
> Xcode `xcrun devicectl` / `clang` / `actool`). **Never** use jailbreaks,
> exploits, private frameworks, or sandbox escapes.

## Why This Works

Setting Apple TV screensaver download frequency to **Never** only prevents
*future* Aerial downloads; it does **not** immediately delete 20–30 GB of
previously cached 4K HDR `.mov` assets stored in system-isolated `/private/var`
containers. Those assets are registered with tvOS `deleted` (`CacheDelete`) as
**Purgeable** (`TotalDataAvailable - AmountDataAvailable`), and tvOS only
evicts them when a foreground app applies real low-storage pressure.

See [../../docs/HOW-IT-WORKS.md](../../docs/HOW-IT-WORKS.md) for full technical details.

## Prerequisite: Locate the CLI Checkout

Before running commands below, resolve the repository root containing `cli/tvos_cache_reclaim.py` and `app/` (either two levels up from this `SKILL.md` in a full repo clone, or `$APPLETV_CACHE_RECLAIM_DIR`):

```bash
export REPO_DIR="${APPLETV_CACHE_RECLAIM_DIR:-$(pwd)}"
test -f "${REPO_DIR}/cli/tvos_cache_reclaim.py"
```

## Mandatory 4-Phase Workflow

Execute every phase in order. **Never skip Phase 0.**

### Phase 0 — Read-Only Audit & Mandatory Safety Backup Gate

Because tvOS `CacheDelete` may evict **any** app's `Library/Caches` directory
under low-storage pressure (and some tvOS apps/emulators store saves or user
state inside `Library/Caches`), you **must** back up critical containers before
reclamation:

1. Run read-only audit (optionally passing repeatable `--bundle-id` to inspect
   multi-bundle container & `Library/Caches` sizes in batch) and save the
   machine-readable pre-purge baseline JSON (`--json-out` is supported across
   all subcommands: `audit`, `backup`, `build`, `reclaim`, `verify`):
   ```bash
   python3 cli/tvos_cache_reclaim.py audit \
     --device "<APPLE_TV_DEVICE>" \
     --bundle-id "<APP_BUNDLE_ID_1>" \
     --json-out ./backups/before-audit.json
   ```
2. Back up every app container that may hold saves, profiles, or preferences
   (generates `SHA256SUMS.txt` and `manifest.json`):
   ```bash
   python3 cli/tvos_cache_reclaim.py backup \
     --device "<APPLE_TV_DEVICE>" \
     --bundle-id "<APP_BUNDLE_ID_1>" \
     --bundle-id "<APP_BUNDLE_ID_2>" \
     --exclude-glob "*.img" \
     --out ./backups/pre-purge-backup
   ```
3. **Hard Gate**: Do **not** proceed to Phase 1 without a verified
   `manifest.json` (unless the user explicitly confirms no app stores
   irreplaceable data in `Library/Caches` and authorizes `--acknowledge-no-backup`).

### Phase 1 — Build & Stepped Foreground `CacheDelete` Reclamation

1. Build the temporary foreground tvOS utility app (includes compiled layered
   `Assets.car` verified by `xcrun assetutil --info` — never ship blank icons):
   ```bash
   python3 cli/tvos_cache_reclaim.py build \
     --out ./build \
     --bundle-id "com.example.appletv.cachereclaim" \
     --identity "Apple Development: ..." \
     --profile /path/to/profile.mobileprovision
   ```
   *(Use `--unsigned` to verify compilation without signing, or `--sign-cmd` to
   integrate an external signing workflow.)*
2. Always preview the wave schedule first with `--dry-run`:
   ```bash
   python3 cli/tvos_cache_reclaim.py reclaim \
     --device "<APPLE_TV_DEVICE>" \
     --app ./build/Payload/TVStorageReclaim.app \
     --bundle-id "com.example.appletv.cachereclaim" \
     --backup-manifest ./backups/pre-purge-backup/manifest.json \
     --dry-run
   ```
3. Run bounded stepped reclamation using the empirically validated parameters:
   - **`--cooldown-s 75`** (critical: tvOS `deleted` enforces a **~32–35 second**
     internal cooldown between Aerial purge batches; shorter waits stop prematurely).
   - **`--pause-mib 256`**, **`--floor-mib 160`** (never drive disk space to `0 B`;
     the binary hard-clamps `floor >= 128 MiB` and `pause >= floor + 64 MiB`).
   - **`--waves-preset multi`** (steps through gentle probe → `NSTemporaryDirectory`
     → `Library/Caches` → final sweep, holding open FDs to non-compressible
     pseudo-random chunks and unlinking 100% of temporary files after each wave).
   - **`--reboot`** to flush deferred APFS extents cleanly after automatic uninstall:
   ```bash
   python3 cli/tvos_cache_reclaim.py reclaim \
     --device "<APPLE_TV_DEVICE>" \
     --app ./build/Payload/TVStorageReclaim.app \
     --bundle-id "com.example.appletv.cachereclaim" \
     --backup-manifest ./backups/pre-purge-backup/manifest.json \
     --waves-preset multi \
     --pause-mib 256 \
     --floor-mib 160 \
     --cooldown-s 75 \
     --reboot
   ```

### Phase 2 — Post-Reboot Verification & Lossless Restoration

1. Wait ~35 seconds for Apple TV to finish rebooting, then run independent
   verification:
   ```bash
   python3 cli/tvos_cache_reclaim.py verify \
     --device "<APPLE_TV_DEVICE>" \
     --bundle-id "com.example.appletv.cachereclaim" \
     --before-json ./backups/before-audit.json \
     --backup-manifest ./backups/pre-purge-backup/manifest.json
   ```
2. Confirm:
   - `temp_reclaim_app_present` is **`false`** (temporary tool uninstalled cleanly).
   - `storage_delta.reclaimed_gb` reports exact measured `Before -> After` gain.
   - If `backup_verification.mismatches` lists any `Library/Caches` files evicted
     by `CacheDelete`, restore them from `./backups/pre-purge-backup/` using
     `xcrun devicectl device copy to --domain-type appDataContainer` and re-run
     `verify` until `status == "PASS"` (`0` mismatches).
3. Never report reclamation or restoration as complete without live verified
   numbers, and never commit or print device UDIDs, Apple IDs, IP addresses, or
   signing credentials.
