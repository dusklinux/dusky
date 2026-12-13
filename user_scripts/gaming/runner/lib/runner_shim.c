#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

/*
 * runner_shim: opt-in game-specific I/O workarounds for Linux >= 7.3 / glibc.
 *
 * 1. Mono / .NET File Sharing Violation Fix (MASTER_RUNNER_SHIM_MONO_INODES=1):
 *    Native Linux games built on Mono (FNA, XNA, MonoGame, Unity) often call
 *    new FileStream(path, FileMode.Open), which defaults to ReadWrite +
 *    FileShare.Read. Concurrent asset-streaming threads collide in Mono's
 *    internal file_share_table keyed by (dev, ino), causing false
 *    ERROR_SHARING_VIOLATION (32) crashes. Rewriting st_ino/stx_ino for
 *    open-fd stat queries isolates each descriptor stably without breaking
 *    path-based stat calls.
 *
 *    Mono detection runs once during library initialization and lazily via a
 *    targeted dlopen() hook when a *mono* shared object is loaded, keeping the
 *    fstat/fstatat/statx hot path to a single atomic load with zero dlsym
 *    lock contention.
 *
 * 2. DwarFS / fuse-overlayfs Copy-Up Protection (MASTER_RUNNER_SHIM_READONLY_ASSETS=1):
 *    Opening static read-only archives with O_RDWR on fuse-overlayfs forces a
 *    multi-gigabyte copy-up to the upper layer. Demoting non-mutating O_RDWR
 *    opens of static asset extensions under MASTER_RUNNER_GAME_ROOT (and never
 *    inside MASTER_RUNNER_PREFIX_DIR or system paths) to O_RDONLY avoids
 *    copy-up stalls and disk bloat across open, open64, openat, and openat64.
 */

typedef int (*fxstat_fn)(int ver, int fd, struct stat *buf);
typedef int (*fxstat64_fn)(int ver, int fd, struct stat64 *buf);
typedef int (*fstat_fn)(int fd, struct stat *buf);
typedef int (*fstat64_fn)(int fd, struct stat64 *buf);
typedef int (*fstatat_fn)(int dirfd, const char *pathname, struct stat *buf, int flags);
typedef int (*fstatat64_fn)(int dirfd, const char *pathname, struct stat64 *buf, int flags);
typedef int (*statx_fn)(int dirfd, const char *pathname, int flags, unsigned int mask, struct statx *statxbuf);
typedef int (*open_fn)(const char *pathname, int flags, ...);
typedef int (*open64_fn)(const char *pathname, int flags, ...);
typedef int (*openat_fn)(int dirfd, const char *pathname, int flags, ...);
typedef int (*openat64_fn)(int dirfd, const char *pathname, int flags, ...);
typedef void *(*dlopen_fn)(const char *filename, int flags);

static _Atomic(fxstat_fn) real_fxstat = NULL;
static _Atomic(fxstat64_fn) real_fxstat64 = NULL;
static _Atomic(fstat_fn) real_fstat = NULL;
static _Atomic(fstat64_fn) real_fstat64 = NULL;
static _Atomic(fstatat_fn) real_fstatat = NULL;
static _Atomic(fstatat64_fn) real_fstatat64 = NULL;
static _Atomic(statx_fn) real_statx = NULL;
static _Atomic(open_fn) real_open = NULL;
static _Atomic(open64_fn) real_open64 = NULL;
static _Atomic(openat_fn) real_openat = NULL;
static _Atomic(openat64_fn) real_openat64 = NULL;
static _Atomic(dlopen_fn) real_dlopen = NULL;

/* 0 = uninitialized, 1 = initializing, 2 = initialized */
static _Atomic(int) g_init_state = 0;
static _Atomic(int) g_enable_mono = 0;
static _Atomic(int) g_enable_ro_assets = 0;
static _Atomic(int) g_mono_detected = 0;

