#!/usr/bin/env bash
# ~/user_scripts/rofi/dusky_launcher.sh
# Unified All-in-One Launcher & Data Provider

set -uo pipefail

# ==============================================================================
# 1. DATA PROVIDER MODE (Populates the "Dusky" tab)
# This executes ONLY when Rofi calls the script back looking for data.
# ==============================================================================
if [[ "${1:-}" == "--rofi-mode" ]]; then
    # ROFI_RETV state: 0 = Initial load, 1 = User selected an item
    if [[ -z "${ROFI_RETV:-}" || "${ROFI_RETV}" -eq 0 ]]; then

        # Tell Rofi this script provides Pango markup so Combi mode does not escape the tags
        printf '\0markup-rows\x1ftrue\n'

        # Scan XDG application directories in spec priority order (user overrides system)
        declare -a app_dirs=("${XDG_DATA_HOME:-$HOME/.local/share}/applications")
        IFS=':' read -r -a xdg_data_dirs <<< "${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
        for data_dir in "${xdg_data_dirs[@]}"; do
            [[ -n "$data_dir" ]] && app_dirs+=("${data_dir%/}/applications")
        done

        declare -A seen_ids=()
        shopt -s nullglob nocaseglob
        for dir in "${app_dirs[@]}"; do
            [[ -d "$dir" ]] || continue
            for file in "$dir"/*dusky*.desktop; do
                [[ -f "$file" ]] || continue

                desktop_id="${file##*/}"
                [[ -v "seen_ids[$desktop_id]" ]] && continue
                seen_ids["$desktop_id"]=1

                name="" desc="" icon="" exec_line="" hidden="" nodisplay=""
                in_entry=0

                # Parse strictly within the [Desktop Entry] group
                while IFS= read -r line || [[ -n "$line" ]]; do
                    line="${line%$'\r'}"
                    if [[ "$line" == "[Desktop Entry]" ]]; then
                        in_entry=1
                        continue
                    elif [[ "$line" == \[*\] ]]; then
                        in_entry=0
                        continue
                    fi
                    (( in_entry )) || continue

                    if [[ "$line" == Name=* && -z "$name" ]]; then
                        name="${line#Name=}"
                    elif [[ "$line" == GenericName=* && -z "$desc" ]]; then
                        desc="${line#GenericName=}"
                    elif [[ "$line" == Icon=* && -z "$icon" ]]; then
                        icon="${line#Icon=}"
                    elif [[ "$line" == Exec=* && -z "$exec_line" ]]; then
                        exec_line="${line#Exec=}"
                    elif [[ "$line" == Hidden=* && -z "$hidden" ]]; then
                        hidden="${line#Hidden=}"
                    elif [[ "$line" == NoDisplay=* && -z "$nodisplay" ]]; then
                        nodisplay="${line#NoDisplay=}"
                    fi
                done < "$file"

                [[ "${hidden,,}" == "true" || "${nodisplay,,}" == "true" ]] && continue
                [[ -n "$name" && -n "$exec_line" ]] || continue

                # Escape XML entities natively (escape '&' for Bash 5.2+ patsub_replacement)
                name="${name//&/\&amp;}"
                name="${name//</\&lt;}"
                name="${name//>/\&gt;}"
                desc="${desc//&/\&amp;}"
                desc="${desc//</\&lt;}"
                desc="${desc//>/\&gt;}"

                # Format text: "Name (Description)" using Pango markup
                if [[ -n "$desc" ]]; then
                    display_text="${name} <span alpha='60%'><i>(${desc})</i></span>"
                else
                    display_text="${name}"
                fi

                printf '%s\0icon\x1f%s\x1finfo\x1f%s\n' "$display_text" "$icon" "$file"
            done
        done
        shopt -u nullglob nocaseglob

    elif [[ "${ROFI_RETV:-0}" -eq 1 ]]; then
        # The user hit enter. Extract the desktop file path from ROFI_INFO
        if [[ -n "${ROFI_INFO:-}" && -f "$ROFI_INFO" ]]; then

            exec_cmd="" work_dir="" terminal=""
            in_entry=0
            while IFS= read -r line || [[ -n "$line" ]]; do
                line="${line%$'\r'}"
                if [[ "$line" == "[Desktop Entry]" ]]; then
                    in_entry=1
                    continue
                elif [[ "$line" == \[*\] ]]; then
                    in_entry=0
                    continue
                fi
                (( in_entry )) || continue

                if [[ "$line" == Exec=* && -z "$exec_cmd" ]]; then
                    exec_cmd="${line#Exec=}"
                elif [[ "$line" == Path=* && -z "$work_dir" ]]; then
                    work_dir="${line#Path=}"
                elif [[ "$line" == Terminal=* && -z "$terminal" ]]; then
                    terminal="${line#Terminal=}"
                fi
            done < "$ROFI_INFO"

            if [[ -n "$exec_cmd" ]]; then
                # Preserve escaped literal %% before stripping XDG Exec field codes
                exec_cmd="${exec_cmd//%%/$'\x01'}"
                exec_cmd="${exec_cmd//%[fFuUdDnNickvm]/}"
                exec_cmd="${exec_cmd//$'\x01'/%}"

                if [[ "${terminal,,}" == "true" ]]; then
                    (
                        [[ -n "$work_dir" && -d "$work_dir" ]] && cd -- "$work_dir"
                        exec dusky-run -- rofi-sensible-terminal -e sh -c "$exec_cmd"
                    ) </dev/null >/dev/null 2>&1 &
                else
                    (
                        [[ -n "$work_dir" && -d "$work_dir" ]] && cd -- "$work_dir"
                        exec dusky-run -- sh -c "$exec_cmd"
                    ) </dev/null >/dev/null 2>&1 &
                fi
                disown
            fi
        fi
    fi
    exit 0
fi

# ==============================================================================
# 2. UI LAUNCHER MODE
# ==============================================================================

# Get absolute path to this script so Rofi knows exactly what to call back
SCRIPT_PATH="$(realpath "$0")"

# Dynamic UI Injection (inherits search/ranking/colors from config.rasi)
THEME_INJECTION='
mainbox {
    children: [ inputbar, mode-switcher, message, listview ];
}
mode-switcher {
    orientation: horizontal;
    spacing: 10px;
    background-color: transparent;
}
button {
    padding: 8px 12px;
    border-radius: 8px;
    background-color: @var-input-bg;
    text-color: @var-text-def;
    cursor: pointer;
}
button selected {
    background-color: @var-active-bg;
    text-color: @var-text-active;
}
listview {
    fixed-height: false;
}
element-text {
    markup: true;
}
'

# Inherit fuzzy matching, fzf-v2 sorting, drun-match-fields, and gio-launch: false from config.rasi
exec rofi -show combi \
     -modes "drun,combi,Dusky:${SCRIPT_PATH} --rofi-mode" \
     -combi-modes "drun,Dusky" \
     -combi-hide-mode-prefix \
     -display-drun "󰀻 Apps" \
     -display-combi "󰜉 All" \
     -display-Dusky "󰒓 Dusky" \
     -markup \
     -theme-str "$THEME_INJECTION"
