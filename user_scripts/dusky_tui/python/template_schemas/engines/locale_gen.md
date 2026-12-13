# Engine: `locale_gen`

- **Class:** `LocaleGenEngine` — `engines/locale_gen.py`
- **Engine types:** `locale_gen`
- **Default target:** `/etc/locale.gen`
- **Target environment:** Arch Linux (rolling), systemd 262+, Wayland / Hyprland

## Managed targets

`LocaleGenEngine` coordinates system region, clock, NTP, locale, and virtual console / Wayland keyboard state across four configuration targets and systemd services:

| Target | Managed via | Purpose |
|---|---|---|
| `/etc/locale.gen` | Atomic write + `locale-gen` | glibc locale definitions (commented/uncommented) |
| `/etc/locale.conf` | Atomic write + `localectl set-locale` | `LANG`, `LANGUAGE`, and all 12 `LC_*` categories |
| `/etc/vconsole.conf` | Atomic write + `systemd-vconsole-setup.service` | TTY `KEYMAP*`/`FONT*` and Wayland/xkbcommon `XKB*` defaults |
| `/etc/systemd/timesyncd.conf.d/99-dusky-tui.conf` | Atomic write/unlink + `systemd-timesyncd.service` | Persistent `[Time]` `NTP=` and `FallbackNTP=` server overrides |
| `systemd-timedated` | `timedatectl` | System timezone (`/etc/localtime`), NTP sync, hardware RTC mode |

## Target format (`/etc/locale.gen`)

glibc locale list toggled by commenting or uncommenting entries anchored at column 0 (no whitespace between `#` and the locale token, so indented header examples and prose comments are never modified):

```text
#en_US.UTF-8 UTF-8
en_GB.UTF-8 UTF-8
en_IN UTF-8
ca_ES@valencia UTF-8
```

- `load_state()` caches each valid line under both its full two-token form
(`en_US.UTF-8 UTF-8`) and its short first-token form (`en_US.UTF-8`), combining
duplicate lines with logical-OR semantics.
- `write_batch()` prioritizes exact two-token matches before falling back to
short-token matches. When enabling a key that matches multiple lines, only the
first occurrence is uncommented and duplicates are commented out.
- Enabling a missing key appends it to `/etc/locale.gen` (appending ` UTF-8`
automatically if only a single token was given). Disabling a missing key is a
no-op on disk.

## Scope & key routing

All schema items use `scope="DEFAULT"`. Unset sentinels (`unset`, `none`,
`nil`, or empty string, case-insensitive) remove optional keys from
`/etc/locale.conf`, `/etc/vconsole.conf`, and the `timesyncd` drop-in (`LANG`
is protected from deletion).

| Key(s) | Type | Behavior |
|---|---|---|
| `timezone` | `picker` / `string` | Runs `timedatectl --no-ask-password set-timezone <zone>`. Falls back to resolving `localtime_path` symlink on read if `timedatectl show` is unavailable (e.g. chroot). |
| `ntp_sync` | `bool` | Runs `timedatectl --no-ask-password set-ntp true\|false`. |
| `rtc_local` | `bool` | Runs `timedatectl --no-ask-password set-local-rtc true\|false` (intentionally omits `--adjust-system-clock` so live system time is never shifted). |
| `LANG`, `LANGUAGE`, `LC_CTYPE`, `LC_NUMERIC`, `LC_TIME`, `LC_COLLATE`, `LC_MONETARY`, `LC_MESSAGES`, `LC_PAPER`, `LC_NAME`, `LC_ADDRESS`, `LC_TELEPHONE`, `LC_MEASUREMENT`, `LC_IDENTIFICATION` | `picker` / `string` | Batched into one atomic `/etc/locale.conf` write (quoting values containing whitespace or shell metacharacters). When targeting live `/etc/locale.conf` under booted systemd, syncs the full sorted `KEY=VALUE` set in a single `localectl --no-ask-password set-locale ...` call so existing overrides are never wiped. |
| `KEYMAP`, `KEYMAP_TOGGLE`, `FONT`, `FONT_MAP`, `FONT_UNIMAP`, `XKBLAYOUT`, `XKBMODEL`, `XKBVARIANT`, `XKBOPTIONS` | `picker` / `string` | Batched into one atomic `/etc/vconsole.conf` write. When any TTY key (`KEYMAP*`, `FONT*`) changes on the live path under booted systemd, restarts `systemd-vconsole-setup.service`. |
| `timesync_ntp`, `timesync_fallback_ntp` | `string` | Reads effective `NTP` / `FallbackNTP` from `timesyncd_conf_path` overlaid by sorted `*.conf` files in `timesyncd_dropin_path.parent` under `[Time]`. Writes `[Time]` to `timesyncd_dropin_path` (or deletes the drop-in if both are unset) and runs `systemctl try-restart systemd-timesyncd.service` when live under booted systemd. |
| `<locale>` / `<locale> <charset>` | `bool` | Batched into one atomic `/etc/locale.gen` write (`true` uncomments, `false` comments out). |
| `action_locale_gen` (or `type_="action"` containing `locale-gen`) | `action` | Deferred until after `/etc/locale.gen` commits; runs `locale-gen`. |
| Any other `type_="action"` | `action` | Skipped by `write_batch()` and executed directly by the TUI frontend. |