static char g_game_root[PATH_MAX];
static size_t g_game_root_len = 0;
static char g_prefix_dir[PATH_MAX];
static size_t g_prefix_dir_len = 0;

static int is_infra_process(void) {
    extern char *program_invocation_short_name;
    if (!program_invocation_short_name || !program_invocation_short_name[0]) {
        return 0;
    }
    const char *name = program_invocation_short_name;
    if (strncmp(name, "python", 6) == 0) {
        return 1;
    }
    static const char *const excluded[] = {
        "bash", "sh", "cp", "mv", "rm", "mkdir", "tar",
        "systemd-run", "bwrap", "gamescope", "gamemoderun",
        "mangohud", "taskset", "umu-run", "wineserver",
        "dwarfs", "fuse-overlayfs", "fusermount3",
        "proton", "pressure-vessel-wrap", "pv-bwrap",
    };
    for (size_t i = 0; i < sizeof(excluded) / sizeof(excluded[0]); i++) {
        if (strcmp(name, excluded[i]) == 0) {
            return 1;
        }
    }
    return 0;
}

static int is_wine_process(void) {
    extern char *program_invocation_short_name;
    if (!program_invocation_short_name || !program_invocation_short_name[0]) {
        return 0;
    }
    const char *name = program_invocation_short_name;
    static const char *const wine_bins[] = {
        "wine", "wine64", "wine-preloader", "wine64-preloader",
    };
    for (size_t i = 0; i < sizeof(wine_bins) / sizeof(wine_bins[0]); i++) {
        if (strcmp(name, wine_bins[i]) == 0) {
            return 1;
        }
    }
    return 0;
}

static size_t copy_dir_env(const char *env_name, char *dst, size_t cap) {
    const char *val = getenv(env_name);
    if (!val || val[0] != '/') {
        dst[0] = '\0';
        return 0;
    }
    size_t len = strlen(val);
    if (len >= cap) {
        dst[0] = '\0';
        return 0;
    }
    memcpy(dst, val, len + 1);
    while (len > 1 && dst[len - 1] == '/') {
        dst[--len] = '\0';
    }
    return len;
}

static int path_is_under(const char *path, const char *root, size_t root_len) {
    if (!path || !root || root_len == 0) {
        return 0;
    }
    if (root_len == 1 && root[0] == '/') {
        return path[0] == '/';
    }
    return strncmp(path, root, root_len) == 0 &&
           (path[root_len] == '\0' || path[root_len] == '/');
}

static int has_mono_symbols(void *handle) {
    return dlsym(handle, "mono_init") != NULL ||
           dlsym(handle, "mono_jit_init_version") != NULL ||
           dlsym(handle, "mono_w32file_create") != NULL ||
           dlsym(handle, "mono_runtime_init") != NULL;
}

static void shim_ensure_init(void) {
    int state = atomic_load_explicit(&g_init_state, memory_order_acquire);
    if (state == 2) {
        return;
    }
    int expected = 0;
    if (atomic_compare_exchange_strong_explicit(
            &g_init_state, &expected, 1, memory_order_acq_rel, memory_order_acquire)) {
        int infra = is_infra_process();
        int wine = is_wine_process();
        int enable_mono = !infra && !wine && getenv("MASTER_RUNNER_SHIM_MONO_INODES") != NULL;
        int enable_ro = !infra && getenv("MASTER_RUNNER_SHIM_READONLY_ASSETS") != NULL;

        if (enable_ro) {
            g_game_root_len = copy_dir_env("MASTER_RUNNER_GAME_ROOT", g_game_root, sizeof(g_game_root));
            g_prefix_dir_len = copy_dir_env("MASTER_RUNNER_PREFIX_DIR", g_prefix_dir, sizeof(g_prefix_dir));
        }

        atomic_store_explicit(&g_enable_mono, enable_mono, memory_order_relaxed);
        atomic_store_explicit(&g_enable_ro_assets, enable_ro, memory_order_relaxed);

        if (enable_mono && getenv("MONO_PATH") != NULL) {
            atomic_store_explicit(&g_mono_detected, 1, memory_order_release);
        }
        atomic_store_explicit(&g_init_state, 2, memory_order_release);
        return;
    }
    while (atomic_load_explicit(&g_init_state, memory_order_acquire) != 2) {
        /* Spin briefly until the initializing thread publishes config. */
    }
}

