#!/usr/bin/env python3
"""
LocaleGenEngine - System region, clock, locale, and Wayland/console keyboard engine.

Manages:
- /etc/locale.gen: glibc locale toggling (strict column-0 parsing, atomic writes).
- /etc/locale.conf + systemd-localed: LANG, LANGUAGE, and all 12 glibc LC_* overrides.
- /etc/vconsole.conf + systemd-vconsole-setup: TTY KEYMAP/FONT and Wayland/XKB layout keys.
- /etc/systemd/timesyncd.conf.d/99-dusky-tui.conf + systemd-timesyncd: NTP server drop-in.
- systemd-timedated: Timezone, NTP sync, and Hardware RTC mode.
"""
import os
import re
lazy import stat
lazy import subprocess
lazy import tempfile
lazy import threading
lazy from pathlib import Path
lazy from typing import Any

from python.frontend.core_types import BaseEngine

_LOCALE_GEN_RE = re.compile(
    r"^(#?)((?:[a-z]{2,3}(?:_[A-Z0-9]{2,3})?(?:\.[A-Za-z0-9-]+)?(?:@[A-Za-z0-9]+)?)|C\.UTF-8)[ \t]+([A-Z][A-Z0-9_-]*)\s*$"
)
_ENV_NEEDS_QUOTE_RE = re.compile(r"""[\s"'\\#$;&|<>()`*?!\[\]{}~]""")
_UNESCAPE_DQUOTE_RE = re.compile(r'\\(["\\])')

_UNSET_SENTINELS = frozenset({"unset", "none", "nil", ""})
_TRUTHY_STRINGS = frozenset({"true", "1", "yes", "on", "t", "y"})

_LOCALE_CONF_KEYS = frozenset({
    "LANG",
    "LANGUAGE",
    "LC_CTYPE",
    "LC_NUMERIC",
    "LC_TIME",
    "LC_COLLATE",
    "LC_MONETARY",
    "LC_MESSAGES",
    "LC_PAPER",
    "LC_NAME",
    "LC_ADDRESS",
    "LC_TELEPHONE",
    "LC_MEASUREMENT",
    "LC_IDENTIFICATION",
})

_VCONSOLE_KEYS = frozenset({
    "KEYMAP",
    "KEYMAP_TOGGLE",
    "FONT",
    "FONT_MAP",
    "FONT_UNIMAP",
    "XKBLAYOUT",
    "XKBMODEL",
    "XKBVARIANT",
    "XKBOPTIONS",
})

_VCONSOLE_TTY_KEYS = frozenset({
    "KEYMAP",
    "KEYMAP_TOGGLE",
    "FONT",
    "FONT_MAP",
    "FONT_UNIMAP",
})

_TIMESYNCD_KEY_MAP = {
    "timesync_ntp": "NTP",
    "timesync_fallback_ntp": "FallbackNTP",
}
_TIMESYNCD_CACHE_MAP = {
    "NTP": "timesync_ntp",
    "FallbackNTP": "timesync_fallback_ntp",
}

_AUTH_ERROR_MARKERS = (
    "access denied",
    "authentication",
    "permission denied",
    "not authorized",
    "interactive authentication required",
    "polkit",
    "password is required",
)


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in _TRUTHY_STRINGS
    return bool(val)


