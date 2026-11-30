#!/usr/bin/env python3
"""
===============================================================================
DUSKY TUI: DUSKY PHONON TTS CONFIGURATION SCHEMA
===============================================================================
Target: ~/.config/dusky_phonon/config.toml
Engine: phonon (PhononEngine in dusky_tui -> Dusky Phonon Neural TTS Engine)
===============================================================================
Features:
- English voice catalog from gradium/phonon-voices (default: Zoey) + custom
  .safetensors speaker embeddings
- Independent controls for Phonon neural pacing (duration_delta), pitch-
  preserving mpv tempo (mpv_speed), and -1 dBFS peak-limited gain (gain_db)
- Model selector (31m-en Apache 2.0 / 40m-en CC BY-NC 4.0), q8 quantization,
  CPU/CUDA device selection, and idle power management (0 W dGPU D3cold)
- Direct trigger.sh action hooks for voice testing, hot-reloading, restart,
  stop, and diagnostics
- Zero hardcoded usernames (portable across all Linux accounts and ISOs)
===============================================================================
"""

import os
import shlex
import subprocess
import sys
from pathlib import Path

_DUSKY_TUI_ROOT = Path(
    os.environ.get("DUSKY_TUI_ROOT") or Path.home() / "user_scripts" / "dusky_tui"
).expanduser()
if str(_DUSKY_TUI_ROOT) not in sys.path:
    sys.path.insert(0, str(_DUSKY_TUI_ROOT))

from python.frontend.core_types import ConfigItem

# =============================================================================
# 1. CORE APPLICATION ROUTING & METADATA
# =============================================================================
ENGINE_TYPE = "phonon"
_ENV_CFG = os.environ.get("DUSKY_PHONON_CONFIG")
_XDG_CFG = os.environ.get("XDG_CONFIG_HOME")
TARGET_FILE = str(
    Path(os.path.expandvars(_ENV_CFG)).expanduser()
    if _ENV_CFG
    else Path(os.path.expandvars(_XDG_CFG)).expanduser() / "dusky_phonon" / "config.toml"
    if _XDG_CFG
    else Path.home() / ".config" / "dusky_phonon" / "config.toml"
)
APP_TITLE = "Dusky Phonon TTS"

DEFAULT_MODE = "auto"
THEME_FILE = "~/.config/matugen/generated/dusky_tui.json"
ENABLE_USER_PRESETS = True
USER_PRESETS_TAB = "Presets"

_TRIGGER_CMD = shlex.quote(str(Path(__file__).resolve().with_name("trigger.sh")))

# =============================================================================
# 2. PHONON ENGLISH VOICE CATALOG (gradium/phonon-voices + checkpoint default)
# =============================================================================
VOICE_OPTIONS = [
    # American English — Cached locally by default (12 US voices)
    "Zoey", "Juniper", "Everly", "Harper", "Hadley", "Delia",
    "Easton", "Micah", "Trevor", "Russell", "Preston", "Miles",
    # Checkpoint built-in voice
    "default",
    # British English — Optional (--all-en-voices)
    "Bryony", "Elodie-Rose", "Freya", "Imogen", "Lottie", "Maeve", "Pippa",
    "Alfie", "Edwin", "Hugh", "Spencer", "Teddy", "Toby",
    # English Character Voices — Optional (--all-en-voices)
    "Azgorath", "Captain Silas Blackwater", "Fairy Godmother", "Fennick the Young Elf",
    "Grub the Ogre", "Master Aldric", "Morwenna of the Deep", "Old Mortlake",
    "Sir Bramwell", "The Snow Queen", "The Thing Under the Stairs", "Vyrmathrax the Ancient",
]

