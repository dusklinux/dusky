#!/usr/bin/env bash
# Execution constraints for ultimate reliability and safety
set -euo pipefail

# Parse arguments
MODE="horizontal"
for arg in "$@"; do
    case "$arg" in
        --vertical) MODE="vertical" ;;
        --horizontal) MODE="horizontal" ;;
        --clear)
            # 1. Wipe the Rofi blacklist to prevent infinite file growth
            rm -f "${XDG_RUNTIME_DIR:-/tmp}/mako_rofi_blacklist"
            # 2. Hard restart Mako to completely flush active and history memory buffers
            if ! systemctl --user is-active --quiet mako.service; then
                # An unmanaged daemon may still own the notification bus name.
                pkill -u "$UID" -x mako || [[ $? == 1 ]]
                if timeout 5s pidwait -u "$UID" -x mako; then
                    :
                else
                    status=$?
                    if (( status != 1 )); then
                        printf 'mako: shutdown wait failed (status %s); restart aborted\n' "$status" >&2
                        exit "$status"
                    fi
                fi
            fi
            # The Mako package ships this Type=dbus unit; restart also starts it
            # when inactive and waits until the notification bus name is acquired.
            systemctl --user restart mako.service
            exit 0
            ;;
    esac
done

# Fetch buffers safely with DBus IPC timeout protection (prevents Waybar thread locks)
# We default to '[]' to ensure jq always gets valid JSON even if DBus is temporarily locked
ACTIVE=$(timeout 1 makoctl list -j 2>/dev/null || echo "[]")
ACTIVE=${ACTIVE:-[]}

HISTORY=$(timeout 1 makoctl history -j 2>/dev/null || echo "[]")
HISTORY=${HISTORY:-[]}

# Fetch mode and evaluate DND purely in-memory
MAKO_MODE=$(timeout 1 makoctl mode 2>/dev/null || true)
DND_STATE=""
if [[ "$MAKO_MODE" =~ "do-not-disturb" ]]; then
    DND_STATE="true"
fi

# Define blacklist target and read securely
BLACKLIST_FILE="${XDG_RUNTIME_DIR:-/tmp}/mako_rofi_blacklist"
BLACKLIST_RAW=""
if [[ -f "$BLACKLIST_FILE" && -r "$BLACKLIST_FILE" ]]; then
    { BLACKLIST_RAW=$(<"$BLACKLIST_FILE"); } 2>/dev/null || true
fi

# Read ignored apps from the shared tray/rofi configuration with packaged fallback
SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd) || SCRIPT_DIR=""
IGNORED_APPS_CANDIDATES=()
if [[ "${XDG_CONFIG_HOME:-}" == /* ]]; then
    IGNORED_APPS_CANDIDATES+=("${XDG_CONFIG_HOME}/dusky/tray/ignored_apps.toml")
elif [[ -n "${HOME:-}" ]]; then
    IGNORED_APPS_CANDIDATES+=("${HOME}/.config/dusky/tray/ignored_apps.toml")
fi
if [[ -n "${HOME:-}" ]]; then
    IGNORED_APPS_CANDIDATES+=("${HOME}/.local/share/dusky/dusky_tray/ignored_apps.toml")
fi
IGNORED_APPS_CANDIDATES+=("/usr/share/dusky_tray/ignored_apps.toml")
if [[ -n "$SCRIPT_DIR" ]]; then
    IGNORED_APPS_CANDIDATES+=("${SCRIPT_DIR}/../dusky/dusky_tray/ignored_apps.toml")
fi

IGNORED_APPS_TOML=""
for candidate in "${IGNORED_APPS_CANDIDATES[@]}"; do
    if [[ -f "$candidate" ]]; then
        IGNORED_APPS_TOML="$candidate"
        break
    fi
done

IGNORED_JSON="[]"
if [[ -n "$IGNORED_APPS_TOML" && -r "$IGNORED_APPS_TOML" ]]; then
    IGNORED_JSON=$(python3 -S -c '
import json, sys, tomllib

with open(sys.argv[1], "rb") as f:
    data = tomllib.load(f)
ignored = data.get("ignored")
apps = ignored.get("apps") if isinstance(ignored, dict) else []
if isinstance(apps, list):
    print(json.dumps([a for a in apps if isinstance(a, str)]))
else:
    print("[]")
' "$IGNORED_APPS_TOML" 2>/dev/null || echo "[]")
    IGNORED_JSON=${IGNORED_JSON:-[]}
fi

# Unified O(1) JSON Processing & Native Serialization via jq
jq -c -n \
    --argjson active "$ACTIVE" \
    --argjson history "$HISTORY" \
    --argjson ignored "$IGNORED_JSON" \
    --arg bl "$BLACKLIST_RAW" \
    --arg dnd "$DND_STATE" \
    --arg mode "$MODE" '
    
    # Safely extract notification arrays (handles flat arrays, {"data": [...]}, and {"data": [[...]]})
    def extract_notifs:
        (if type == "object" and (.data | type) == "array" then .data
         elif type == "array" then .
         else [] end)
        | [ .[] | if type == "array" then .[] else . end | select(type == "object") ];

    def app_name:
        .app_name // .["app-name"];

    def is_empty_menu_notice:
        .summary == "󰎟 Notifications"
        and .body == "No notifications in buffer."
        and ((app_name // "") == "" or (app_name // "") == "notify-send");

    # Match exact app names and trailing-* prefix patterns from ignored_apps.toml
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
        
    # Helper for vertical alignment centering
    def pad3:
        tostring |
        length as $l |
        if $l >= 3 then .
        elif $l == 2 then "\u2005" + . + "\u2005"
        elif $l == 1 then " " + . + " "
        else "   " end;

    "󰂛" as $dnd_icon | "󰂚" as $norm_icon |

    # 1. Construct O(1) lookup dictionary for blacklisted IDs
    ($bl | split("\n") | map(select(length > 0)) | reduce .[] as $id ({}; .[$id] = true)) as $blacklist_dict
    
    # 2. Calculate true pending count in a single filtered pass using extracted flat arrays
    | (($active | extract_notifs) + ($history | extract_notifs))
    | unique_by(.id)
    | map(select(.summary != null and .summary != "" and (is_empty_menu_notice | not)))
    
    # Apply the ignore and blacklist filters securely in one pass
    | map(select((app_name | is_ignored($ignored) | not) and ($blacklist_dict[.id | tostring] | not)))
    | length as $count
    
# 3. Native JSON structural generation based on parsed arguments
    | if ($dnd != "") then
        {
            "text": (if $mode == "vertical" then (if $count == 0 then ($dnd_icon | pad3) else ($count | pad3) + "\n" + ($dnd_icon | pad3) end) else (if $count == 0 then $dnd_icon else "\($dnd_icon) \($count)" end) end),
            "tooltip": "Do Not Disturb (\($count) pending)",
            "class": (if $count == 0 then "dnd" else "dnd-pending" end)
        }
      else
        {
            "text": (if $mode == "vertical" then (if $count == 0 then ($norm_icon | pad3) else ($count | pad3) + "\n" + ($norm_icon | pad3) end) else (if $count == 0 then $norm_icon else "\($norm_icon) \($count)" end) end),
            "tooltip": (if $count == 0 then "No notifications" else "\($count) pending notifications" end),
            "class": (if $count == 0 then "empty" else "pending" end)
        }
      end
'