## Batch execution order & guarantees

1. `timedatectl` mutations (`timezone`, `ntp_sync`, `rtc_local`).
2. Batched `/etc/locale.conf` write + full-state `localectl set-locale` sync.
3. Batched `/etc/vconsole.conf` write + `systemd-vconsole-setup.service`
restart (TTY changes only).
4. Batched `timesyncd` `[Time]` drop-in write/removal +
`systemd-timesyncd.service` try-restart.
5. Batched `/etc/locale.gen` toggle commit.
6. Deferred `locale-gen` compilation (only if no prior step failed). If
`/etc/locale.gen` changed without running `locale-gen`, the status message
reminds the user to run `locale-gen`.

**Wayland-only guarantees:**

- The engine never invokes `localectl set-x11-keymap` and never creates
`/etc/X11/xorg.conf.d/00-keyboard.conf`.
- `XKBLAYOUT`, `XKBMODEL`, `XKBVARIANT`, and `XKBOPTIONS` are written
exclusively to `/etc/vconsole.conf` for early boot, `systemd-localed`, display
managers, and Wayland `xkbcommon` defaults (live Hyprland overrides belong in
Hyprland's `input` block).
- Interactive TTY keymap selection uses `localectl --no-convert set-keymap` so
`XKB*` settings in `/etc/vconsole.conf` are never overwritten.

**Atomic writes, permissions, and error propagation:**

- `_atomic_write()` writes to a sibling temporary file with `fsync` and
`os.replace()`. Existing file permissions are preserved; newly created files
default to `0o644` so non-root user sessions and Wayland compositors can always
read `/etc/locale.conf` and `/etc/vconsole.conf`.
- `self.file_mtime_ns` is tracked strictly for `self.config_path`
(`/etc/locale.gen`), never overwritten by writes to other config files.
- `self.cache` is updated only for operations that succeed. Any command or file
failure returns `(False, message, stderr)` (never silently swallowed), and
authentication failures return `(False, "AUTH_REQUIRED", stderr)` immediately.

## Interactive actions & frontend contract (`ui.py`)

In `dusky_tui/python/frontend/ui.py`, `type_="action"` items check
`item.force_interactive` first and otherwise fall back to
`_check_interactive(command)`, which only recognizes a fixed list of binaries
(`fzf`, editors, pagers) and does **not** recognize Bash builtins like `read`
or non-interactive CLI tools like `timedatectl`, `localectl`, `locale-gen`, or
`locale`.

- **Always set `force_interactive=True`** on every `type_="action"` item that
prompts for input, uses `fzf`, runs `locale-gen`, or displays diagnostic output
(`--no-pager` + pause or `less -RX`; avoid `less -F`, which exits immediately
when output fits on one screen).
- **Non-reload boundary:** `ui.py`'s `run_suspended_interactive()` returns
directly to the TUI without calling `engine.load_state()`. Any interactive
action that mutates system state (`action_set_time` disabling NTP,
`action_set_timezone`, `action_set_lang`, `action_set_keymap`,
`action_set_xkb_layout`, `action_toggle_any_locale`) prints a reminder to
reload or restart the TUI so displayed widgets reflect the new state.
- **Manual date/time (`action_set_time`):** System time is intentionally an
interactive action rather than a declarative engine key (to avoid stale ticking
timestamps in `self.cache`). The reference action displays current `timedatectl
--no-pager status`, prompts for a timestamp (`YYYY-MM-DD HH:MM:SS`,
`YYYY-MM-DD`, or `HH:MM:SS`) before modifying NTP, prompts to disable NTP only
if `NTP=yes` and input is non-empty, runs `timedatectl set-time`, and
automatically re-enables NTP if `set-time` rejects invalid input.
- **Per-link runtime NTP (`action_set_link_ntp` / `action_revert_link_ntp`):**
`timedatectl ntp-servers` and `timedatectl revert` require
`systemd-networkd.service`. Reference actions check `systemctl is-active
--quiet systemd-networkd.service` up front and discover non-loopback interfaces
dynamically from `/sys/class/net`.

Reference schema (`tui_system_region.py`) interactive actions:

| Key | Purpose |
|---|---|
| `action_set_time` | Interactive manual clock entry (`timedatectl set-time`) with guided NTP handling & rollback |
| `action_set_timezone` | `fzf` over `timedatectl list-timezones` → `timedatectl set-timezone` |
| `action_set_link_ntp` / `action_revert_link_ntp` | `fzf` over `/sys/class/net` links → `timedatectl ntp-servers` / `timedatectl revert` (`systemd-networkd` only) |
| `action_set_lang` | `fzf` over enabled `/etc/locale.gen` locales + `C.UTF-8` → updates `LANG` while preserving all existing `LC_*` overrides |
| `action_set_keymap` | `fzf` over `localectl list-keymaps` → `localectl --no-convert set-keymap` |
| `action_set_xkb_layout` | `fzf` over `localectl list-x11-keymap-layouts` → atomic `XKBLAYOUT` update in `/etc/vconsole.conf` |
| `action_toggle_any_locale` | `fzf -m` multi-select toggle over all valid entries in `/etc/locale.gen` |
| `action_locale_gen` | Runs `locale-gen` interactively in the suspended TTY with exit summary |
| `action_apply_vconsole` | Restarts `systemd-vconsole-setup.service` interactively |
| `action_list_locales` / `action_view_*` | Interactive diagnostics (`locale -a`, `localectl`, `timedatectl status`, `timesync-status`, `show-timesync`, `locale`) |

## Instance-attribute path overrides (isolated testing)

All file paths are instance attributes on `LocaleGenEngine` so unit tests (such
as `test_engine_matrix.py`) can redirect every target into a temporary
directory without touching host `/etc`:

- `engine.config_path` — default `/etc/locale.gen` (set via
`__init__(config_path)`)
- `engine.locale_conf_path` — default `/etc/locale.conf`
- `engine.vconsole_conf_path` — default `/etc/vconsole.conf`
- `engine.timesyncd_conf_path` — default `/etc/systemd/timesyncd.conf`
- `engine.timesyncd_dropin_path` — default
`/etc/systemd/timesyncd.conf.d/99-dusky-tui.conf`
- `engine.localtime_path` — default `/etc/localtime`

Live systemd sync calls (`localectl set-locale`, `systemctl restart
systemd-vconsole-setup.service`, `systemctl try-restart
systemd-timesyncd.service`) execute only when `/run/systemd/system` exists
**and** the corresponding path points to its canonical `/etc/...` location,
ensuring isolated tests and offline chroots never mutate host daemons.

## Quirks & authentication

- **Root & `AUTH_REQUIRED`:** Set `REQUIRE_ROOT = True` in schemas targeting
system `/etc` files. Mutating `timedatectl`, `localectl`, and `systemctl` calls pass
`--no-ask-password` so polkit never hangs waiting for TTY input; on
permission/auth denial under non-root UID, the engine retries once with `sudo
-n` (and `sudo -n tee` / `sudo -n rm -f` for file writes/removals) and returns
`"AUTH_REQUIRED"` if passwordless `sudo` fails.
- **`default="nil"` sentinel:** `default="nil"` is the serialized-`None`
sentinel, not a shell command — if an `action` item is triggered with that
default, the TUI executes the literal command `nil`. Always provide a valid
Bash command (or `":"` for a no-op row).

## Example items

```python
# /etc/locale.gen toggle (full two-token or short key):
ConfigItem(
    label="American English (en_US.UTF-8)",
    key="en_US.UTF-8 UTF-8",
    scope="DEFAULT",
    type_="bool",
    default=True,
    group="Popular Locales",
),

# /etc/locale.conf override:
ConfigItem(
    label="Time & Date Format (LC_TIME)",
    key="LC_TIME",
    scope="DEFAULT",
    type_="picker",
    options=["unset", "en_US.UTF-8", "en_GB.UTF-8", "C.UTF-8"],
    default="unset",
    group="Regional Overrides",
),

# /etc/systemd/timesyncd.conf.d/99-dusky-tui.conf [Time] override:
ConfigItem(
    label="Primary NTP Servers (NTP)",
    key="timesync_ntp",
    scope="DEFAULT",
    type_="string",
    default="",
    group="NTP Servers (systemd-timesyncd)",
),

# Interactive action (always set force_interactive=True):
ConfigItem(
    label="Compile Locales (locale-gen)",
    key="action_locale_gen",
    scope="DEFAULT",
    type_="action",
    default="locale-gen; printf '\\n'; read -n 1 -s -r -p 'Press any key to return...'; printf '\\n'",
    force_interactive=True,
    group="Maintenance Actions",
),
```