VOICE_HINTS = [
    # American English (12)
    "US English Female (Dusky Phonon Default — Clear, Warm & Natural)",
    "US English Female (Crisp & Articulate Narrator)",
    "US English Female (Smooth Conversational Tone)",
    "US English Female (Bright & Expressive)",
    "US English Female (Calm & Measured)",
    "US English Female (Friendly Everyday Tone)",
    "US English Male (Recommended US Male — Warm & Steady)",
    "US English Male (Clear Modern Narrator)",
    "US English Male (Direct & Grounded)",
    "US English Male (Deep Broadcast Tone)",
    "US English Male (Polished Documentary Style)",
    "US English Male (Relaxed Conversational Male)",
    # Checkpoint built-in
    "Built-in checkpoint default voice (default-voice.safetensors)",
    # British English (13)
    "UK English Female (Requires --all-en-voices cache)",
    "UK English Female (Requires --all-en-voices cache)",
    "UK English Female (Requires --all-en-voices cache)",
    "UK English Female (Requires --all-en-voices cache)",
    "UK English Female (Requires --all-en-voices cache)",
    "UK English Female (Requires --all-en-voices cache)",
    "UK English Female (Requires --all-en-voices cache)",
    "UK English Male (Requires --all-en-voices cache)",
    "UK English Male (Requires --all-en-voices cache)",
    "UK English Male (Requires --all-en-voices cache)",
    "UK English Male (Requires --all-en-voices cache)",
    "UK English Male (Requires --all-en-voices cache)",
    "UK English Male (Requires --all-en-voices cache)",
    # English Character Voices (12)
    "Character Voice — Fantasy Antagonist (Requires --all-en-voices cache)",
    "Character Voice — Pirate Captain (Requires --all-en-voices cache)",
    "Character Voice — Storybook Narrator (Requires --all-en-voices cache)",
    "Character Voice — Young Elf (Requires --all-en-voices cache)",
    "Character Voice — Ogre (Requires --all-en-voices cache)",
    "Character Voice — Elder Wizard (Requires --all-en-voices cache)",
    "Character Voice — Deep-Sea Mystic (Requires --all-en-voices cache)",
    "Character Voice — Grizzled Caretaker (Requires --all-en-voices cache)",
    "Character Voice — Noble Knight (Requires --all-en-voices cache)",
    "Character Voice — Snow Queen (Requires --all-en-voices cache)",
    "Character Voice — Horror Whisper (Requires --all-en-voices cache)",
    "Character Voice — Ancient Dragon (Requires --all-en-voices cache)",
]

# =============================================================================
# 3. TABS DEFINITION
# =============================================================================
TABS = [
    "Voices",
    "Speed & Timing",
    "Playback & Audio",
    "Engine & Power",
    "Text Processing",
    "Presets",
]

