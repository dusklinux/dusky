#!/usr/bin/env bash
# Execution constraints for ultimate reliability and safety
set -euo pipefail

_src="${BASH_SOURCE[0]}"
if [[ -L "$_src" || "$_src" != /* ]]; then
    _src=$(readlink -f -- "$_src")
fi
SCRIPT_DIR="${_src%/*}"

# shellcheck source=user_scripts/waybar/mako_common.sh
source "${SCRIPT_DIR}/mako_common.sh"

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
            mako_signal_waybar
            exit 0
            ;;
    esac
done

# Fetch buffers safely with DBus IPC timeout protection (prevents Waybar thread locks)
if ! ACTIVE=$(timeout 1 makoctl list -j 2>/dev/null); then
    ACTIVE="[]"
fi
ACTIVE=${ACTIVE:-[]}

if ! HISTORY=$(timeout 1 makoctl history -j 2>/dev/null); then
    HISTORY="[]"
fi
HISTORY=${HISTORY:-[]}

# Fetch mode and evaluate DND purely in-memory
MAKO_MODE=$(timeout 1 makoctl mode 2>/dev/null || true)
DND_STATE=""
if [[ $'\n'"$MAKO_MODE"$'\n' == *$'\n'"do-not-disturb"$'\n'* ]]; then
    DND_STATE="true"
fi

# Define blacklist target and read safely
BLACKLIST_FILE="${XDG_RUNTIME_DIR:-/tmp}/mako_rofi_blacklist"
BLACKLIST_RAW=""
if [[ -f "$BLACKLIST_FILE" && -r "$BLACKLIST_FILE" ]]; then
    { BLACKLIST_RAW=$(<"$BLACKLIST_FILE"); } 2>/dev/null || true
fi

# Load ignored apps from shared tray/rofi TOML with runtime stat cache
mako_load_ignored_json "${SCRIPT_DIR}/../dusky/dusky_tray/ignored_apps.toml"

# Unified O(1) JSON Processing & Native Serialization via jq
jq -c -n \
    --arg active_raw "$ACTIVE" \
    --arg history_raw "$HISTORY" \
    --arg ignored_raw "$IGNORED_JSON" \
    --arg bl "$BLACKLIST_RAW" \
    --arg dnd "$DND_STATE" \
    --arg mode "$MODE" \
    "${MAKO_JQ_COMMON}"'
    # Helper for vertical alignment centering
    def pad3:
        tostring |
        length as $l |
        if $l >= 3 then .
        elif $l == 2 then "\u2005" + . + "\u2005"
        elif $l == 1 then " " + . + " "
        else "   " end;

    "󰂛" as $dnd_icon | "󰂚" as $norm_icon |

    (try ($active_raw | fromjson) catch [] | to_notif_array) as $active
    | (try ($history_raw | fromjson) catch [] | to_notif_array) as $history
    | (try ($ignored_raw | fromjson) catch [] | if type == "array" then map(select(type == "string")) else [] end) as $ignored
    | ($bl | to_blacklist_dict) as $blacklist_dict

    # Calculate true pending count in a single filtered pass
    | ($active + $history)
    | unique_by(.id)
    | map(select(
        (.summary | type) == "string"
        and .summary != ""
        and (is_empty_menu_notice | not)
        and (.app_name | is_ignored($ignored) | not)
        and ($blacklist_dict[.id | tostring] | not)
    ))
    | length as $count

    # Native JSON structural generation based on parsed arguments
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
