// Apple TV Storage Reclaim Utility (100% Apple-Public APIs)
// Triggers legitimate tvOS CacheDelete (deleted) reclamation of purgeable
// system caches by stepping non-compressible temporary allocations while
// holding open file descriptors and pausing at a safe low-water mark.
//
// Safety guarantees:
// - Stays IDLE when opened manually from the Apple TV Home Screen unless
//   explicitly authorized by a CLI launch (RECLAIM_AUTHORIZED=1 + RECLAIM_RUN_ID).
// - Enforces hard lower AND upper bounds on MiB thresholds before byte math.
// - Emits distinct RECLAIM_DONE vs RECLAIM_FAILED terminal records tagged with run_id.
// - Always unlinks & closes 100% of temporary files before finishing.
//
// Zero private APIs, zero exploits, zero sandbox escapes.

#import <UIKit/UIKit.h>
#import <Foundation/Foundation.h>
#import <TargetConditionals.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <unistd.h>

static volatile sig_atomic_t g_stop_requested = 0;

static void handle_stop_signal(int sig) {
    (void)sig;
    g_stop_requested = 1;
}

typedef struct {
    BOOL authorized;
    char run_id[64];
    char mode[16];      // "temp" | "caches" | "prealloc"
    int64_t pause_mib;  // Pause & wait for CacheDelete when avail < pause_mib
    int64_t floor_mib;  // Hard safety floor; never allocate below this free space
    int64_t cooldown_s; // Seconds to wait for deleted's ~32-35s batch cooldown
    int64_t max_waves;  // Maximum CacheDelete rebound waves per run
    int64_t max_alloc_gb;
} ReclaimConfig;

static int64_t read_env_i64(const char *primary, const char *fallback, int64_t def_val) {
    const char *v = getenv(primary);
    if ((!v || !*v) && fallback) {
        v = getenv(fallback);
    }
    if (!v || !*v) {
        return def_val;
    }
    char *end = NULL;
    long long parsed = strtoll(v, &end, 10);
    if (end == v) {
        return def_val;
    }
    return (int64_t)parsed;
}

static ReclaimConfig load_reclaim_config(void) {
    ReclaimConfig cfg;
    memset(&cfg, 0, sizeof(cfg));
    cfg.authorized = NO;
    strlcpy(cfg.mode, "temp", sizeof(cfg.mode));
    cfg.pause_mib = read_env_i64("PAUSE_MIB", "RECLAIM_PAUSE_MIB", 256);
    cfg.floor_mib = read_env_i64("FLOOR_MIB", "RECLAIM_FLOOR_MIB", 160);
    cfg.cooldown_s = read_env_i64("COOLDOWN_S", "RECLAIM_COOLDOWN_S", 75);
    cfg.max_waves = read_env_i64("MAX_WAVES", "RECLAIM_MAX_WAVES", 24);
    cfg.max_alloc_gb = read_env_i64("MAX_ALLOC_GB", "RECLAIM_MAX_ALLOC_GB", 48);

    const char *auth_env = getenv("RECLAIM_AUTHORIZED");
    if (auth_env && strcmp(auth_env, "1") == 0) {
        cfg.authorized = YES;
    }
    const char *run_env = getenv("RECLAIM_RUN_ID");
    if (run_env && *run_env) {
        strlcpy(cfg.run_id, run_env, sizeof(cfg.run_id));
    }
    const char *mode_env = getenv("RECLAIM_MODE");
    if (mode_env && *mode_env) {
        strlcpy(cfg.mode, mode_env, sizeof(cfg.mode));
    }

    // Command-line arguments override environment variables when provided.
    NSArray<NSString *> *args = [[NSProcessInfo processInfo] arguments];
    for (NSUInteger i = 1; i < args.count; i++) {
        NSString *k = args[i];
        if ([k isEqualToString:@"--authorized"]) {
            cfg.authorized = YES;
            continue;
        }
        if (i + 1 >= args.count) {
            break;
        }
        NSString *v = args[i + 1];
        if ([k isEqualToString:@"--run-id"]) {
            strlcpy(cfg.run_id, v.UTF8String, sizeof(cfg.run_id));
            i++;
        } else if ([k isEqualToString:@"--mode"]) {
            strlcpy(cfg.mode, v.UTF8String, sizeof(cfg.mode));
            i++;
        } else if ([k isEqualToString:@"--pause-mib"]) {
            cfg.pause_mib = v.longLongValue;
            i++;
        } else if ([k isEqualToString:@"--floor-mib"]) {
            cfg.floor_mib = v.longLongValue;
            i++;
        } else if ([k isEqualToString:@"--cooldown-s"]) {
            cfg.cooldown_s = v.longLongValue;
            i++;
        } else if ([k isEqualToString:@"--max-waves"]) {
            cfg.max_waves = v.longLongValue;
            i++;
        } else if ([k isEqualToString:@"--max-alloc-gb"]) {
            cfg.max_alloc_gb = v.longLongValue;
            i++;
        }
    }

    // Enforce hard lower AND upper safety clamps BEFORE MiB -> byte arithmetic.
    if (strcmp(cfg.mode, "temp") != 0 &&
        strcmp(cfg.mode, "caches") != 0 &&
        strcmp(cfg.mode, "prealloc") != 0) {
        strlcpy(cfg.mode, "temp", sizeof(cfg.mode));
    }
    if (cfg.floor_mib < 128) cfg.floor_mib = 128;
    if (cfg.floor_mib > 16384) cfg.floor_mib = 16384;
    if (cfg.pause_mib < cfg.floor_mib + 64) cfg.pause_mib = cfg.floor_mib + 64;
    if (cfg.pause_mib > 32768) cfg.pause_mib = 32768;
    if (cfg.cooldown_s < 15) cfg.cooldown_s = 15;
    if (cfg.cooldown_s > 300) cfg.cooldown_s = 300;
    if (cfg.max_waves < 1) cfg.max_waves = 1;
    if (cfg.max_waves > 100) cfg.max_waves = 100;
    if (cfg.max_alloc_gb < 1) cfg.max_alloc_gb = 1;
    if (cfg.max_alloc_gb > 120) cfg.max_alloc_gb = 120;
    return cfg;
}

