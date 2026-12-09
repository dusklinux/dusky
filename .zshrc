# =============================================================================
# ~/.zshrc - Zsh Configuration (Modular Architecture)
#
# Sections are ordered specifically to respect Zsh initialization sequences:
# 1. Environment Variables & Path
# 2. History Configuration
# 3. Completion System (Must precede plugins)
# 4. Keybindings & Shell Options
# 5. Aliases & Core Functions
# 6. External Modules (Modular Sourcing)
# 7. Prompt & Tool Initialization
# 8. Plugins (Syntax Highlighting MUST be last)
# 9. TTY Auto-Login
# 10. User Customizations (Immune to Updates)
# =============================================================================

# Exit early if not interactive (prevents breaking SCP/SFTP/rsync)
[[ -o interactive ]] || return

# -----------------------------------------------------------------------------
# [3] COMPLETION SYSTEM
# -----------------------------------------------------------------------------
setopt EXTENDED_GLOB

# 1. zstyle configurations MUST be declared before compinit
if [[ -z "$LS_COLORS" ]] && command -v dircolors >/dev/null; then
  eval "$(dircolors -b)"
fi

zstyle ':completion:*' menu select
zstyle ':completion:*' list-colors "${(s.:.)LS_COLORS}"
zstyle ':completion:*:descriptions' format '%B%F{yellow}%d%f%b'
zstyle ':completion:*' group-name ''
zstyle ':completion:*' matcher-list 'm:{a-zA-Z}={A-Za-z}' 'r:|=*' 'l:|=* r:|=*'

