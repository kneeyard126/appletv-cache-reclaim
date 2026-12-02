# How `appletv-cache-reclaim` Works

## 1. The Apple TV "Phantom Storage" Problem

On a 64 GB Apple TV 4K (~`63.72 GB` formatted APFS: ~`9.38 GB` read-only
`TotalSystemCapacity` + ~`54.34 GB` `TotalDataCapacity`), users frequently hit
"Storage Almost Full" even when installed apps only sum to `15–20 GB`.

Querying Lockdown's `com.apple.disk_usage` domain reveals why:

| Metric | Meaning |
|---|---|
| `TotalDataCapacity` | Total size of the writable `/private/var` APFS data volume (~`54.34 GB` on 64 GB Apple TV). |
| `AmountDataAvailable` | **Actual physical free space** immediately available to apps and file transfers. |
| `AmountRestoreAvailable` | Physical free space plus space reclaimable during restore/install (includes purgeable app caches and some system caches). |
| `TotalDataAvailable` | Physical free space **plus all `CacheDelete`-registered Purgeable space** across tvOS. |

When `TotalDataAvailable` is `41 GB` while `AmountDataAvailable` is only
`5.9 GB`, the **`~35 GB` gap** is APFS space currently occupied by
`CacheDelete`-marked purgeable assets — predominantly previously downloaded
4K HDR Aerial screensaver `.mov` files stored inside system-isolated
`/private/var` containers that neither AFC nor user apps can directly list or
unlink.

### Why Setting Screensaver Download to "Never" Does Not Reclaim Space

Changing **Settings → Screen Saver → Download Frequency → Never** only disables
*future* background downloads. tvOS intentionally keeps all previously
downloaded Aerial videos on flash until `deleted` (Apple's `CacheDelete`
daemon) receives a low-storage urgency signal.

## 2. How Legitimate `CacheDelete` Reclamation Works

Instead of factory resetting the Apple TV or touching any private API, this
tool uses the exact mechanism tvOS was designed for:

1. **Foreground App Allocation**: A minimal, 100% public-API tvOS app writes
   `16 MiB` chunks of non-compressible pseudo-random bytes (xorshift64* PRNG,
   salted per chunk so APFS cannot zero-deduplicate or compress them) into
   `256 MiB` files inside `NSTemporaryDirectory()/reclaim_work` (or
   `Library/Caches/reclaim_work`).
2. **Open File Descriptors**: Every file descriptor stays open during the wave.
   Keeping descriptors open prevents `deleted` from evicting our own active
   pressure files before it evicts older system-isolated caches.
3. **Bounded Low-Water Pause**: As soon as `NSURLVolumeAvailableCapacityKey` /
   `statfs()` drops below `PAUSE_MIB` (default `256 MiB`), the app stops
   allocating (never dropping below `HARD_FLOOR >= 128 MiB`) and waits for
   `deleted` to run.
4. **The `32–35 Second` `deleted` Cooldown Discovery**:
   Empirical testing on Apple TV 4K (tvOS 26.x) showed that `deleted` does
   **not** purge all 25+ GB in one shot. Instead, it evicts Aerial/system
   caches in discrete batches of `0.2–1.8 GB` separated by an internal
   **~32–35 second cooldown**.
   - Waiting only `30–35s` causes reclamation to terminate early after 1–2
     batches.
   - Waiting **`75s`** (`--cooldown-s 75`) reliably bridges every cooldown
     window, allowing 8–10+ consecutive rebound waves in a single pass until
     system-isolated purgeable caches are thoroughly drained.
5. **Guaranteed Cleanup & Uninstall**:
   - Once `deleted` stops rebounding (or on `SIGTERM` / `SIGINT` /
     `applicationWillTerminate:`), the app immediately calls `unlink()` and
     `close()` on every file descriptor and deletes `reclaim_work/`.
   - The CLI wraps installation and execution in a `try ... finally` block so
     the temporary utility app is automatically uninstalled afterward.
   - An optional normal reboot (`xcrun devicectl device reboot --style full`)
     flushes any deferred APFS extents.

## 3. Empirical Benchmark (Anonymized 64 GB Apple TV 4K)

| Stage | Physical Free (`AmountDataAvailable`) | Net Reclaimed | Notes |
|---|---:|---:|---|
| Pre-purge baseline | `5.95 GB` | — | ~`28.9 GB` system-isolated occupied (`~26.4 GB` purgeable) |
| Wave 1 (`temp`, `512/256 MiB`) | `11.38 GB` | `+5.43 GB` | 8 rebound waves |
| Wave 2 (`temp`, `256/160 MiB`) | `13.86 GB` | `+7.91 GB` | Lower pause threshold |
| Wave 3 (`caches`, `256/160 MiB`) | `20.67 GB` | `+14.72 GB` | 4 rebound waves |
| Wave 4 (`temp`, `256/160 MiB`, `75s` cooldown) | `29.19 GB` | `+23.24 GB` | 10 consecutive rebound waves; peak alloc `29.04 GB` |
| Uninstall temp app + normal reboot | **`29.26 GB`** | **`+23.31 GB`** | **>96%** of non-app purgeable system cache reclaimed; remaining ~`5.6 GB` is normal tvOS `/private/var` baseline |

## 4. Safety Boundaries & Tradeoffs

- **Why Phase 0 Backup Is Mandatory**: On tvOS, apps do not have persistent
  `Documents/` storage guarantees, so some media apps and sideloaded games keep
  caches, profiles, or even saves inside `Library/Caches/`. While `deleted`
  typically evicts Aerial videos and older app caches first, it is legally
  permitted to clear *any* app's `Library/Caches/` under storage pressure.
  Backing up critical containers with `SHA256SUMS.txt` beforehand guarantees
  100% lossless recovery if any cache file is evicted.
- **Never Hits `0 B`**: Both the CLI (`validate_wave_config`) and the tvOS
  binary (`load_reclaim_config`) hard-clamp `FLOOR_MIB >= 128` and
  `PAUSE_MIB >= FLOOR_MIB + 64` so tvOS daemons always retain headroom.
- **Zero Side Effects on `NSURLVolumeAvailableCapacityForImportantUsageKey`**:
  Apple's tvOS SDK marks `NSURLVolumeAvailableCapacityForImportantUsageKey` as
  `API_UNAVAILABLE(tvos)`. The utility therefore uses the public
  `NSURLVolumeAvailableCapacityKey` + POSIX `statfs()` on tvOS and guards the
  important-usage key behind `#if !TARGET_OS_TV`.