static void query_volume_capacity(int64_t *avail_out, int64_t *important_out) {
    NSURL *url = [NSURL fileURLWithPath:NSHomeDirectory()];
    NSNumber *avail = nil;
    [url getResourceValue:&avail forKey:NSURLVolumeAvailableCapacityKey error:nil];

    struct statfs sf;
    int64_t sf_avail = -1;
    if (statfs(NSHomeDirectory().fileSystemRepresentation, &sf) == 0) {
        sf_avail = (int64_t)sf.f_bavail * (int64_t)sf.f_bsize;
    }

    int64_t effective_avail = avail ? avail.longLongValue : sf_avail;
    int64_t important = sf_avail;

#if !TARGET_OS_TV
    // NSURLVolumeAvailableCapacityForImportantUsageKey is marked
    // API_UNAVAILABLE(tvos) in Apple's tvOS SDK, so only query it on iOS/macOS.
    NSNumber *imp = nil;
    if ([url getResourceValue:&imp forKey:NSURLVolumeAvailableCapacityForImportantUsageKey error:nil] && imp) {
        important = imp.longLongValue;
    }
#endif

    if (avail_out) *avail_out = effective_avail;
    if (important_out) *important_out = important;
}

static NSString *status_file_path(void) {
    NSArray<NSString *> *caches = NSSearchPathForDirectoriesInDomains(NSCachesDirectory, NSUserDomainMask, YES);
    NSString *dir = caches.firstObject ?: NSTemporaryDirectory();
    return [dir stringByAppendingPathComponent:@"reclaim_status.txt"];
}

@interface ReclaimViewController : UIViewController
@property (nonatomic, strong) UILabel *titleLabel;
@property (nonatomic, strong) UILabel *detailLabel;
@property (nonatomic, strong) NSMutableArray<NSString *> *logLines;
@end

@implementation ReclaimViewController

- (void)viewDidLoad {
    [super viewDidLoad];
    self.view.backgroundColor = [UIColor colorWithRed:0.05 green:0.08 blue:0.14 alpha:1.0];
    self.logLines = [NSMutableArray array];

    self.titleLabel = [[UILabel alloc] initWithFrame:CGRectMake(80, 64, 1760, 76)];
    self.titleLabel.textColor = [UIColor whiteColor];
    self.titleLabel.font = [UIFont boldSystemFontOfSize:44];
    self.titleLabel.text = @"Apple TV Cache Reclaim (Public CacheDelete)";
    [self.view addSubview:self.titleLabel];

    self.detailLabel = [[UILabel alloc] initWithFrame:CGRectMake(80, 160, 1760, 860)];
    self.detailLabel.textColor = [UIColor colorWithRed:0.84 green:0.96 blue:0.98 alpha:1.0];
    self.detailLabel.font = [UIFont monospacedSystemFontOfSize:26 weight:UIFontWeightRegular];
    self.detailLabel.numberOfLines = 0;
    [self.view addSubview:self.detailLabel];

    ReclaimConfig cfg = load_reclaim_config();
    if (!cfg.authorized || cfg.run_id[0] == '\0') {
        // Safety guard: Home Screen launches never bypass the CLI Phase 0 backup gate.
        self.detailLabel.text =
            @"IDLE — No CLI authorization detected.\n\n"
            @"To protect app caches and saves, this utility stays idle when opened\n"
            @"directly from the Apple TV Home Screen.\n\n"
            @"Launch via `tvos_cache_reclaim.py reclaim` after completing Phase 0 backup.";
        return;
    }

    self.detailLabel.text = @"Initializing safe stepped reclaim worker...";
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        [self runReclaimWorkerWithConfig:cfg];
    });
}