def _unquote_env_value(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        inner = val[1:-1]
        if val[0] == '"':
            return _UNESCAPE_DQUOTE_RE.sub(r"\1", inner)
        return inner
    return val


def _quote_env_value(val: str) -> str:
    if not val or _ENV_NEEDS_QUOTE_RE.search(val):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return val


def _read_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k:
                data[k] = _unquote_env_value(v)
    except OSError:
        pass
    return data


def _serialize_env_file(data: dict[str, str]) -> str:
    return "".join(f"{k}={_quote_env_value(v)}\n" for k, v in sorted(data.items()))


def _read_timesyncd_time_section(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    in_time = False
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                in_time = line[1:-1].strip() == "Time"
                continue
            if in_time and "=" in line:
                k, v = line.split("=", 1)
                k = k.strip()
                if k in _TIMESYNCD_CACHE_MAP:
                    v = v.strip()
                    if not v:
                        result[k] = ""
                    elif result.get(k):
                        result[k] = f"{result[k]} {v}"
                    else:
                        result[k] = v
    except OSError:
        pass
    return result


def _serialize_timesyncd_dropin(data: dict[str, str]) -> str:
    lines = ["[Time]\n"]
    for key in ("NTP", "FallbackNTP"):
        val = data.get(key, "").strip()
        if val:
            lines.append(f"{key}={val}\n")
    return "".join(lines)


def _is_systemd_booted() -> bool:
    return Path("/run/systemd/system").is_dir()


def _is_live_path(path: Path, canonical: str) -> bool:
    return os.path.abspath(str(path)) == canonical


def _is_auth_error(stderr: str) -> bool:
    low = stderr.lower()
    return any(marker in low for marker in _AUTH_ERROR_MARKERS)


class LocaleGenEngine(BaseEngine):
    """
    Engine for glibc /etc/locale.gen, /etc/locale.conf, /etc/vconsole.conf,
    systemd-timesyncd drop-ins, and systemd-timedated / systemd-localed.
    """

    def __init__(self, config_path: str = "/etc/locale.gen") -> None:
        self.config_path = Path(config_path).expanduser().resolve()
        self.locale_conf_path = Path("/etc/locale.conf")
        self.vconsole_conf_path = Path("/etc/vconsole.conf")
        self.timesyncd_conf_path = Path("/etc/systemd/timesyncd.conf")
        self.timesyncd_dropin_path = Path("/etc/systemd/timesyncd.conf.d/99-dusky-tui.conf")
        self.localtime_path = Path("/etc/localtime")
        self.cache: dict[str, Any] = {}
        self.file_mtime_ns: int = 0
        self._lock = threading.Lock()

    @property
    def target_path(self) -> str:
        return str(self.config_path)

    def _load_timesyncd_effective(self) -> dict[str, str]:
        effective: dict[str, str] = {}
        for k, v in _read_timesyncd_time_section(self.timesyncd_conf_path).items():
            if v:
                effective[k] = v
            else:
                effective.pop(k, None)

        dropin_dir = self.timesyncd_dropin_path.parent
        if dropin_dir.is_dir():
            try:
                dropin_files = sorted(dropin_dir.glob("*.conf"))
            except OSError:
                dropin_files = []
            for dropin in dropin_files:
                for k, v in _read_timesyncd_time_section(dropin).items():
                    if v:
                        effective[k] = v
                    else:
                        effective.pop(k, None)
        return effective

    def _refresh_timesyncd_cache(self) -> None:
        effective = self._load_timesyncd_effective()
        for ini_k, cache_k in _TIMESYNCD_CACHE_MAP.items():
            val = effective.get(ini_k, "")
            if val:
                self.cache[cache_k] = val
            else:
                self.cache.pop(cache_k, None)

    def _apply_locale_gen_lines_to_cache(self, lines: list[str]) -> None:
        parsed_full: dict[str, bool] = {}
        parsed_short: dict[str, bool] = {}
        for line in lines:
            match = _LOCALE_GEN_RE.match(line)
            if not match:
                continue
            is_enabled = not bool(match.group(1))
            locale_short = match.group(2)
            locale_full = f"{locale_short} {match.group(3)}"
            parsed_full[locale_full] = parsed_full.get(locale_full, False) or is_enabled
            parsed_short[locale_short] = parsed_short.get(locale_short, False) or is_enabled
        self.cache.update(parsed_full)
        self.cache.update(parsed_short)

    def _run_privileged(self, cmd: list[str], timeout: int = 10) -> tuple[bool, str, str]:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, str(e), str(e)

        if res.returncode == 0:
            return True, res.stdout, res.stderr

        if os.geteuid() != 0 and _is_auth_error(res.stderr):
            try:
                res_sudo = subprocess.run(["sudo", "-n", *cmd], capture_output=True, text=True, timeout=timeout)
            except (OSError, subprocess.TimeoutExpired) as e:
                return False, "AUTH_REQUIRED", str(e)
            if res_sudo.returncode == 0:
                return True, res_sudo.stdout, res_sudo.stderr
            if _is_auth_error(res_sudo.stderr):
                return False, "AUTH_REQUIRED", res_sudo.stderr
            err_msg = res_sudo.stderr.strip() or res_sudo.stdout.strip() or f"Command failed ({res_sudo.returncode})"
            return False, err_msg, res_sudo.stderr

        err_msg = res.stderr.strip() or res.stdout.strip() or f"Command failed ({res.returncode})"
        return False, err_msg, res.stderr

    def load_state(self) -> dict[str, Any]:
        with self._lock:
            self.cache = {}

            # 1. Parse /etc/locale.gen for glibc locale states
            if self.config_path.exists():
                try:
                    with open(self.config_path, "r", encoding="utf-8", errors="replace") as f:
                        self.file_mtime_ns = os.fstat(f.fileno()).st_mtime_ns
                        lines = f.readlines()
                    self._apply_locale_gen_lines_to_cache(lines)
                except OSError as e:
                    print(f"[LocaleGenEngine] Failed to read {self.config_path.name}: {e}")

            # 2. Parse /etc/locale.conf for LANG, LANGUAGE, and LC_* variables
            for k, v in _read_env_file(self.locale_conf_path).items():
                self.cache[k] = v

            # 3. Parse /etc/vconsole.conf for KEYMAP, FONT, and Wayland/XKB settings
            for k, v in _read_env_file(self.vconsole_conf_path).items():
                self.cache[k] = v

            # 4. Parse systemd-timesyncd config and drop-ins under [Time]
            self._refresh_timesyncd_cache()

            # 5. Query timedatectl for timezone, NTP, and RTC state
            try:
                res = subprocess.run(["timedatectl", "show"], capture_output=True, text=True, timeout=2)
                if res.returncode == 0 and res.stdout.strip():
                    for line in res.stdout.splitlines():
                        if "=" not in line:
                            continue
                        k, v = line.split("=", 1)
                        k = k.strip()
                        v = v.strip()
                        if k == "Timezone" and v:
                            self.cache["timezone"] = v
                        elif k == "NTP":
                            self.cache["ntp_sync"] = v.lower() in _TRUTHY_STRINGS
                        elif k == "LocalRTC":
                            self.cache["rtc_local"] = v.lower() in _TRUTHY_STRINGS
            except (OSError, subprocess.TimeoutExpired):
                pass

            # Offline / chroot read-only fallback for timezone via /etc/localtime symlink
            if "timezone" not in self.cache and (self.localtime_path.is_symlink() or self.localtime_path.exists()):
                try:
                    resolved = str(self.localtime_path.resolve())
                    if "/zoneinfo/" in resolved:
                        tz = resolved.split("/zoneinfo/", 1)[1].lstrip("/")
                        if tz:
                            self.cache["timezone"] = tz
                except OSError:
                    pass

            return self.cache

    def write_value(self, target_key: str, target_scope: str, new_value: str, item_type: str = "string") -> tuple[bool, str, str]:
        return self.write_batch([(target_key, target_scope, new_value, item_type)])

    def write_batch(self, changes: list[tuple[str, str, str, str]]) -> tuple[bool, str, str]:
        if not changes:
            return True, "No pending changes.", ""

        with self._lock:
            timedate_ops: dict[str, Any] = {}
            locale_conf_edits: dict[str, str] = {}
            vconsole_edits: dict[str, str] = {}
            timesyncd_edits: dict[str, str] = {}
            locale_gen_changes: dict[str, bool] = {}
            run_locale_gen = False

            for key, _scope, val, itype in changes:
                val_str = str(val).strip()

                if key == "action_locale_gen" or (itype == "action" and "locale-gen" in val_str):
                    run_locale_gen = True
                elif itype == "action":
                    continue
                elif key in ("timezone", "ntp_sync", "rtc_local"):
                    timedate_ops[key] = val
                elif key in _LOCALE_CONF_KEYS or key.startswith("LC_"):
                    locale_conf_edits[key] = val_str
                elif key in _VCONSOLE_KEYS:
                    vconsole_edits[key] = val_str
                elif key in _TIMESYNCD_KEY_MAP:
                    timesyncd_edits[key] = val_str
                else:
                    target_key = key.strip()
                    if target_key:
                        locale_gen_changes[target_key] = _parse_bool(val)

            action_messages: list[str] = []
            errors: list[str] = []
            debug_logs: list[str] = []
            systemd_booted = _is_systemd_booted()

            # 1. timedatectl operations (timezone, NTP sync, Hardware RTC mode)
            if "timezone" in timedate_ops:
                tz_val = str(timedate_ops["timezone"]).strip()
                if tz_val.lower() not in _UNSET_SENTINELS:
                    ok, out, err = self._run_privileged(
                        ["timedatectl", "--no-ask-password", "set-timezone", tz_val],
                        timeout=10,
                    )
                    if not ok:
                        if out == "AUTH_REQUIRED":
                            return False, "AUTH_REQUIRED", err
                        errors.append(f"timedatectl set-timezone failed: {out}")
                    else:
                        self.cache["timezone"] = tz_val
                        action_messages.append(f"Timezone set to {tz_val}.")

            if "ntp_sync" in timedate_ops:
                is_en = _parse_bool(timedate_ops["ntp_sync"])
                ok, out, err = self._run_privileged(
                    ["timedatectl", "--no-ask-password", "set-ntp", "true" if is_en else "false"],
                    timeout=10,
                )
                if not ok:
                    if out == "AUTH_REQUIRED":
                        return False, "AUTH_REQUIRED", err
                    errors.append(f"timedatectl set-ntp failed: {out}")
                else:
                    self.cache["ntp_sync"] = is_en
                    action_messages.append(f"NTP Time Sync set to {'enabled' if is_en else 'disabled'}.")

            if "rtc_local" in timedate_ops:
                is_local = _parse_bool(timedate_ops["rtc_local"])
                ok, out, err = self._run_privileged(
                    ["timedatectl", "--no-ask-password", "set-local-rtc", "true" if is_local else "false"],
                    timeout=10,
                )
                if not ok:
                    if out == "AUTH_REQUIRED":
                        return False, "AUTH_REQUIRED", err
                    errors.append(f"timedatectl set-local-rtc failed: {out}")
                else:
                    self.cache["rtc_local"] = is_local
                    action_messages.append(f"Hardware RTC set to {'Local Time' if is_local else 'UTC'}.")

            # 2. Batched /etc/locale.conf updates (+ full-state localectl sync when live)
            if locale_conf_edits:
                locale_conf_dict = _read_env_file(self.locale_conf_path)
                updated_locale_keys: list[str] = []
                unset_locale_keys: list[str] = []

                for k, val_str in locale_conf_edits.items():
                    if val_str.lower() in _UNSET_SENTINELS:
                        if k != "LANG" and k in locale_conf_dict:
                            del locale_conf_dict[k]
                            unset_locale_keys.append(k)
                    else:
                        if locale_conf_dict.get(k) != val_str:
                            locale_conf_dict[k] = val_str
                            updated_locale_keys.append(k)

                if updated_locale_keys or unset_locale_keys:
                    ok, msg = self._atomic_write(self.locale_conf_path, _serialize_env_file(locale_conf_dict))
                    if not ok:
                        if msg == "AUTH_REQUIRED":
                            return False, "AUTH_REQUIRED", ""
                        errors.append(msg)
                    else:
                        sync_ok = True
                        if systemd_booted and _is_live_path(self.locale_conf_path, "/etc/locale.conf"):
                            if locale_conf_dict:
                                assignments = [f"{k}={v}" for k, v in sorted(locale_conf_dict.items())]
                                cmd = ["localectl", "--no-ask-password", "set-locale", *assignments]
                            else:
                                cmd = ["localectl", "--no-ask-password", "set-locale", "LANG="]
                            ok_ctl, out_ctl, err_ctl = self._run_privileged(cmd, timeout=10)
                            if not ok_ctl:
                                if out_ctl == "AUTH_REQUIRED":
                                    return False, "AUTH_REQUIRED", err_ctl
                                errors.append(f"localectl set-locale failed: {out_ctl}")
                                sync_ok = False
                        if sync_ok:
                            for k in updated_locale_keys:
                                self.cache[k] = locale_conf_dict[k]
                            for k in unset_locale_keys:
                                self.cache.pop(k, None)
                            changed_summary = ", ".join(updated_locale_keys + unset_locale_keys)
                            action_messages.append(f"Updated locale.conf ({changed_summary}).")

            # 3. Batched /etc/vconsole.conf updates (Wayland-clean, zero /etc/X11 writes)
            if vconsole_edits:
                vconsole_dict = _read_env_file(self.vconsole_conf_path)
                updated_vc_keys: list[str] = []
                unset_vc_keys: list[str] = []
                tty_changed = False

                for k, val_str in vconsole_edits.items():
                    if val_str.lower() in _UNSET_SENTINELS:
                        if k in vconsole_dict:
                            del vconsole_dict[k]
                            unset_vc_keys.append(k)
                            if k in _VCONSOLE_TTY_KEYS:
                                tty_changed = True
                    else:
                        if vconsole_dict.get(k) != val_str:
                            vconsole_dict[k] = val_str
                            updated_vc_keys.append(k)
                            if k in _VCONSOLE_TTY_KEYS:
                                tty_changed = True

                if updated_vc_keys or unset_vc_keys:
                    ok, msg = self._atomic_write(self.vconsole_conf_path, _serialize_env_file(vconsole_dict))
                    if not ok:
                        if msg == "AUTH_REQUIRED":
                            return False, "AUTH_REQUIRED", ""
                        errors.append(msg)
                    else:
                        apply_ok = True
                        applied_note = ""
                        if tty_changed and systemd_booted and _is_live_path(self.vconsole_conf_path, "/etc/vconsole.conf"):
                            ok_svc, out_svc, err_svc = self._run_privileged(
                                ["systemctl", "--no-ask-password", "restart", "systemd-vconsole-setup.service"],
                                timeout=10,
                            )
                            if not ok_svc:
                                if out_svc == "AUTH_REQUIRED":
                                    return False, "AUTH_REQUIRED", err_svc
                                errors.append(f"systemd-vconsole-setup restart failed: {out_svc}")
                                apply_ok = False
                            else:
                                applied_note = " and applied console settings"
                        if apply_ok:
                            for k in updated_vc_keys:
                                self.cache[k] = vconsole_dict[k]
                            for k in unset_vc_keys:
                                self.cache.pop(k, None)
                            changed_summary = ", ".join(updated_vc_keys + unset_vc_keys)
                            action_messages.append(f"Updated vconsole.conf ({changed_summary}){applied_note}.")

            # 4. Batched systemd-timesyncd [Time] drop-in updates
            if timesyncd_edits:
                existing_dropin = _read_timesyncd_time_section(self.timesyncd_dropin_path)
                new_dropin = {k: v for k, v in existing_dropin.items() if v}

                for cache_k, val_str in timesyncd_edits.items():
                    ini_k = _TIMESYNCD_KEY_MAP[cache_k]
                    if val_str.lower() in _UNSET_SENTINELS:
                        new_dropin.pop(ini_k, None)
                    else:
                        new_dropin[ini_k] = val_str

                dropin_exists = self.timesyncd_dropin_path.exists()
                needs_disk_op = (new_dropin != {k: v for k, v in existing_dropin.items() if v}) or (
                    bool(new_dropin) != dropin_exists
                )
                if needs_disk_op:
                    if new_dropin:
                        ok, msg = self._atomic_write(
                            self.timesyncd_dropin_path,
                            _serialize_timesyncd_dropin(new_dropin),
                        )
                    else:
                        ok, msg = self._remove_file(self.timesyncd_dropin_path)

                    if not ok:
                        if msg == "AUTH_REQUIRED":
                            return False, "AUTH_REQUIRED", ""
                        errors.append(msg)
                    else:
                        svc_ok = True
                        if systemd_booted and _is_live_path(
                            self.timesyncd_dropin_path,
                            "/etc/systemd/timesyncd.conf.d/99-dusky-tui.conf",
                        ):
                            ok_svc, out_svc, err_svc = self._run_privileged(
                                ["systemctl", "--no-ask-password", "try-restart", "systemd-timesyncd.service"],
                                timeout=10,
                            )
                            if not ok_svc:
                                if out_svc == "AUTH_REQUIRED":
                                    return False, "AUTH_REQUIRED", err_svc
                                errors.append(f"systemd-timesyncd restart failed: {out_svc}")
                                svc_ok = False
                        if svc_ok:
                            self._refresh_timesyncd_cache()
                            action_messages.append("Updated systemd-timesyncd server configuration.")

            # 5. Batched /etc/locale.gen glibc locale toggles
            locale_gen_updated = False
            if locale_gen_changes:
                lines: list[str] = []
                read_ok = True
                if self.config_path.exists():
                    try:
                        with open(self.config_path, "r", encoding="utf-8", errors="replace") as f:
                            self.file_mtime_ns = os.fstat(f.fileno()).st_mtime_ns
                            lines = f.readlines()
                    except OSError as e:
                        errors.append(f"Failed to read {self.config_path.name}: {e}")
                        read_ok = False

                if read_ok:
                    for target_key, is_enabled in locale_gen_changes.items():
                        exact_indices: list[tuple[int, str]] = []
                        short_indices: list[tuple[int, str]] = []

                        for idx, line in enumerate(lines):
                            match = _LOCALE_GEN_RE.match(line)
                            if not match:
                                continue
                            locale_short = match.group(2)
                            locale_full = f"{locale_short} {match.group(3)}"
                            if target_key == locale_full:
                                exact_indices.append((idx, locale_full))
                            elif target_key == locale_short:
                                short_indices.append((idx, locale_full))

                        matched_indices = exact_indices or short_indices
                        if matched_indices:
                            for pos, (idx, locale_full) in enumerate(matched_indices):
                                if is_enabled and pos == 0:
                                    lines[idx] = f"{locale_full}\n"
                                else:
                                    lines[idx] = f"#{locale_full}\n"
                        elif is_enabled:
                            entry_full = target_key if len(target_key.split()) >= 2 else f"{target_key} UTF-8"
                            if lines and not lines[-1].endswith("\n"):
                                lines[-1] = f"{lines[-1]}\n"
                            lines.append(f"{entry_full}\n")

                    ok, msg = self._atomic_write(self.config_path, "".join(lines))
                    if not ok:
                        if msg == "AUTH_REQUIRED":
                            return False, "AUTH_REQUIRED", ""
                        errors.append(msg)
                    else:
                        self._apply_locale_gen_lines_to_cache(lines)
                        for target_key, is_enabled in locale_gen_changes.items():
                            if not is_enabled and target_key not in self.cache:
                                self.cache[target_key] = False
                        locale_gen_updated = True
                        action_messages.append(
                            f"Updated {len(locale_gen_changes)} locale definition(s) in {self.config_path.name}."
                        )

            # 6. Deferred locale-gen compilation (runs after /etc/locale.gen commits)
            if run_locale_gen and not errors:
                ok, out, err = self._run_privileged(["locale-gen"], timeout=120)
                if not ok:
                    if out == "AUTH_REQUIRED":
                        return False, "AUTH_REQUIRED", err
                    errors.append(f"locale-gen failed: {out}")
                else:
                    action_messages.append("Compiled locales via locale-gen.")
                    if out.strip():
                        debug_logs.append(out.strip())

            if locale_gen_updated and not run_locale_gen and not errors:
                action_messages.append("Run 'Compile Locales (locale-gen)' in System Actions to apply.")

            if errors:
                return False, " ".join(action_messages + errors), "\n".join(debug_logs)
            return True, " ".join(action_messages) or "Successfully saved changes.", "\n".join(debug_logs)

    def _atomic_write(self, target_path: Path, final_content: str) -> tuple[bool, str]:
        temp_file_path: Path | None = None
        success = False
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                delete=False,
                encoding="utf-8",
                dir=target_path.parent,
            ) as tf:
                temp_file_path = Path(tf.name)
                tf.write(final_content)
                tf.flush()
                os.fsync(tf.fileno())

            mode = stat.S_IMODE(target_path.stat().st_mode) if target_path.exists() else 0o644
            try:
                os.chmod(temp_file_path, mode)
            except OSError:
                pass

            os.replace(temp_file_path, target_path)
            if target_path == self.config_path:
                self.file_mtime_ns = os.stat(target_path).st_mtime_ns
            success = True
            return True, f"Updated {target_path.name}"
        except PermissionError:
            if temp_file_path and temp_file_path.exists():
                try:
                    temp_file_path.unlink()
                except OSError:
                    pass
            try:
                if not target_path.parent.exists():
                    mk = subprocess.run(
                        ["sudo", "-n", "mkdir", "-p", str(target_path.parent)],
                        capture_output=True,
                        timeout=5,
                    )
                    if mk.returncode != 0:
                        return False, "AUTH_REQUIRED"
                res = subprocess.run(
                    ["sudo", "-n", "tee", str(target_path)],
                    input=final_content.encode("utf-8"),
                    capture_output=True,
                    timeout=5,
                )
                if res.returncode == 0:
                    if target_path == self.config_path:
                        try:
                            self.file_mtime_ns = os.stat(target_path).st_mtime_ns
                        except OSError:
                            pass
                    return True, f"Updated {target_path.name} (via sudo)"
                return False, "AUTH_REQUIRED"
            except (OSError, subprocess.TimeoutExpired):
                return False, "AUTH_REQUIRED"
        except OSError as e:
            return False, f"Write error on {target_path.name}: {e}"
        finally:
            if temp_file_path and temp_file_path.exists() and not success:
                try:
                    temp_file_path.unlink()
                except OSError:
                    pass

    def _remove_file(self, target_path: Path) -> tuple[bool, str]:
        if not target_path.exists():
            return True, f"{target_path.name} already absent"
        try:
            target_path.unlink()
            return True, f"Removed {target_path.name}"
        except PermissionError:
            try:
                res = subprocess.run(
                    ["sudo", "-n", "rm", "-f", str(target_path)],
                    capture_output=True,
                    timeout=5,
                )
                if res.returncode == 0:
                    return True, f"Removed {target_path.name} (via sudo)"
                return False, "AUTH_REQUIRED"
            except (OSError, subprocess.TimeoutExpired):
                return False, "AUTH_REQUIRED"
        except OSError as e:
            return False, f"Failed to remove {target_path.name}: {e}"