() {
  local cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/zsh"
  [[ -d "$cache_dir" ]] || mkdir -p "$cache_dir"
  zstyle ':completion:*' use-cache on
  zstyle ':completion:*' cache-path "$cache_dir/zcompcache"

  # 2. Optimized initialization: Regenerate compdump cache once every 24 hours
  autoload -Uz compinit
  local zcompdump="${ZDOTDIR:-$HOME}/.zcompdump"
  local -a dump_cache=($zcompdump(#qN.mh-24))

  if (( ${#dump_cache} )); then
    compinit -C
  else
    compinit
    touch "$zcompdump"
  fi
}

# -----------------------------------------------------------------------------
# [1] ENVIRONMENT VARIABLES & PATH
# -----------------------------------------------------------------------------
export TERMINAL='kitty'
export EDITOR='nvim'
export VISUAL='nvim'

# Compilation Optimization: Moved to ~/.config/pacman/makepkg.conf

# Clipboard DB path: refresh at startup and at each interactive prompt.
# Read the toggler's file as literal data, using the daemon's path/fallback rules.
_dusky_clipboard_env() {
  emulate -L zsh
  local env_file="${XDG_CONFIG_HOME:-$HOME/.config}/dusky/settings/cliphist_db_env"
  local line val MATCH MBEGIN MEND
  local -a match mbegin mend
  local assignment='^[[:space:]]*(export[[:space:]]+)?CLIPHIST_DB_PATH[[:space:]]*=[[:space:]]*(.*)$'
  local double_quote='^"([^"]*)"' single_quote="^'([^']*)'"
  export CLIPHIST_DB_PATH="${XDG_CACHE_HOME:-$HOME/.cache}/cliphist/db"
  if [[ -f $env_file && ! -L $env_file && -r $env_file ]]; then
    while IFS= read -r line || [[ -n $line ]]; do
      [[ $line =~ $assignment ]] || continue
      val=$match[2]
      if [[ $val =~ $double_quote || $val =~ $single_quote ]]; then
        val=$match[1]
      else
        val=${val%%[[:space:]]*}
      fi
      [[ $val == /?* ]] && CLIPHIST_DB_PATH=$val
    done < "$env_file"
  fi
  return 0
}
_dusky_clipboard_env
autoload -Uz add-zsh-hook
add-zsh-hook precmd _dusky_clipboard_env

# Configure PATH - enabled for npm global bins (fixes gemini-cli)
# Deduped PATH - ensures npm global bins without duplication (Hyprland also sets PATH via systemd)
if [[ ":$PATH:" != *":$HOME/.local/bin:"* ]]; then
  export PATH="$HOME/.local/bin:$PATH"
fi

# -----------------------------------------------------------------------------
# [2] HISTORY CONFIGURATION
# -----------------------------------------------------------------------------
HISTSIZE=50000
SAVEHIST=25000
HISTFILE="$HOME/.zsh_history"

setopt SHARE_HISTORY           # Share history between all concurrent shell sessions.
setopt HIST_EXPIRE_DUPS_FIRST  # When trimming history, delete duplicates first.
setopt HIST_IGNORE_ALL_DUPS    # Delete old recorded entry if new entry is a duplicate.
setopt HIST_IGNORE_SPACE       # Ignore commands starting with space.
setopt HIST_VERIFY             # Expand history (!!) into the buffer, don't run immediately.
setopt HIST_FCNTL_LOCK         # Better locking for concurrent shells sharing history

# -----------------------------------------------------------------------------
# [4] KEYBINDINGS & SHELL OPTIONS
# -----------------------------------------------------------------------------

# --- General Options ---
setopt INTERACTIVE_COMMENTS # Allow comments (#) in an interactive shell.
setopt GLOB_DOTS            # Include dotfiles (e.g., .config) in globbing results.
setopt NO_CASE_GLOB         # Perform case-insensitive globbing.
setopt AUTO_PUSHD           # Automatically push directories onto the directory stack.
setopt PUSHD_IGNORE_DUPS    # Don't push duplicate directories onto the stack.

# --- Vi Mode Keybindings ---
bindkey -v
KEYTIMEOUT=1 # 10ms transition delay (instant mode switching)

# --- Neovim Integration ---
# Press 'v' in normal mode to edit the current command string in Neovim
autoload -Uz edit-command-line
zle -N edit-command-line
bindkey -M vicmd v edit-command-line

# --- History Search with Up/Down Arrows ---
autoload -U history-search-end
zle -N history-beginning-search-backward-end history-search-end
zle -N history-beginning-search-forward-end history-search-end

# Bind Arrow Keys across both vi insert and command modes
for keymap in viins vicmd; do
  bindkey -M "$keymap" "${terminfo[kcuu1]:-^[[A}" history-beginning-search-backward-end
  bindkey -M "$keymap" "^[[A" history-beginning-search-backward-end
  bindkey -M "$keymap" "${terminfo[kcud1]:-^[[B}" history-beginning-search-forward-end
  bindkey -M "$keymap" "^[[B" history-beginning-search-forward-end
done

# -----------------------------------------------------------------------------
# [5] ALIASES & FUNCTIONS (Main Core)
# -----------------------------------------------------------------------------
# Core Safety
alias cp='cp -iv'
alias mv='mv -iv'
alias rm='rm -I'
alias ln='ln -v'

# Filesystem & IO
alias df='df -hT'
alias disk_usage='sudo btrfs filesystem usage /'
alias ncdu='gdu'
alias unlock="$HOME/user_scripts/drives/drive_manager/drive_manager.py unlock"
alias lock="$HOME/user_scripts/drives/drive_manager/drive_manager.py lock"
alias drive_status="$HOME/user_scripts/drives/drive_manager/drive_manager.py status"
alias io_drives="$HOME/user_scripts/drives/dusky_disk_monitor_io.py"

# Searching & Differencing
alias diff='delta --side-by-side'
alias grep='grep --color=auto'
alias dusky_replace='python3 ~/user_scripts/tools/sed/dusky_replace.py'

# System & Development Scripts
alias tui='python3 ~/user_scripts/dusky_tui/python/main/main.py'
alias sendlogs="$HOME/user_scripts/arch_setup_scripts/send_logs.sh --auto"
alias update_dusky="$HOME/user_scripts/update_dusky/python/update_dusky_supervisor.py"
alias sysup="$HOME/user_scripts/update_dusky/sysup/sysup.sh"  # packages + Dusky, optional AI agent (see sysup/README.md)
alias dusky_force_sync_github="$HOME/user_scripts/update_dusky/dusky_force_sync_github.sh"
alias darkmode="$HOME/user_scripts/theme_matugen/theme_ctl.sh set --mode dark"
alias lightmode="$HOME/user_scripts/theme_matugen/theme_ctl.sh set --mode light"
alias run_sysbench="$HOME/user_scripts/performance/sysbench_benchmark.py"

# mpv + yt-dlp livestream playback (vid URL, vid --help, etc.)
_vid() {
    python3 "$HOME/user_scripts/tools/yt_dlp_downloader/live_stream_mpv/mpv_yt_dlp_playback_livestream.py" "$@"
}
alias vid='noglob _vid'

# Memory Optimization
alias mem_optimize='sudo systemctl start dusky_pro_active_zram_swap.service'

# Networking
alias iphone_vnc="$HOME/user_scripts/networking/iphone_vnc.sh"
alias wifi_security="$HOME/user_scripts/networking/airmon_ng.sh"

# Eza Integration (Replaces standard ls)
if command -v eza >/dev/null; then
    alias ls='eza --icons --group-directories-first'
    alias ll='eza --icons --group-directories-first -l --git'
    alias la='eza --icons --group-directories-first -la --git'
    alias lt='eza --icons --group-directories-first --tree --level=2'
else
    alias ls='ls --color=auto'
    alias ll='ls -lh'
    alias la='ls -A'
fi

# Yazi Wrapper (Changes directory upon exiting Yazi)
function y() {
    local tmp="$(mktemp -t "yazi-cwd.XXXXXX")" cwd
    yazi "$@" --cwd-file="$tmp"
    if cwd="$(cat -- "$tmp")" && [ -n "$cwd" ] && [ "$cwd" != "$PWD" ] && [ -d "$cwd" ]; then
        builtin cd -- "$cwd"
    fi
    rm -f -- "$tmp"
}

# Sudo Wrapper (Automatically routes 'sudo nvim' to 'sudoedit')
sudo() {
    if [[ "$1" == "nvim" ]]; then
        shift
        if [[ $# -eq 0 ]]; then
            echo "Error: sudoedit requires a filename."
            return 1
        fi
        command sudoedit "$@"
    else
        command sudo "$@"
    fi
}

# Utility Function: Make directory and immediately CD into it
mkcd() {
  mkdir -p -- "$1" && cd -- "$1"
}

# -----------------------------------------------------------------------------
# [6] EXTERNAL MODULES (Modular Sourcing)
# -----------------------------------------------------------------------------
# Array-based sourcing loop. 
# To add a new module, simply place the file in ~/.config/zshrc/ and add its name to this list.
() {
  local conf_dir="${XDG_CONFIG_HOME:-$HOME/.config}/zshrc"
  local -a my_modules=(
      batstat git kvm lmstudio logs logs_old mon_info
      pkg pkg_search res_mon vfio waydroid win11 wthr cmd_atlas
      sshfile scripts neovim_delta core gemini stt_dusky session
      ai_bridge
  )
  local mod
  for mod in "${my_modules[@]}"; do
      [[ -f "$conf_dir/$mod" ]] && source "$conf_dir/$mod"
  done
}

# -----------------------------------------------------------------------------
# [7] PROMPT & TOOL INITIALIZATION
# -----------------------------------------------------------------------------
# Self-Healing Caches: Checks if binaries were updated and regenerates config.

() {
  local cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/zsh"
  local config_dir="${XDG_CONFIG_HOME:-$HOME/.config}"
  [[ -d "$cache_dir" ]] || mkdir -p "$cache_dir"

  # --- Starship Prompt ---
  local starship_cache="$cache_dir/starship-init.zsh"
  local starship_bin="$(command -v starship)"
  local starship_cfg="$config_dir/starship.toml"
  local tmp_file
  if [[ -n "$starship_bin" ]]; then
    if [[ ! -f "$starship_cache" || "$starship_bin" -nt "$starship_cache" || "$starship_cfg" -nt "$starship_cache" ]]; then
      tmp_file="$starship_cache.$$.$RANDOM"
      if "$starship_bin" init zsh --print-full-init >! "$tmp_file"; then
        command mv -f -- "$tmp_file" "$starship_cache"
      else
        command rm -f -- "$tmp_file"
      fi
    fi
    [[ -f "$starship_cache" ]] && source "$starship_cache"
  fi

  # --- Fuzzy Finder (fzf 0.75.x) ---
  local fzf_cache="$cache_dir/fzf-init.zsh"
  local fzf_bin="$(command -v fzf)"
  if [[ -n "$fzf_bin" ]]; then
    if [[ ! -f "$fzf_cache" || "$fzf_bin" -nt "$fzf_cache" ]]; then
      tmp_file="$fzf_cache.$$.$RANDOM"
      if "$fzf_bin" --zsh >! "$tmp_file"; then
        command mv -f -- "$tmp_file" "$fzf_cache"
      else
        command rm -f -- "$tmp_file"
      fi
    fi
    [[ -f "$fzf_cache" ]] && source "$fzf_cache"
  fi
}

# --- Matugen Dynamic FZF Color Integration ---
_dusky_load_matugen_fzf() {
  emulate -L zsh
  local theme_file="${XDG_CONFIG_HOME:-$HOME/.config}/matugen/generated/dusky_tui.json"
  local bg="#1d100a" fg="#f8ddd2" accent="#ffb694" error="#ffb4ab" warning="#efbc94" success="#f0be79" muted="#55433b"
  if [[ -f "$theme_file" && -r "$theme_file" ]]; then
    local rest MATCH MBEGIN MEND
    local -a match mbegin mend
    local -A theme=()
    local pat='"((bg|fg|accent|error|warning|success|muted))"[[:space:]]*:[[:space:]]*"(#[0-9A-Fa-f]{6})"'
    IFS= read -r -d '' rest < "$theme_file" || :
    while [[ $rest =~ $pat ]]; do
      theme[$match[1]]=$match[3]
      rest=${rest[MEND+1,-1]}
    done
    bg="${theme[bg]:-$bg}"
    fg="${theme[fg]:-$fg}"
    accent="${theme[accent]:-$accent}"
    error="${theme[error]:-$error}"
    warning="${theme[warning]:-$warning}"
    success="${theme[success]:-$success}"
    muted="${theme[muted]:-$muted}"
  fi
  export DUSKY_FZF_COLORS="bg+:${muted},bg:${bg},spinner:${accent},fg:${fg},fg+:${fg},header:${accent},info:${warning},pointer:${success},marker:${success},prompt:${accent},hl:${error},hl+:${error},border:${muted},label:${accent}"
  export FZF_DEFAULT_OPTS="--color=$DUSKY_FZF_COLORS --pointer='❯ ' --marker='✔ ' --info=inline-right"
}
_dusky_load_matugen_fzf

# --- Zoxide: load after its fzf theme is available ---
[[ -f "${XDG_CONFIG_HOME:-$HOME/.config}/zshrc/zoxide" ]] && source "${XDG_CONFIG_HOME:-$HOME/.config}/zshrc/zoxide"

# -----------------------------------------------------------------------------
# [8] PLUGINS (Execution Order Critical)
# -----------------------------------------------------------------------------
# Autosuggestions MUST be sourced before Syntax Highlighting.

# --- Zsh Autosuggestions ---
if [[ -f /usr/share/zsh/plugins/zsh-autosuggestions/zsh-autosuggestions.zsh ]]; then
    ZSH_AUTOSUGGEST_HIGHLIGHT_STYLE='fg=60' # Dimmed grey matching
    source /usr/share/zsh/plugins/zsh-autosuggestions/zsh-autosuggestions.zsh
fi

# --- Zsh Syntax Highlighting ---
# This MUST be the absolute last thing sourced in the file.
if [[ -f /usr/share/zsh/plugins/zsh-syntax-highlighting/zsh-syntax-highlighting.zsh ]]; then
  source /usr/share/zsh/plugins/zsh-syntax-highlighting/zsh-syntax-highlighting.zsh
fi

# -----------------------------------------------------------------------------
# [9] TTY AUTO-LOGIN (Hyprland)
# -----------------------------------------------------------------------------
# Native variable check avoids expensive $(tty) subshells
if [[ -z "$WAYLAND_DISPLAY" && "$TTY" == "/dev/tty1" ]]; then
  # Preserve startup diagnostics in the journal instead of painting tty1.
  exec systemd-cat --identifier=hyprland-session --stderr-priority=err start-hyprland
fi


# -----------------------------------------------------------------------------
# [10] USER CUSTOMIZATIONS
# -----------------------------------------------------------------------------
# Put your personal aliases, functions, and exports into ~/.zshrc.local
# This file is not tracked by Dusky and will not be overwritten on update.
if [[ -f "$HOME/.zshrc.local" ]]; then
  source "$HOME/.zshrc.local"
fi

() {
  local custom_dir="${XDG_CONFIG_HOME:-$HOME/.config}/zshrc/custom"
  local user_mod
  if [[ -d "$custom_dir" ]]; then
    for user_mod in "$custom_dir"/*.zsh(N); do
      [[ -r "$user_mod" ]] && source "$user_mod"
    done
  fi
}

# =============================================================================
# End of ~/.zshrc
# =============================================================================
