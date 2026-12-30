#!/usr/bin/env bash

# Fetch active and history buffers
ACTIVE=$(makoctl list -j 2>/dev/null || echo "[]")
HISTORY=$(makoctl history -j 2>/dev/null || echo "[]")

[[ -z "$ACTIVE" ]] && ACTIVE="[]"
[[ -z "$HISTORY" ]] && HISTORY="[]"

BLACKLIST_FILE="${XDG_RUNTIME_DIR:-/tmp}/mako_rofi_blacklist"
BLACKLIST_RAW=$(cat "$BLACKLIST_FILE" 2>/dev/null || echo "")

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
    [[ -z "$IGNORED_JSON" ]] && IGNORED_JSON="[]"
fi

if systemctl --user is-enabled --quiet dusky_notif_time.service 2>/dev/null; then
    TIMES_FILE="${XDG_RUNTIME_DIR:-/tmp}/dusky_notif_times.json"
    TIMES_RAW=$(cat "$TIMES_FILE" 2>/dev/null || echo "{}")
    [[ -z "$TIMES_RAW" ]] && TIMES_RAW="{}"
else
    TIMES_RAW="{}"
fi

# 1. Parse JSON: Tag sources, sanitize Pango, and format for Rofi
MENU_PAYLOAD=$(jq -j -n \
  --argjson active "$ACTIVE" \
  --argjson history "$HISTORY" \
  --argjson ignored "$IGNORED_JSON" \
  --argjson times "$TIMES_RAW" \
  --arg bl "$BLACKLIST_RAW" '
  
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

  # SAFELY define all the apps and modules we want to ignore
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

  def escape_pango: 
      if type == "string" then 
        gsub("&"; "&amp;") | gsub("<"; "&lt;") | gsub(">"; "&gt;") | gsub("\""; "&quot;") | gsub("'\''"; "&apos;")
      else 
        . 
      end;

  def clean_app:
      (app_name) as $app |
      if $app == "notify-send" or $app == "mako" or $app == null or $app == "" then
        ""
      else
        "[\($app | escape_pango)] "
      end;

  def clean_time($t_dict):
      ($t_dict[.id | tostring]) as $t |
      if $t == null or $t == "" then "" else " <span alpha=\"50%\" size=\"smaller\">• \($t)</span>" end;

  def clean_body:
      if .body == null or .body == "" then
        "\n<span alpha=\"50%\" size=\"smaller\"><i>No additional details</i></span>"
      else
        "\n<span alpha=\"75%\" size=\"smaller\">\((.body) | gsub("<[^>]+>"; "") | escape_pango | gsub("\n"; " ") | sub("^\\s+"; ""))</span>"
      end;

  # Parse blacklist into an array
  ($bl | split("\n") | map(select(. != ""))) as $blacklisted_ids

  # Tag objects with their origin buffer so we know if DBus URLs are still alive
  | ($active | extract_notifs | map(. + {__source: "active"})) as $a
  | ($history | extract_notifs | map(. + {__source: "history"})) as $h

  | ($a + $h) 
  | unique_by(.id) 
  | sort_by(.id) 
  | reverse 
  | .[] 
  | select(.summary != null and .summary != "" and (is_empty_menu_notice | not))
  
  # Apply the ignore filter securely
  | select((app_name) | is_ignored($ignored) | not)
  
  # Filter out blacklisted IDs
  | select((.id | tostring) as $id_str | $blacklisted_ids | index($id_str) | not)
  
  # Output Format: ID [US] APP [US] SOURCE [US] UI_STRING [RS]
  | "\(.id)\u001f\(.desktop_entry // .["desktop-entry"] // app_name // "" | gsub("[\u001e\u001f\t]";" "))\u001f\(.__source)\u001f\(("<b>\(clean_app)\(.summary | gsub("<[^>]+>"; "") | escape_pango)</b>\(clean_time($times))\(clean_body)") | gsub("[\u001e\u001f]"; " "))\u001e"
')

if [[ -z "$MENU_PAYLOAD" ]]; then
    notify-send -a "notify-send" -t 1500 "󰎟 Notifications" "No notifications in buffer."
    exit 0
fi

# 2. Safely parse the payload into parallel arrays
ID_ARRAY=()
APP_ARRAY=()
SRC_ARRAY=()
MENU_STRING=""

while IFS=$'\x1f' read -r -d $'\x1e' id app source text; do
    [[ -z "$id" ]] && continue
    ID_ARRAY+=("$id")
    APP_ARRAY+=("$app")
    SRC_ARRAY+=("$source")
    MENU_STRING+="${text}"$'\x1e'
done <<< "$MENU_PAYLOAD"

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
        # Verify SELECTED_INDEX is a valid positive integer
        if [[ "$SELECTED_INDEX" =~ ^[0-9]+$ ]]; then
            SELECTED_ID="${ID_ARRAY[$SELECTED_INDEX]}"
            SELECTED_APP="${APP_ARRAY[$SELECTED_INDEX]}"
            SELECTED_SRC="${SRC_ARRAY[$SELECTED_INDEX]}"
            
            if [[ "$SELECTED_SRC" == "active" ]]; then
                # 1. Trigger DBus action for live notifications (handles URLs flawlessly)
                makoctl invoke -n "$SELECTED_ID" default 2>/dev/null
            else
                # 2. Fallback for expired history items (Brings app to front safely)
                if [[ -n "$SELECTED_APP" && "$SELECTED_APP" != "notify-send" && "$SELECTED_APP" != "mako" ]]; then
                    # Grouped and backgrounded cleanly to prevent Rofi/Hyprland hanging
                    { gtk-launch "$SELECTED_APP" || hyprctl dispatch exec "$SELECTED_APP"; } >/dev/null 2>&1 &
                fi
            fi
            
            # 3. Dismiss from screen and Blacklist from UI
            makoctl dismiss -n "$SELECTED_ID" 2>/dev/null
            echo "$SELECTED_ID" >> "$BLACKLIST_FILE"
        fi
        ;;
    11)
        # Alt+Y Wipe
        rm -f "$BLACKLIST_FILE"
        
        if systemctl --user is-active --quiet mako.service; then
            systemctl --user restart mako.service
        else
            pkill -x mako && dusky-run -- mako &
        fi
        ;;
    12)
        # Alt+T Toggle Do Not Disturb
        if makoctl mode | grep -qw "do-not-disturb"; then
            makoctl mode -r do-not-disturb
            notify-send -a "mako" -u normal "󰂚  Do Not Disturb" "Disabled"
        else
            makoctl mode -a do-not-disturb
        fi
        ;;
esac
