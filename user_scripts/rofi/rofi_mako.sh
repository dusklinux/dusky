#!/usr/bin/env bash

_src="${BASH_SOURCE[0]}"
if [[ -L "$_src" || "$_src" != /* ]]; then
    _src=$(readlink -f -- "$_src")
fi
SCRIPT_DIR="${_src%/*}"

# shellcheck source=user_scripts/waybar/mako_common.sh
source "${SCRIPT_DIR}/../waybar/mako_common.sh"

# Fetch active and history buffers with DBus IPC timeout protection
if ! ACTIVE=$(timeout 1 makoctl list -j 2>/dev/null); then
    ACTIVE="[]"
fi
ACTIVE=${ACTIVE:-[]}

if ! HISTORY=$(timeout 1 makoctl history -j 2>/dev/null); then
    HISTORY="[]"
fi
HISTORY=${HISTORY:-[]}

BLACKLIST_FILE="${XDG_RUNTIME_DIR:-/tmp}/mako_rofi_blacklist"
BLACKLIST_RAW=""
if [[ -f "$BLACKLIST_FILE" && -r "$BLACKLIST_FILE" ]]; then
    { BLACKLIST_RAW=$(<"$BLACKLIST_FILE"); } 2>/dev/null || true
fi

# Load ignored apps from shared tray/rofi TOML with runtime stat cache
mako_load_ignored_json "${SCRIPT_DIR}/../dusky/dusky_tray/ignored_apps.toml"

TIMES_RAW="{}"
if systemctl --user is-enabled --quiet dusky_notif_time.service 2>/dev/null; then
    TIMES_FILE="${XDG_RUNTIME_DIR:-/tmp}/dusky_notif_times.json"
    if [[ -f "$TIMES_FILE" && -r "$TIMES_FILE" ]]; then
        { TIMES_RAW=$(<"$TIMES_FILE"); } 2>/dev/null || true
    fi
    TIMES_RAW=${TIMES_RAW:-"{}"}
fi

# 1. Parse JSON: Tag sources, sanitize Pango, and format for Rofi
MENU_PAYLOAD=$(jq -j -n \
    --arg active_raw "$ACTIVE" \
    --arg history_raw "$HISTORY" \
    --arg ignored_raw "$IGNORED_JSON" \
    --arg times_raw "$TIMES_RAW" \
    --arg bl "$BLACKLIST_RAW" \
    "${MAKO_JQ_COMMON}"'
    def escape_pango:
        if type == "string" then
            gsub("&"; "&amp;")
            | gsub("<"; "&lt;")
            | gsub(">"; "&gt;")
            | gsub("\""; "&quot;")
            | gsub("'\''"; "&apos;")
        else
            ""
        end;

    def non_empty_str:
        if type == "string" and . != "" then . else null end;

    def clean_app:
        (.app_name | non_empty_str) as $app |
        if $app == null or $app == "notify-send" or $app == "mako" then
            ""
        else
            "[\($app | escape_pango)] "
        end;

    def clean_time($t_dict):
        ($t_dict[.id | tostring] | non_empty_str) as $t |
        if $t == null then "" else " <span alpha=\"50%\" size=\"smaller\">• \($t | escape_pango)</span>" end;

    def clean_body:
        (.body | non_empty_str) as $b |
        if $b == null then
            "\n<span alpha=\"50%\" size=\"smaller\"><i>No additional details</i></span>"
        else
            "\n<span alpha=\"75%\" size=\"smaller\">\($b | gsub("<[^>]+>"; "") | escape_pango | gsub("[\r\n]+"; " ") | sub("^\\s+"; ""))</span>"
        end;

    (try ($active_raw | fromjson) catch [] | to_notif_array | map(. + {__source: "active"})) as $a
    | (try ($history_raw | fromjson) catch [] | to_notif_array | map(. + {__source: "history"})) as $h
    | (try ($ignored_raw | fromjson) catch [] | if type == "array" then map(select(type == "string")) else [] end) as $ignored
    | (try ($times_raw | fromjson) catch {} | if type == "object" then . else {} end) as $times
    | ($bl | to_blacklist_dict) as $blacklist_dict

    | ($a + $h)
    | unique_by(.id)
    | sort_by(.id)
    | reverse
    | .[]
    | select(
        (.summary | type) == "string"
        and .summary != ""
        and (is_empty_menu_notice | not)
        and (.app_name | is_ignored($ignored) | not)
        and ($blacklist_dict[.id | tostring] | not)
    )

    # Output Format: ID [US] APP [US] SOURCE [US] UI_STRING [RS]
    | "\(.id)\u001f\(((.desktop_entry | non_empty_str) // (.app_name | non_empty_str) // "") | gsub("[\u001e\u001f\t\r\n]"; " "))\u001f\(.__source)\u001f\(("<b>\(clean_app)\(.summary | gsub("<[^>]+>"; "") | escape_pango | gsub("[\r\n]+"; " "))</b>\(clean_time($times))\(clean_body)") | gsub("[\u001e\u001f]"; " "))\u001e"
')

# 2. Safely parse the payload into parallel arrays
ID_ARRAY=()
APP_ARRAY=()
SRC_ARRAY=()
MENU_STRING=""

if [[ -n "$MENU_PAYLOAD" ]]; then
    while IFS=$'\x1f' read -r -d $'\x1e' id app source text; do
        [[ -z "$id" ]] && continue
        ID_ARRAY+=("$id")
        APP_ARRAY+=("$app")
        SRC_ARRAY+=("$source")
        MENU_STRING+="${text}"$'\x1e'
    done <<< "$MENU_PAYLOAD"
fi

if (( ${#ID_ARRAY[@]} == 0 )); then
    notify-send -a "notify-send" -t 1500 "󰎟 Notifications" "No notifications in buffer."
    exit 0
fi

# 3. Execute Rofi
SELECTED_INDEX=$(printf '%s' "$MENU_STRING" | rofi -dmenu -i -no-show-icons -no-custom -p "󰎟 Notifications" \
    -mesg "<b>Alt+y</b>: Clear All  |  <b>Alt+t</b>: Toggle DND  |  <b>Click</b>: Action/Dismiss" \
    -markup-rows \
    -sep '\x1e' \
    -format 'i' \
    -eh 2 \
    -kb-custom-2 "Alt+y" \
    -kb-custom-3 "Alt+t" \
    -theme-str 'window {width: 45%;} listview {lines: 6; fixed-height: false;} element {padding: 10px 14px;} element-text {vertical-align: 0.5;}')

ROFI_EXIT=$?

# 4. Handle Execution safely and asynchronously
case $ROFI_EXIT in
    0)
        # Verify SELECTED_INDEX is a valid array index
        if [[ "$SELECTED_INDEX" =~ ^[0-9]+$ ]] && (( SELECTED_INDEX < ${#ID_ARRAY[@]} )); then
            SELECTED_ID="${ID_ARRAY[$SELECTED_INDEX]}"
            SELECTED_APP="${APP_ARRAY[$SELECTED_INDEX]}"
            SELECTED_SRC="${SRC_ARRAY[$SELECTED_INDEX]}"

            if [[ "$SELECTED_SRC" == "active" ]]; then
                # 1. Trigger DBus action for live notifications (handles URLs flawlessly)
                makoctl invoke -n "$SELECTED_ID" default 2>/dev/null
                # 2. Dismiss active notification without pushing it into Mako history
                makoctl dismiss --no-history -n "$SELECTED_ID" 2>/dev/null
            else
                # Fallback for expired history items (brings app to front safely)
                if [[ -n "$SELECTED_APP" && "$SELECTED_APP" != "notify-send" && "$SELECTED_APP" != "mako" ]]; then
                    # Grouped and backgrounded cleanly to prevent Rofi/Hyprland hanging
                    { gtk-launch "$SELECTED_APP" || hyprctl dispatch exec "$SELECTED_APP"; } >/dev/null 2>&1 &
                fi
            fi

            # 3. Blacklist from UI (also covers active items that expired mid-click) and refresh Waybar
            printf '%s\n' "$SELECTED_ID" >> "$BLACKLIST_FILE"
            mako_signal_waybar
        fi
        ;;
    11)
        # Alt+Y Wipe: delegate to waybar/mako.sh --clear (handles service restart & Waybar signal)
        bash "${SCRIPT_DIR}/../waybar/mako.sh" --clear
        ;;
    12)
        # Alt+T Toggle Do Not Disturb
        if timeout 1 makoctl mode 2>/dev/null | grep -qxF "do-not-disturb"; then
            makoctl mode -r do-not-disturb 2>/dev/null
            notify-send -a "mako" -u normal "󰂚  Do Not Disturb" "Disabled"
        else
            makoctl mode -a do-not-disturb 2>/dev/null
        fi
        mako_signal_waybar
        ;;
esac