__attribute__((constructor))
static void shim_constructor(void) {
    shim_ensure_init();
    if (!atomic_load_explicit(&real_open, memory_order_relaxed)) {
        atomic_store_explicit(&real_open, (open_fn)dlsym(RTLD_NEXT, "open"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_open64, memory_order_relaxed)) {
        atomic_store_explicit(&real_open64, (open64_fn)dlsym(RTLD_NEXT, "open64"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_openat, memory_order_relaxed)) {
        atomic_store_explicit(&real_openat, (openat_fn)dlsym(RTLD_NEXT, "openat"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_openat64, memory_order_relaxed)) {
        atomic_store_explicit(&real_openat64, (openat64_fn)dlsym(RTLD_NEXT, "openat64"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_fxstat, memory_order_relaxed)) {
        atomic_store_explicit(&real_fxstat, (fxstat_fn)dlsym(RTLD_NEXT, "__fxstat"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_fxstat64, memory_order_relaxed)) {
        atomic_store_explicit(&real_fxstat64, (fxstat64_fn)dlsym(RTLD_NEXT, "__fxstat64"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_fstat, memory_order_relaxed)) {
        atomic_store_explicit(&real_fstat, (fstat_fn)dlsym(RTLD_NEXT, "fstat"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_fstat64, memory_order_relaxed)) {
        atomic_store_explicit(&real_fstat64, (fstat64_fn)dlsym(RTLD_NEXT, "fstat64"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_fstatat, memory_order_relaxed)) {
        atomic_store_explicit(&real_fstatat, (fstatat_fn)dlsym(RTLD_NEXT, "fstatat"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_fstatat64, memory_order_relaxed)) {
        atomic_store_explicit(&real_fstatat64, (fstatat64_fn)dlsym(RTLD_NEXT, "fstatat64"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_statx, memory_order_relaxed)) {
        atomic_store_explicit(&real_statx, (statx_fn)dlsym(RTLD_NEXT, "statx"), memory_order_relaxed);
    }
    if (!atomic_load_explicit(&real_dlopen, memory_order_relaxed)) {
        atomic_store_explicit(&real_dlopen, (dlopen_fn)dlsym(RTLD_NEXT, "dlopen"), memory_order_relaxed);
    }

    if (atomic_load_explicit(&g_enable_mono, memory_order_relaxed) &&
        !atomic_load_explicit(&g_mono_detected, memory_order_relaxed)) {
        if (has_mono_symbols(RTLD_DEFAULT)) {
            atomic_store_explicit(&g_mono_detected, 1, memory_order_release);
        }
        (void)dlerror();
    }
}

void *dlopen(const char *filename, int flags) {
    shim_ensure_init();
    dlopen_fn fn = atomic_load_explicit(&real_dlopen, memory_order_relaxed);
    if (!fn) {
        fn = (dlopen_fn)dlsym(RTLD_NEXT, "dlopen");
        if (!fn) {
            return NULL;
        }
        atomic_store_explicit(&real_dlopen, fn, memory_order_relaxed);
    }
    void *handle = fn(filename, flags);
    if (handle != NULL &&
        filename != NULL &&
        atomic_load_explicit(&g_enable_mono, memory_order_relaxed) &&
        !atomic_load_explicit(&g_mono_detected, memory_order_relaxed) &&
        strcasestr(filename, "mono") != NULL) {
        if (has_mono_symbols(handle)) {
            atomic_store_explicit(&g_mono_detected, 1, memory_order_release);
        }
        /* Clear any dlerror state created by our internal dlsym() probes. */
        (void)dlerror();
    }
    return handle;
}

static inline int is_mono_runtime(void) {
    return atomic_load_explicit(&g_mono_detected, memory_order_acquire) != 0;
}

static uint64_t descriptor_inode_u64(uint64_t ino, uint64_t dev, int fd) {
    /* Keep repeated queries stable for one descriptor while isolating opens. */
    uint64_t x = ino ^ (dev << 32);
    x ^= (uint64_t)(unsigned int)fd * 0x9e3779b97f4a7c15ULL;
    x ^= x >> 30;
    x *= 0xbf58476d1ce4e5b9ULL;
    x ^= x >> 27;
    x *= 0x94d049bb133111ebULL;
    x ^= x >> 31;
    return x ? x : 1ULL;
}

static int is_empty_path_fd_query(int dirfd, const char *pathname, int flags) {
    return (flags & AT_EMPTY_PATH) != 0 && dirfd >= 0 && pathname != NULL && pathname[0] == '\0';
}

/* --- Stat hooks --------------------------------------------------------- */

int __fxstat(int ver, int fd, struct stat *buf) {
    fxstat_fn fn = atomic_load_explicit(&real_fxstat, memory_order_relaxed);
    if (!fn) {
        fn = (fxstat_fn)dlsym(RTLD_NEXT, "__fxstat");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_fxstat, fn, memory_order_relaxed);
    }
    int res = fn(ver, fd, buf);
    if (res == 0 && buf && is_mono_runtime()) {
        buf->st_ino = (ino_t)descriptor_inode_u64((uint64_t)buf->st_ino, (uint64_t)buf->st_dev, fd);
    }
    return res;
}

int __fxstat64(int ver, int fd, struct stat64 *buf) {
    fxstat64_fn fn = atomic_load_explicit(&real_fxstat64, memory_order_relaxed);
    if (!fn) {
        fn = (fxstat64_fn)dlsym(RTLD_NEXT, "__fxstat64");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_fxstat64, fn, memory_order_relaxed);
    }
    int res = fn(ver, fd, buf);
    if (res == 0 && buf && is_mono_runtime()) {
        buf->st_ino = (ino64_t)descriptor_inode_u64((uint64_t)buf->st_ino, (uint64_t)buf->st_dev, fd);
    }
    return res;
}

int fstat(int fd, struct stat *buf) {
    fstat_fn fn = atomic_load_explicit(&real_fstat, memory_order_relaxed);
    if (!fn) {
        fn = (fstat_fn)dlsym(RTLD_NEXT, "fstat");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_fstat, fn, memory_order_relaxed);
    }
    int res = fn(fd, buf);
    if (res == 0 && is_mono_runtime()) {
        buf->st_ino = (ino_t)descriptor_inode_u64((uint64_t)buf->st_ino, (uint64_t)buf->st_dev, fd);
    }
    return res;
}

int fstat64(int fd, struct stat64 *buf) {
    fstat64_fn fn = atomic_load_explicit(&real_fstat64, memory_order_relaxed);
    if (!fn) {
        fn = (fstat64_fn)dlsym(RTLD_NEXT, "fstat64");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_fstat64, fn, memory_order_relaxed);
    }
    int res = fn(fd, buf);
    if (res == 0 && is_mono_runtime()) {
        buf->st_ino = (ino64_t)descriptor_inode_u64((uint64_t)buf->st_ino, (uint64_t)buf->st_dev, fd);
    }
    return res;
}

int fstatat(int dirfd, const char *pathname, struct stat *buf, int flags) {
    fstatat_fn fn = atomic_load_explicit(&real_fstatat, memory_order_relaxed);
    if (!fn) {
        fn = (fstatat_fn)dlsym(RTLD_NEXT, "fstatat");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_fstatat, fn, memory_order_relaxed);
    }
    int res = fn(dirfd, pathname, buf, flags);
    if (res == 0 && is_empty_path_fd_query(dirfd, pathname, flags) && is_mono_runtime()) {
        buf->st_ino = (ino_t)descriptor_inode_u64((uint64_t)buf->st_ino, (uint64_t)buf->st_dev, dirfd);
    }
    return res;
}

int fstatat64(int dirfd, const char *pathname, struct stat64 *buf, int flags) {
    fstatat64_fn fn = atomic_load_explicit(&real_fstatat64, memory_order_relaxed);
    if (!fn) {
        fn = (fstatat64_fn)dlsym(RTLD_NEXT, "fstatat64");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_fstatat64, fn, memory_order_relaxed);
    }
    int res = fn(dirfd, pathname, buf, flags);
    if (res == 0 && is_empty_path_fd_query(dirfd, pathname, flags) && is_mono_runtime()) {
        buf->st_ino = (ino64_t)descriptor_inode_u64((uint64_t)buf->st_ino, (uint64_t)buf->st_dev, dirfd);
    }
    return res;
}

int statx(int dirfd, const char *pathname, int flags, unsigned int mask, struct statx *statxbuf) {
    statx_fn fn = atomic_load_explicit(&real_statx, memory_order_relaxed);
    if (!fn) {
        fn = (statx_fn)dlsym(RTLD_NEXT, "statx");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_statx, fn, memory_order_relaxed);
    }
    int res = fn(dirfd, pathname, flags, mask, statxbuf);
    if (res == 0 &&
        (statxbuf->stx_mask & STATX_INO) != 0 &&
        is_empty_path_fd_query(dirfd, pathname, flags) &&
        is_mono_runtime()) {
        uint64_t dev = ((uint64_t)statxbuf->stx_dev_major << 32) | (uint64_t)statxbuf->stx_dev_minor;
        statxbuf->stx_ino = descriptor_inode_u64((uint64_t)statxbuf->stx_ino, dev, dirfd);
    }
    return res;
}

/* --- Open hooks --------------------------------------------------------- */

static int is_static_asset(const char *path) {
    if (!path) {
        return 0;
    }
    const char *slash = strrchr(path, '/');
    const char *base = slash ? slash + 1 : path;
    const char *ext = strrchr(base, '.');
    if (!ext) {
        return 0;
    }
    static const char *const extensions[] = {
        ".wem", ".bnk", ".ogv", ".xnb", ".pak", ".vpk", ".pck",
        ".bundle", ".assets", ".bank", ".mp4", ".mkv", ".bk2",
    };
    for (size_t i = 0; i < sizeof(extensions) / sizeof(extensions[0]); i++) {
        if (strcasecmp(ext, extensions[i]) == 0) {
            return 1;
        }
    }
    return 0;
}

static int is_excluded_asset_path(const char *abs_path) {
    if (path_is_under(abs_path, "/dev", 4) ||
        path_is_under(abs_path, "/proc", 5) ||
        path_is_under(abs_path, "/run", 4)) {
        return 1;
    }
    if (g_prefix_dir_len > 0 && path_is_under(abs_path, g_prefix_dir, g_prefix_dir_len)) {
        return 1;
    }
    if (g_game_root_len > 0) {
        return !path_is_under(abs_path, g_game_root, g_game_root_len);
    }
    return 0;
}

static int is_allowed_asset_scope(int dirfd, const char *pathname) {
    if (!pathname || !pathname[0]) {
        return 0;
    }
    if (pathname[0] == '/') {
        return !is_excluded_asset_path(pathname);
    }
    /* Refuse relative parent traversal out of the checked base directory. */
    if (strstr(pathname, "..") != NULL) {
        return 0;
    }
    char base[PATH_MAX];
    if (dirfd == AT_FDCWD) {
        if (!getcwd(base, sizeof(base))) {
            return 0;
        }
    } else if (dirfd >= 0) {
        char fd_link[64];
        snprintf(fd_link, sizeof(fd_link), "/proc/self/fd/%d", dirfd);
        ssize_t n = readlink(fd_link, base, sizeof(base) - 1);
        if (n <= 0 || (size_t)n >= sizeof(base)) {
            return 0;
        }
        base[n] = '\0';
    } else {
        return 0;
    }
    return !is_excluded_asset_path(base);
}

static int needs_open_mode(int flags) {
    return (flags & O_CREAT) != 0 || (flags & O_TMPFILE) == O_TMPFILE;
}

static int readonly_asset_flags(int dirfd, const char *pathname, int flags) {
    shim_ensure_init();
    if (!atomic_load_explicit(&g_enable_ro_assets, memory_order_relaxed)) {
        return flags;
    }
    if ((flags & O_ACCMODE) == O_RDWR &&
        (flags & (O_CREAT | O_TRUNC | O_APPEND)) == 0 &&
        (flags & O_TMPFILE) != O_TMPFILE &&
        is_static_asset(pathname) &&
        is_allowed_asset_scope(dirfd, pathname)) {
        return (flags & ~O_ACCMODE) | O_RDONLY;
    }
    return flags;
}

int open(const char *pathname, int flags, ...) {
    open_fn fn = atomic_load_explicit(&real_open, memory_order_relaxed);
    if (!fn) {
        fn = (open_fn)dlsym(RTLD_NEXT, "open");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_open, fn, memory_order_relaxed);
    }
    int effective_flags = readonly_asset_flags(AT_FDCWD, pathname, flags);
    if (needs_open_mode(effective_flags)) {
        va_list args;
        va_start(args, flags);
        mode_t mode = va_arg(args, mode_t);
        va_end(args);
        return fn(pathname, effective_flags, mode);
    }
    return fn(pathname, effective_flags);
}

int open64(const char *pathname, int flags, ...) {
    open64_fn fn = atomic_load_explicit(&real_open64, memory_order_relaxed);
    if (!fn) {
        fn = (open64_fn)dlsym(RTLD_NEXT, "open64");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_open64, fn, memory_order_relaxed);
    }
    int effective_flags = readonly_asset_flags(AT_FDCWD, pathname, flags);
    if (needs_open_mode(effective_flags)) {
        va_list args;
        va_start(args, flags);
        mode_t mode = va_arg(args, mode_t);
        va_end(args);
        return fn(pathname, effective_flags, mode);
    }
    return fn(pathname, effective_flags);
}

int openat(int dirfd, const char *pathname, int flags, ...) {
    openat_fn fn = atomic_load_explicit(&real_openat, memory_order_relaxed);
    if (!fn) {
        fn = (openat_fn)dlsym(RTLD_NEXT, "openat");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_openat, fn, memory_order_relaxed);
    }
    int effective_flags = readonly_asset_flags(dirfd, pathname, flags);
    if (needs_open_mode(effective_flags)) {
        va_list args;
        va_start(args, flags);
        mode_t mode = va_arg(args, mode_t);
        va_end(args);
        return fn(dirfd, pathname, effective_flags, mode);
    }
    return fn(dirfd, pathname, effective_flags);
}

int openat64(int dirfd, const char *pathname, int flags, ...) {
    openat64_fn fn = atomic_load_explicit(&real_openat64, memory_order_relaxed);
    if (!fn) {
        fn = (openat64_fn)dlsym(RTLD_NEXT, "openat64");
        if (!fn) { errno = ENOSYS; return -1; }
        atomic_store_explicit(&real_openat64, fn, memory_order_relaxed);
    }
    int effective_flags = readonly_asset_flags(dirfd, pathname, flags);
    if (needs_open_mode(effective_flags)) {
        va_list args;
        va_start(args, flags);
        mode_t mode = va_arg(args, mode_t);
        va_end(args);
        return fn(dirfd, pathname, effective_flags, mode);
    }
    return fn(dirfd, pathname, effective_flags);
}