# =============================================================================
# 4. SCHEMA DEFINITION
# =============================================================================
SCHEMA = {
    # -------------------------------------------------------------------------
    # TAB 0: VOICES & CUSTOM EMBEDDINGS
    # -------------------------------------------------------------------------
    0: [
        ConfigItem(
            label="Voice Name",
            key="name",
            scope="voice",
            type_="picker",
            default="Zoey",
            options=VOICE_OPTIONS,
            hints=VOICE_HINTS,
            group="English Voice Catalog",
            extended_help="**Active Phonon Voice**\n\nSelects an English speaker from the local `gradium/phonon-voices` catalog (`Zoey` is the default). All 12 US English voices are cached offline by `phonon_installer.sh`; UK and Character voices require `--all-en-voices`.",
        ),
        ConfigItem(
            label="Custom Voice File (.safetensors)",
            key="custom_file",
            scope="voice",
            type_="string",
            default="",
            group="Custom Speaker Embedding",
            extended_help="**Custom `.safetensors` Voice Override**\n\nOptional path to a custom Phonon speaker embedding (format `ba7a5a45@300`) exported from Gradium Studio. When non-empty, overrides `Voice Name` via `tts.add_voice()`. Leave blank to use `Voice Name`.",
        ),
        ConfigItem(
            label="Reload Daemon Config",
            key="action_reload_voice",
            scope="voice",
            type_="action",
            default=f"{_TRIGGER_CMD} --reload",
            group="Actions & Audio Test",
            extended_help="**Hot-Reload Configuration**\n\nApplies `config.toml` changes immediately over Unix socket IPC without unloading the warm Phonon worker for voice, speed, text, or playback tweaks.",
        ),
        ConfigItem(
            label="Test Voice (Speak Sample)",
            key="action_test_voice",
            scope="voice",
            type_="action",
            default=f'{_TRIGGER_CMD} --reload >/dev/null 2>&1; {_TRIGGER_CMD} --text "Hello! This is Dusky Phonon neural speech synthesis."',
            group="Actions & Audio Test",
            extended_help="**Voice Preview**\n\nReloads `config.toml` and synthesizes a short sample through the running daemon to audition the current voice, pacing, and loudness.",
        ),
        ConfigItem(
            label="List Local Voices",
            key="action_list_voices",
            scope="voice",
            type_="action",
            default=f"{_TRIGGER_CMD} --voices",
            group="Actions & Audio Test",
            extended_help="**Inspect Installed Voices**\n\nLists every built-in, cached catalog, and custom `.safetensors` voice currently available offline.",
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 1: SPEED, PACING & LOUDNESS
    # -------------------------------------------------------------------------
    1: [
        ConfigItem(
            label="Neural Rate (duration_delta)",
            key="duration_delta",
            scope="voice",
            type_="float",
            default=0.00,
            min_val=-0.50,
            max_val=0.50,
            step=0.05,
            group="Speed Controls",
            extended_help="**Phonon Neural Speaking Rate**\n\nPassed to `tts.stream(..., conditions={'duration_delta': X})`.\n- **Negative values speak faster** (e.g., `-0.20`)\n- **Positive values speak slower** (e.g., `+0.20`)\n- `0.00` is natural default pacing. Keep within `-0.30 .. +0.30` for best prosody.",
        ),
        ConfigItem(
            label="MPV Playback Speed (Tempo)",
            key="mpv_speed",
            scope="playback",
            type_="float",
            default=1.00,
            min_val=0.50,
            max_val=2.00,
            step=0.05,
            group="Speed Controls",
            extended_help="**Pitch-Preserving MPV Tempo**\n\nReal-time `scaletempo2` speed multiplier (`0.50x` to `2.00x`). Ideal for brisk listening (`1.15x`–`1.40x`) without stressing the neural duration model.",
        ),
        ConfigItem(
            label="Output Gain (dB, -1 dBFS Limited)",
            key="gain_db",
            scope="voice",
            type_="float",
            default=0.0,
            min_val=-12.0,
            max_val=12.0,
            step=0.5,
            group="Loudness",
            extended_help="**Soft-Knee Peak-Limited Gain**\n\nAdjusts output loudness (`-12.0` to `+12.0 dB`). Automatically routed through a smooth `-1 dBFS` `tanh` limiter so boosts like `+2.0` to `+4.0 dB` never clip.",
        ),
        ConfigItem(
            label="Sentence Pause (ms)",
            key="sentence_pause_ms",
            scope="text",
            type_="int",
            default=140,
            min_val=0,
            max_val=1000,
            step=20,
            group="Pause Durations",
            extended_help="**Sentence Cadence**\n\nMilliseconds of silence inserted between synthesized segments within a paragraph (with a 3 ms cosine anti-pop fade).",
        ),
        ConfigItem(
            label="Paragraph Pause (ms)",
            key="paragraph_pause_ms",
            scope="text",
            type_="int",
            default=380,
            min_val=0,
            max_val=2000,
            step=50,
            group="Pause Durations",
            extended_help="**Paragraph Cadence**\n\nMilliseconds of silence inserted between paragraphs.",
        ),
        ConfigItem(
            label="Trim Leading Silence",
            key="trim_silence",
            scope="text",
            type_="bool",
            default=True,
            group="Pause Durations",
            extended_help="**Zero-Latency Leading Silence Gate**\n\nDrops initial silent 80 ms frames (below `-50 dBFS`) at the start of each segment without trimming mid-speech pauses.",
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 2: PLAYBACK, STREAMING & ARCHIVING
    # -------------------------------------------------------------------------
    2: [
        ConfigItem(
            label="Audio Volume",
            key="volume",
            scope="playback",
            type_="int",
            default=100,
            min_val=0,
            max_val=200,
            step=5,
            group="Playback Controls",
            extended_help="**MPV Output Volume**\n\nAudio playback volume percentage (`0%` to `200%`).",
        ),
        ConfigItem(
            label="Show MPV Window",
            key="window",
            scope="playback",
            type_="bool",
            default=True,
            group="Playback Controls",
            extended_help="**Floating Wayland Mini-Player**\n\nDisplays a compact Wayland `mpv` window (`Space` = pause, `q` = stop). Disable for headless audio playback.",
        ),
        ConfigItem(
            label="User MPV Config",
            key="use_user_mpv_config",
            scope="playback",
            type_="bool",
            default=True,
            group="Playback Controls",
            extended_help="**Load `~/.config/mpv/`**\n\nEnabled by default so your `~/.config/mpv/` audio settings apply. Disable (`--no-config`) for fast isolated TTS playback without video shaders, scripts, or socket collisions.",
        ),
        ConfigItem(
            label="Window Geometry",
            key="window_geometry",
            scope="playback",
            type_="cycle",
            default="420x96",
            options=["420x96", "360x80", "500x120", "300x60"],
            group="Playback Controls",
            extended_help="**Mini-Player Dimensions**\n\nWidth x Height pixel geometry for the floating Wayland `mpv` window.",
        ),
        ConfigItem(
            label="MPV Audio Buffer (s)",
            key="audio_buffer_s",
            scope="playback",
            type_="float",
            default=0.15,
            min_val=0.02,
            max_val=2.00,
            step=0.05,
            group="Streaming Buffers",
            extended_help="**PipeWire Output Buffer**\n\nPassed to `mpv --audio-buffer`. `0.15 s` minimizes start latency while retaining ~2 full 80 ms Phonon frames of jitter margin.",
        ),
        ConfigItem(
            label="Prefetch Chunks (80 ms each)",
            key="prefetch_chunks",
            scope="playback",
            type_="int",
            default=32,
            min_val=4,
            max_val=128,
            step=4,
            group="Streaming Buffers",
            extended_help="**Bounded Producer Queue**\n\nNumber of 80 ms PCM chunks buffered ahead of `mpv` (`32` chunks ≈ `2.56 s`, ~123 KiB `s16le`).",
        ),
        ConfigItem(
            label="Archive Audio to WAV",
            key="enabled",
            scope="archive",
            type_="bool",
            default=True,
            group="Audio Archiving",
            extended_help="**Coalesced WAV Archiver**\n\nSaves completed utterances as mono 24 kHz WAV files under `/mnt/zram1/dusky_phonon` (falling back to `~/.cache/dusky_phonon/audio` if ZRAM1 is unavailable) using 64 KiB off-loop writes.",
        ),
        ConfigItem(
            label="Archive Bit Depth",
            key="bit_depth",
            scope="archive",
            type_="cycle",
            default=16,
            options=[16, 24],
            group="Audio Archiving",
            extended_help="**PCM Wire & Archive Bit Depth**\n\n`16`-bit (`s16le`, half the pipe bandwidth) or `24`-bit (`s24le`).",
        ),
        ConfigItem(
            label="Max Archive Files",
            key="max_files",
            scope="archive",
            type_="int",
            default=32,
            min_val=0,
            max_val=256,
            step=8,
            group="Audio Archiving",
            extended_help="**Rolling Archive Retention**\n\nMaximum WAV files retained before older recordings are pruned.",
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 3: ENGINE, HARDWARE & POWER MANAGEMENT
    # -------------------------------------------------------------------------
    3: [
        ConfigItem(
            label="Phonon Model",
            key="model",
            scope="engine",
            type_="cycle",
            default="31m-en",
            options=["31m-en", "40m-en"],
            group="Model & Quantization",
            extended_help="**Gradium Phonon Checkpoint**\n\n- `31m-en`: `gradium/phonon-31m-en` (64.5 MB `q8`, Apache 2.0, zero-auth default)\n- `40m-en`: `gradium/phonon-40m-en` (74.6 MB `q8`, gated CC BY-NC 4.0 — install via `phonon_installer.sh --model 40m-en`)",
        ),
        ConfigItem(
            label="Quantization",
            key="quant",
            scope="engine",
            type_="cycle",
            default="q8",
            options=["q8", "f32", "auto"],
            group="Model & Quantization",
            extended_help="**Weight Precision**\n\n- `q8`: `model.q8.gguf` (default on both CPU and CUDA in `ptts >= 0.7.0`)\n- `f32`: unquantized `model.safetensors`\n- `auto`: prefers `q8`, warns explicitly if falling back to `f32`",
        ),
        ConfigItem(
            label="Sampling Temperature",
            key="temperature",
            scope="engine",
            type_="float",
            default=0.30,
            min_val=0.00,
            max_val=2.00,
            step=0.05,
            group="Model & Quantization",
            extended_help="**Flow-Matching Temperature**\n\nDefault `0.30`. Lower values are steadier; higher values add vocal variation.",
        ),
        ConfigItem(
            label="Compute Device",
            key="device",
            scope="engine",
            type_="cycle",
            default="cpu",
            options=["cpu", "cuda", "auto"],
            group="Hardware Backend",
            extended_help="**Execution Device**\n\n- `cpu`: Recommended default (~8–20x RTF, ~120 MiB RAM, 0 W laptop dGPU D3cold)\n- `cuda`: NVIDIA GPU acceleration (requires CUDA-built `ptts` via `phonon_installer.sh --hw nvidia`)\n- `auto`: Attempts GPU, falls back to CPU unless `Require Accelerator` is enabled",
        ),
        ConfigItem(
            label="CPU Threads (RAYON_NUM_THREADS)",
            key="threads",
            scope="engine",
            type_="int",
            default=0,
            min_val=0,
            max_val=32,
            step=1,
            group="Hardware Backend",
            extended_help="**Rayon Thread Pool Size**\n\n`0` = automatic `min(4, available CPUs)` to avoid hybrid P/E-core straggler latency. Set explicitly to tune for your CPU.",
        ),
        ConfigItem(
            label="Strict Offline Mode",
            key="offline",
            scope="engine",
            type_="bool",
            default=False,
            group="Hardware Backend",
            extended_help="**Force `HF_HUB_OFFLINE=1`**\n\nRefuses any Hugging Face network requests and requires local checkpoints and voice catalogs.",
        ),
        ConfigItem(
            label="Require Accelerator",
            key="require_accelerator",
            scope="engine",
            type_="bool",
            default=False,
            group="Hardware Backend",
            extended_help="**Disable Silent CPU Fallback**\n\nWhen enabled, fails explicitly instead of falling back to CPU if `cuda` initialization or inference fails.",
        ),
        ConfigItem(
            label="Warmup on Load",
            key="warmup",
            scope="engine",
            type_="bool",
            default=False,
            group="Hardware Backend",
            extended_help="**Optional Warmup Synthesis**\n\nDisabled by default so cold starts do not pay an extra throwaway pass before first audio.",
        ),
        ConfigItem(
            label="Model Idle Unload (s)",
            key="model_idle_timeout_s",
            scope="engine",
            type_="float",
            default=30.0,
            min_val=0.0,
            max_val=300.0,
            step=5.0,
            group="Power Management & Laptop Battery",
            extended_help="**Worker Termination Timeout**\n\nTerminates `synth-worker` after this many idle seconds (`0.0` unloads immediately after synthesis), freeing all model RAM and CUDA contexts.",
        ),
        ConfigItem(
            label="Process Idle Exit (s)",
            key="process_idle_timeout_s",
            scope="daemon",
            type_="float",
            default=30.0,
            min_val=10.0,
            max_val=600.0,
            step=10.0,
            group="Power Management & Laptop Battery",
            extended_help="**Zero-Watt Standby Exit**\n\nExits the daemon process after idling so discrete laptop GPUs remain in 0 W D3cold sleep and idle memory drops to 0 MiB.",
        ),
        ConfigItem(
            label="Exit When Idle",
            key="exit_when_idle",
            scope="daemon",
            type_="bool",
            default=True,
            group="Power Management & Laptop Battery",
            extended_help="**Socket-Activated Standby**\n\nExits when idle and relies on `dusky_phonon.socket` to relaunch on demand.",
        ),
        ConfigItem(
            label="Default Queue Mode",
            key="default_mode",
            scope="daemon",
            type_="cycle",
            default="interrupt",
            options=["interrupt", "enqueue"],
            group="Daemon Controls",
            extended_help="**Utterance Conflict Handling**\n\n- `interrupt`: Cancels active speech immediately (keeps worker warm)\n- `enqueue`: Queues new speech behind active utterance",
        ),
        ConfigItem(
            label="Desktop Notifications",
            key="desktop_notifications",
            scope="daemon",
            type_="bool",
            default=True,
            group="Daemon Controls",
            extended_help="**Status Notifications**\n\nSends `notify-send` alerts when speech starts, pauses, or encounters errors.",
        ),
        ConfigItem(
            label="Reload Daemon Config",
            key="action_reload_daemon",
            scope="daemon",
            type_="action",
            default=f"{_TRIGGER_CMD} --reload",
            group="Daemon Controls",
            extended_help="**Instant Config Reload**\n\nSignals the daemon to re-read `config.toml` over Unix socket IPC (reloads worker only if `[engine]` changed).",
        ),
        ConfigItem(
            label="Restart Daemon Service",
            key="action_restart_daemon",
            scope="daemon",
            type_="action",
            default=f"{_TRIGGER_CMD} --restart",
            group="Daemon Controls",
            extended_help="**Restart Service**\n\nRestarts `dusky_phonon.service` via `systemctl --user`.",
        ),
        ConfigItem(
            label="Stop Daemon Service",
            key="action_stop_daemon",
            scope="daemon",
            type_="action",
            default=f"{_TRIGGER_CMD} --kill",
            group="Daemon Controls",
            extended_help="**Stop Daemon**\n\nStops the running daemon while keeping `dusky_phonon.socket` listening.",
        ),
        ConfigItem(
            label="Run Diagnostics (Doctor)",
            key="action_doctor",
            scope="daemon",
            type_="action",
            default=f"{_TRIGGER_CMD} --doctor",
            group="Daemon Controls",
            extended_help="**Environment Diagnostics**\n\nInspects Python, ISA flags, `ptts` build linkage, local checkpoints, voice catalog, and system tools.",
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 4: TEXT PROCESSING & SEGMENTATION
    # -------------------------------------------------------------------------
    4: [
        ConfigItem(
            label="Strip Citation Brackets",
            key="strip_citations",
            scope="text",
            type_="bool",
            default=True,
            group="Document Cleaning",
            extended_help="**Citation Filter**\n\nStrips academic citation brackets like `[12]`, `[4, 5]`, `[1-3]`, and `[^1]` before synthesis.",
        ),
        ConfigItem(
            label="Read Code Blocks",
            key="read_code_blocks",
            scope="text",
            type_="bool",
            default=False,
            group="Document Cleaning",
            extended_help="**Fenced Code Handling**\n\nWhen disabled, skips Markdown fenced code blocks (` ``` ... ``` `). Numbers, currencies, and dates are normalized natively by `ptts` (`lang=\"en\"`).",
        ),
        ConfigItem(
            label="URL Mode",
            key="url_mode",
            scope="text",
            type_="cycle",
            default="domain",
            options=["domain", "placeholder", "omit"],
            group="Document Cleaning",
            extended_help="**URL Speech Style**\n\n- `domain`: Speaks only the hostname (e.g. `github.com`)\n- `placeholder`: Speaks `link`\n- `omit`: Drops URLs and email addresses",
        ),
        ConfigItem(
            label="Emoji Mode",
            key="emoji_mode",
            scope="text",
            type_="cycle",
            default="strip",
            options=["strip", "name"],
            group="Document Cleaning",
            extended_help="**Emoji Handling**\n\n- `strip`: Silently omits emojis\n- `name`: Speaks Unicode emoji names",
        ),
        ConfigItem(
            label="Target Segment Length",
            key="target_segment_chars",
            scope="text",
            type_="int",
            default=350,
            min_val=100,
            max_val=600,
            step=50,
            group="Segmentation",
            extended_help="**Paragraph Chunk Target**\n\nTarget character length per segment. Because Phonon streams 80 ms frames immediately, larger segments (`350` chars) preserve smooth multi-sentence prosody with zero TTFA penalty.",
        ),
        ConfigItem(
            label="Max Segment Length",
            key="max_segment_chars",
            scope="text",
            type_="int",
            default=600,
            min_val=200,
            max_val=1600,
            step=50,
            group="Segmentation",
            extended_help="**Maximum Segment Cap**\n\nHard boundary for splitting unbroken text blocks cleanly at clause or space boundaries. Automatically kept `>= target_segment_chars`.",
        ),
    ],

    # -------------------------------------------------------------------------
    # TAB 5: PRESETS & PROFILES
    # -------------------------------------------------------------------------
    5: [
        ConfigItem(
            label="Default Zoey (US Female)",
            key="preset_default_zoey",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Voice Profiles",
            confirm_message="Apply Default Zoey profile (Zoey, natural 1.0x speed, 0 dB gain)?",
            preset_payload={
                "voice.name": "Zoey",
                "voice.custom_file": "",
                "voice.duration_delta": 0.00,
                "voice.gain_db": 0.0,
                "playback.mpv_speed": 1.00,
                "text.sentence_pause_ms": 140,
                "text.paragraph_pause_ms": 380,
            },
            extended_help="**Recommended Default**\n\nDusky Phonon's default American English female voice (`Zoey`) at natural pacing.",
        ),
        ConfigItem(
            label="Warm Male Narrator (Easton)",
            key="preset_easton",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Voice Profiles",
            confirm_message="Apply Warm Male Narrator profile (Easton)?",
            preset_payload={
                "voice.name": "Easton",
                "voice.custom_file": "",
                "voice.duration_delta": 0.00,
                "voice.gain_db": 1.5,
                "playback.mpv_speed": 1.00,
                "text.sentence_pause_ms": 150,
                "text.paragraph_pause_ms": 400,
            },
            extended_help="**Audiobook & Article Narration**\n\nSteady American English male voice (`Easton`) with a subtle `+1.5 dB` peak-limited loudness lift.",
        ),
        ConfigItem(
            label="Crisp Documentary (Juniper)",
            key="preset_juniper",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Voice Profiles",
            confirm_message="Apply Crisp Documentary profile (Juniper)?",
            preset_payload={
                "voice.name": "Juniper",
                "voice.custom_file": "",
                "voice.duration_delta": -0.05,
                "voice.gain_db": 1.0,
                "playback.mpv_speed": 1.00,
            },
            extended_help="**Crisp & Articulate**\n\nClear American female narrator (`Juniper`) with slightly brisker neural pacing (`-0.05`).",
        ),
        ConfigItem(
            label="Speed Reader (~1.30x)",
            key="preset_speed_reader",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Speed Profiles",
            confirm_message="Apply Speed Reader profile (duration_delta -0.15, mpv_speed 1.15x)?",
            preset_payload={
                "voice.duration_delta": -0.15,
                "playback.mpv_speed": 1.15,
                "text.sentence_pause_ms": 100,
                "text.paragraph_pause_ms": 250,
            },
            extended_help="**Rapid Documentation Reading**\n\nCombines mild neural speedup (`duration_delta = -0.15`) with pitch-preserving `mpv` tempo (`1.15x`) and tighter pauses.",
        ),
        ConfigItem(
            label="Loud & Clear (+3.0 dB Boost)",
            key="preset_loud_clear",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="Audio Profiles",
            confirm_message="Apply Loud & Clear profile (+3.0 dB peak-limited gain)?",
            preset_payload={
                "voice.gain_db": 3.0,
                "playback.volume": 100,
            },
            extended_help="**Laptop Speaker Boost**\n\nCompensates for Phonon's conservative RMS level with `+3.0 dB` gain protected by the `-1 dBFS` soft-knee limiter.",
        ),
        ConfigItem(
            label="Factory Reset All",
            key="preset_factory_reset",
            scope="DEFAULT",
            type_="preset",
            default=None,
            group="System",
            confirm_message="Reset all settings in config.toml to original defaults?",
            preset_payload={"__ALL_DEFAULTS__": True},
            extended_help="**Factory Reset**\n\nRestores every parameter in `config.toml` to Dusky Phonon defaults.",
        ),
    ],
}

# =============================================================================
# 5. DIRECT EXECUTION HANDLER
# =============================================================================
if __name__ == "__main__":
    script_path = Path(__file__).resolve()
    main_router = _DUSKY_TUI_ROOT / "python" / "main" / "main.py"

    if main_router.exists():
        sys.exit(subprocess.run([sys.executable, str(main_router), str(script_path), *sys.argv[1:]]).returncode)
    print(f"[-] Error: Main Dusky TUI router not found at {main_router}", file=sys.stderr)
    sys.exit(1)