- (void)recordLine:(NSString *)line {
    NSDateFormatter *df = [[NSDateFormatter alloc] init];
    df.dateFormat = @"HH:mm:ss";
    NSString *stamped = [NSString stringWithFormat:@"[%@] %@", [df stringFromDate:[NSDate date]], line];
    NSLog(@"RECLAIM %@", stamped);
    @synchronized (self.logLines) {
        [self.logLines addObject:stamped];
        if (self.logLines.count > 240) {
            [self.logLines removeObjectsInRange:NSMakeRange(0, self.logLines.count - 240)];
        }
        NSString *joined = [self.logLines componentsJoinedByString:@"\n"];
        [joined writeToFile:status_file_path() atomically:YES encoding:NSUTF8StringEncoding error:nil];

        NSArray<NSString *> *tail = self.logLines.count > 24
            ? [self.logLines subarrayWithRange:NSMakeRange(self.logLines.count - 24, 24)]
            : [self.logLines copy];
        NSString *uiText = [tail componentsJoinedByString:@"\n"];
        dispatch_async(dispatch_get_main_queue(), ^{
            self.detailLabel.text = uiText;
        });
    }
}

- (void)runReclaimWorkerWithConfig:(ReclaimConfig)cfg {
    NSString *mode = [NSString stringWithUTF8String:cfg.mode];
    NSString *runId = [NSString stringWithUTF8String:cfg.run_id];

    NSString *workDir = nil;
    if ([mode isEqualToString:@"caches"]) {
        NSArray<NSString *> *caches = NSSearchPathForDirectoriesInDomains(NSCachesDirectory, NSUserDomainMask, YES);
        workDir = [caches.firstObject stringByAppendingPathComponent:@"reclaim_work"];
    } else {
        workDir = [NSTemporaryDirectory() stringByAppendingPathComponent:@"reclaim_work"];
    }
    [[NSFileManager defaultManager] removeItemAtPath:workDir error:nil];
    [[NSFileManager defaultManager] createDirectoryAtPath:workDir withIntermediateDirectories:YES attributes:nil error:nil];

    int64_t start_avail = 0, start_imp = 0;
    query_volume_capacity(&start_avail, &start_imp);
    [self recordLine:[NSString stringWithFormat:
                      @"START run_id=%@ mode=%@ pause=%lldMiB floor=%lldMiB cooldown=%llds max_waves=%lld avail=%.3f GB",
                      runId, mode, cfg.pause_mib, cfg.floor_mib, cfg.cooldown_s, cfg.max_waves, start_avail / 1e9]];

    const size_t CHUNK_SZ = 16ULL * 1024ULL * 1024ULL;
    const size_t FILE_MAX = 256ULL * 1024ULL * 1024ULL;
    const int64_t LOW_WATER_PAUSE = cfg.pause_mib * 1024LL * 1024LL;
    const int64_t HARD_FLOOR = cfg.floor_mib * 1024LL * 1024LL;
    const int64_t REBOUND_RESUME = (cfg.pause_mib + 96LL) * 1024LL * 1024LL;
    const int64_t REBOUND_DELTA = 96LL * 1024LL * 1024LL;
    const int64_t MAX_ALLOC = cfg.max_alloc_gb * 1000LL * 1000LL * 1000LL;

    uint8_t *buf = (uint8_t *)malloc(CHUNK_SZ);
    if (!buf) {
        [self recordLine:[NSString stringWithFormat:@"RECLAIM_FAILED run_id=%@ reason=malloc_failed", runId]];
        return;
    }

    // Fill buffer with non-compressible pseudo-random bytes so APFS cannot
    // compress or zero-deduplicate the allocation.
    uint64_t state = ((uint64_t)arc4random() << 32) | (uint64_t)arc4random();
    if (state == 0) state = 0x9e3779b97f4a7c15ULL;
    uint64_t *words = (uint64_t *)buf;
    size_t nwords = CHUNK_SZ / sizeof(uint64_t);
    for (size_t i = 0; i < nwords; i++) {
        state ^= state >> 12;
        state ^= state << 25;
        state ^= state >> 27;
        words[i] = state * 2685821657736338717ULL;
    }

    enum { MAX_FILES = 512 };
    int fds[MAX_FILES];
    NSMutableArray<NSString *> *paths = [NSMutableArray array];
    int n_fds = 0;
    int cur_fd = -1;
    size_t cur_file_written = 0;
    int64_t total_allocated = 0;
    int64_t peak_allocated = 0;
    int64_t rebound_waves = 0;
    int enospc_retries = 0;
    NSString *failure_reason = nil;

    while (!g_stop_requested && total_allocated < MAX_ALLOC && n_fds < MAX_FILES) {
        int64_t avail = 0, imp = 0;
        query_volume_capacity(&avail, &imp);

        if (avail < LOW_WATER_PAUSE) {
            if (rebound_waves >= cfg.max_waves) {
                [self recordLine:[NSString stringWithFormat:@"MAX_WAVES_REACHED run_id=%@ waves=%lld avail=%.3f GB",
                                  runId, rebound_waves, avail / 1e9]];
                break;
            }
            int64_t wait_start = avail;
            BOOL rebounded = NO;
            [self recordLine:[NSString stringWithFormat:
                              @"WAIT_CACHEDELETE run_id=%@ wave=%lld avail=%.3f GB alloc=%.3f GB cooldown=%llds",
                              runId, rebound_waves, avail / 1e9, total_allocated / 1e9, cfg.cooldown_s]];
            for (int64_t sec = 1; sec <= cfg.cooldown_s && !g_stop_requested; sec++) {
                sleep(1);
                query_volume_capacity(&avail, &imp);
                if (avail >= REBOUND_RESUME || (avail - wait_start) >= REBOUND_DELTA) {
                    rebound_waves++;
                    enospc_retries = 0;
                    rebounded = YES;
                    [self recordLine:[NSString stringWithFormat:
                                      @"REBOUND run_id=%@ wave=%lld after=%llds avail=%.3f GB (+%.3f GB) alloc=%.3f GB",
                                      runId, rebound_waves, sec, avail / 1e9, (avail - wait_start) / 1e9, total_allocated / 1e9]];
                    break;
                }
                if (sec % 15 == 0) {
                    [self recordLine:[NSString stringWithFormat:
                                      @"STILL_WAITING run_id=%@ t=%llds/%llds avail=%.3f GB alloc=%.3f GB",
                                      runId, sec, cfg.cooldown_s, avail / 1e9, total_allocated / 1e9]];
                }
            }
            if (!rebounded) {
                [self recordLine:[NSString stringWithFormat:
                                  @"NO_FURTHER_REBOUND run_id=%@ after %llds avail=%.3f GB alloc=%.3f GB",
                                  runId, cfg.cooldown_s, avail / 1e9, total_allocated / 1e9]];
                break;
            }
            continue;
        }

        if (avail <= HARD_FLOOR) {
            sleep(2);
            continue;
        }

        if (cur_fd < 0 || cur_file_written >= FILE_MAX) {
            NSString *fpath = [workDir stringByAppendingPathComponent:
                               [NSString stringWithFormat:@"reclaim_%03d.bin", n_fds]];
            int fd = open(fpath.fileSystemRepresentation, O_CREAT | O_RDWR | O_TRUNC, 0600);
            if (fd < 0) {
                int err = errno;
                failure_reason = [NSString stringWithFormat:@"open_errno_%d", err];
                [self recordLine:[NSString stringWithFormat:@"OPEN_ERR run_id=%@ errno=%d (%s) avail=%.3f GB",
                                  runId, err, strerror(err), avail / 1e9]];
                break;
            }
            fds[n_fds++] = fd;
            [paths addObject:fpath];
            cur_fd = fd;
            cur_file_written = 0;
        }

        // Salt leading words so every chunk is distinct.
        words[0] ^= (uint64_t)n_fds * 0x9e3779b97f4a7c15ULL;
        words[1] ^= (uint64_t)total_allocated + 0xbf58476d1ce4e5b9ULL;

        size_t to_write = CHUNK_SZ;
        if (avail - (int64_t)to_write < HARD_FLOOR) {
            int64_t safe = avail - HARD_FLOOR;
            if (safe < 4LL * 1024LL * 1024LL) {
                sleep(1);
                continue;
            }
            to_write = (size_t)(safe & ~((int64_t)4096 - 1));
        }

        if ([mode isEqualToString:@"prealloc"]) {
            fstore_t store = { F_ALLOCATEALL, F_PEOFPOSMODE, 0, (off_t)to_write, 0 };
            (void)fcntl(cur_fd, F_PREALLOCATE, &store);
        }

        ssize_t n = write(cur_fd, buf, to_write);
        if (n <= 0) {
            int err = errno;
            [self recordLine:[NSString stringWithFormat:@"WRITE_STOP run_id=%@ errno=%d (%s) avail=%.3f GB alloc=%.3f GB",
                              runId, err, strerror(err), avail / 1e9, total_allocated / 1e9]];
            if (err == ENOSPC && enospc_retries < 3) {
                enospc_retries++;
                sleep(3);
                continue;
            }
            failure_reason = [NSString stringWithFormat:@"write_errno_%d", err];
            break;
        }
        cur_file_written += (size_t)n;
        total_allocated += (int64_t)n;
        if (total_allocated > peak_allocated) {
            peak_allocated = total_allocated;
        }

        if (cur_file_written >= FILE_MAX) {
            fsync(cur_fd);
            query_volume_capacity(&avail, &imp);
            [self recordLine:[NSString stringWithFormat:@"ALLOCATED run_id=%@ %.3f GB (files=%d) | avail=%.3f GB",
                              runId, total_allocated / 1e9, n_fds, avail / 1e9]];
        }
    }

    // Guaranteed cleanup of every temporary file descriptor and path.
    [self recordLine:[NSString stringWithFormat:@"CLEANING_UP run_id=%@ %d temp files (peak_allocated=%.3f GB)...",
                      runId, n_fds, peak_allocated / 1e9]];
    for (int i = 0; i < n_fds; i++) {
        unlink(paths[(NSUInteger)i].fileSystemRepresentation);
        close(fds[i]);
    }
    [[NSFileManager defaultManager] removeItemAtPath:workDir error:nil];
    free(buf);

    sleep(3);
    int64_t end_avail = 0, end_imp = 0;
    query_volume_capacity(&end_avail, &end_imp);

    if (failure_reason != nil) {
        [self recordLine:[NSString stringWithFormat:
                          @"RECLAIM_FAILED run_id=%@ mode=%@ waves=%lld peak_alloc=%.3f GB | BEFORE=%.3f GB | AFTER=%.3f GB | reason=%@",
                          runId, mode, rebound_waves, peak_allocated / 1e9,
                          start_avail / 1e9, end_avail / 1e9, failure_reason]];
    } else if (g_stop_requested) {
        [self recordLine:[NSString stringWithFormat:
                          @"RECLAIM_FAILED run_id=%@ mode=%@ waves=%lld peak_alloc=%.3f GB | BEFORE=%.3f GB | AFTER=%.3f GB | reason=signal_terminated",
                          runId, mode, rebound_waves, peak_allocated / 1e9,
                          start_avail / 1e9, end_avail / 1e9]];
    } else {
        [self recordLine:[NSString stringWithFormat:
                          @"RECLAIM_DONE run_id=%@ mode=%@ waves=%lld peak_alloc=%.3f GB | BEFORE=%.3f GB | AFTER=%.3f GB | NET_GAIN=%.3f GB",
                          runId, mode, rebound_waves, peak_allocated / 1e9,
                          start_avail / 1e9, end_avail / 1e9,
                          (end_avail - start_avail) / 1e9]];
    }
}

@end

@interface AppDelegate : UIResponder <UIApplicationDelegate>
@property (nonatomic, strong) UIWindow *window;
@end

@implementation AppDelegate

- (BOOL)application:(UIApplication *)application didFinishLaunchingWithOptions:(NSDictionary *)launchOptions {
    (void)application;
    (void)launchOptions;
    signal(SIGTERM, handle_stop_signal);
    signal(SIGINT, handle_stop_signal);

    self.window = [[UIWindow alloc] initWithFrame:[UIScreen mainScreen].bounds];
    self.window.rootViewController = [[ReclaimViewController alloc] init];
    [self.window makeKeyAndVisible];
    return YES;
}

- (void)applicationWillTerminate:(UIApplication *)application {
    (void)application;
    g_stop_requested = 1;
}

@end

int main(int argc, char *argv[]) {
    @autoreleasepool {
        return UIApplicationMain(argc, argv, nil, NSStringFromClass([AppDelegate class]));
    }
}
