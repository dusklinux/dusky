#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdint.h>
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
 *    Many Linux native games built on Mono (FNA, XNA, MonoGame, Unity) call
 *    new FileStream(path, FileMode.Open), which defaults to ReadWrite +
 *    FileShare.Read. Concurrent asset-streaming threads collide in Mono's
 *    internal file_share_table keyed by (dev, ino), triggering false
 *    ERROR_SHARING_VIOLATION (32) crashes. Rewriting st_ino/stx_ino for
 *    open-fd stat queries isolates each descriptor stably without breaking
 *    path-based stat calls.
 *
 * 2. DwarFS / fuse-overlayfs Copy-Up Protection (MASTER_RUNNER_SHIM_READONLY_ASSETS=1):
 *    Opening static read-only archives with O_RDWR on fuse-overlayfs forces a
 *    full multi-gigabyte copy-up to the upper layer. Demoting non-mutating
 *    O_RDWR opens of static asset extensions to O_RDONLY avoids copy-up stalls
 *    and disk bloat across open, open64, openat, and openat64.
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

static _Atomic(int) g_init_done = 0;
static _Atomic(int) g_enable_mono = 0;
static _Atomic(int) g_enable_ro_assets = 0;
static _Atomic(int) g_mono_detected = 0;

static int detect_game_process(void) {
    extern char *program_invocation_short_name;
    if (!program_invocation_short_name || !program_invocation_short_name[0]) {
        return 1;
    }
    const char *name = program_invocation_short_name;
    if (strncmp(name, "python", 6) == 0) {
        return 0;
    }
    static const char *const excluded[] = {
        "bash", "sh", "cp", "mv", "rm", "mkdir", "tar",
        "systemd-run", "bwrap", "gamescope", "gamemoderun",
        "mangohud", "taskset", "umu-run", "wineserver",
        "dwarfs", "fuse-overlayfs", "fusermount3",
    };
    for (size_t i = 0; i < sizeof(excluded) / sizeof(excluded[0]); i++) {
        if (strcmp(name, excluded[i]) == 0) {
            return 0;
        }
    }
    return 1;
}

static void shim_ensure_init(void) {
    if (atomic_load_explicit(&g_init_done, memory_order_acquire)) {
        return;
    }
    int is_game = detect_game_process();
    int enable_mono = is_game && getenv("MASTER_RUNNER_SHIM_MONO_INODES") != NULL;
    int enable_ro = is_game && getenv("MASTER_RUNNER_SHIM_READONLY_ASSETS") != NULL;

    atomic_store_explicit(&g_enable_mono, enable_mono, memory_order_relaxed);
    atomic_store_explicit(&g_enable_ro_assets, enable_ro, memory_order_relaxed);

    if (enable_mono && getenv("MONO_PATH") != NULL) {
        atomic_store_explicit(&g_mono_detected, 1, memory_order_relaxed);
    }

    atomic_store_explicit(&g_init_done, 1, memory_order_release);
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
}

static int is_mono_runtime(void) {
    shim_ensure_init();
    if (!atomic_load_explicit(&g_enable_mono, memory_order_relaxed)) {
        return 0;
    }
    /* Fast path once Mono symbols have been observed (supports dlopen-ed libmono). */
    if (atomic_load_explicit(&g_mono_detected, memory_order_relaxed)) {
        return 1;
    }
    if (dlsym(RTLD_DEFAULT, "mono_init") != NULL ||
        dlsym(RTLD_DEFAULT, "mono_w32file_create") != NULL ||
        dlsym(RTLD_DEFAULT, "mono_runtime_init") != NULL ||
        getenv("MONO_PATH") != NULL) {
        atomic_store_explicit(&g_mono_detected, 1, memory_order_relaxed);
        return 1;
    }
    return 0;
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
    const char *ext = strrchr(path, '.');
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

static int needs_open_mode(int flags) {
    return (flags & O_CREAT) != 0 || (flags & O_TMPFILE) == O_TMPFILE;
}

static int readonly_asset_flags(const char *pathname, int flags) {
    shim_ensure_init();
    if (!atomic_load_explicit(&g_enable_ro_assets, memory_order_relaxed)) {
        return flags;
    }
    if ((flags & O_ACCMODE) == O_RDWR &&
        (flags & (O_CREAT | O_TRUNC | O_APPEND)) == 0 &&
        (flags & O_TMPFILE) != O_TMPFILE &&
        is_static_asset(pathname)) {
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
    int effective_flags = readonly_asset_flags(pathname, flags);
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
    int effective_flags = readonly_asset_flags(pathname, flags);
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
    int effective_flags = readonly_asset_flags(pathname, flags);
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
    int effective_flags = readonly_asset_flags(pathname, flags);
    if (needs_open_mode(effective_flags)) {
        va_list args;
        va_start(args, flags);
        mode_t mode = va_arg(args, mode_t);
        va_end(args);
        return fn(dirfd, pathname, effective_flags, mode);
    }
    return fn(dirfd, pathname, effective_flags);
}
