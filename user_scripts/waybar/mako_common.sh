# Shared helpers for waybar/mako.sh and rofi/rofi_mako.sh.
# Sourced by both scripts; must remain set -euo pipefail safe without setting shell flags.

if [[ -n "${_MAKO_COMMON_LOADED:-}" ]]; then
    return 0
fi
_MAKO_COMMON_LOADED=1

# Resolve ignored_apps.toml using dusky_tray's exact precedence order, backed by a
# per-user runtime cache keyed by (path, mtime, ctime, size, inode, device) so Waybar's
# 2-second poll avoids spawning Python when the config has not changed.
mako_load_ignored_json() {
    local repo_fallback="${1:-}"
    local -a candidates=()
    local c="" toml="" stat_sig="" stamp="" cache="" c_stamp="" c_json="" out=""

    if [[ "${XDG_CONFIG_HOME:-}" == /* ]]; then
        candidates+=("${XDG_CONFIG_HOME}/dusky/tray/ignored_apps.toml")
    elif [[ -n "${HOME:-}" ]]; then
        candidates+=("${HOME}/.config/dusky/tray/ignored_apps.toml")
    fi
    if [[ -n "${HOME:-}" ]]; then
        candidates+=("${HOME}/.local/share/dusky/dusky_tray/ignored_apps.toml")
    fi
    if [[ -n "$repo_fallback" ]]; then
        candidates+=("$repo_fallback")
    fi
    candidates+=("/usr/share/dusky_tray/ignored_apps.toml")

    for c in "${candidates[@]}"; do
        if [[ -f "$c" && -r "$c" ]]; then
            toml="$c"
            break
        fi
    done

    if [[ -z "$toml" ]]; then
        IGNORED_JSON="[]"
        return 0
    fi

    stat_sig=$(stat -L -c '%y|%z|%s|%i|%d' -- "$toml" 2>/dev/null) || stat_sig=""
    cache="${XDG_RUNTIME_DIR:-/tmp}/dusky_mako_ignored_apps_${UID}.cache"

    if [[ -n "$stat_sig" ]]; then
        stamp="${toml}|${stat_sig}"
        if [[ -f "$cache" && -r "$cache" ]]; then
            if { IFS= read -r c_stamp && IFS= read -r c_json; } 2>/dev/null <"$cache"; then
                if [[ "$c_stamp" == "$stamp" && "$c_json" == \[*\] ]]; then
                    IGNORED_JSON="$c_json"
                    return 0
                fi
            fi
        fi
    fi

    if out=$(python3 -S -c '
import json, os, sys, tomllib

toml_path, cache_path, stamp = sys.argv[1], sys.argv[2], sys.argv[3]
apps_out = []
try:
    with open(toml_path, "rb") as f:
        data = tomllib.load(f)
    ignored = data.get("ignored")
    apps = ignored.get("apps") if isinstance(ignored, dict) else None
    if isinstance(apps, list):
        apps_out = [a for a in apps if isinstance(a, str)]
except Exception:
    apps_out = []

out = json.dumps(apps_out, separators=(",", ":"))
if stamp and "\n" not in stamp and cache_path:
    tmp_path = f"{cache_path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as cf:
            cf.write(f"{stamp}\n{out}\n")
        os.replace(tmp_path, cache_path)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
print(out)
' "$toml" "$cache" "$stamp" 2>/dev/null) && [[ "$out" == \[*\] ]]; then
        IGNORED_JSON="$out"
    else
        # shellcheck disable=SC2034
        IGNORED_JSON="[]"
    fi
}

mako_signal_waybar() {
    pkill -u "$UID" -RTMIN+8 -x waybar 2>/dev/null || true
}

# Shared jq filter definitions for mako 1.11.0+ flat JSON arrays.
# shellcheck disable=SC2034,SC2016
MAKO_JQ_COMMON='
    def to_notif_array:
        if type == "array" then map(select(type == "object" and .id != null)) else [] end;

    def is_empty_menu_notice:
        .summary == "󰎟 Notifications"
        and .body == "No notifications in buffer."
        and (.app_name == null or .app_name == "" or .app_name == "notify-send");

    def is_ignored($list):
        . as $app |
        if ($app | type) != "string" or $app == "" then false
        else
            ($list | any(
                . as $pat |
                if ($pat | endswith("*")) then
                    ($app | startswith($pat[0:-1]))
                else
                    ($app == $pat)
                end
            ))
        end;

    def to_blacklist_dict:
        split("\n")
        | map(select(length > 0))
        | reduce .[] as $id ({}; .[$id] = true);
'
