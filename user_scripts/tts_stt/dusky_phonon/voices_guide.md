# Dusky Phonon Voices Guide

Dusky Phonon uses [Gradium Phonon](https://huggingface.co/gradium/phonon-31m-en) (`ptts` / `xn-ptts`, mono 24 kHz, 80 ms frame streaming) configured strictly for English (`lang="en"`).

Every Phonon voice is a precomputed `.safetensors` speaker latent embedding (~256 KB, format `ba7a5a45@300`, tensor `speaker_wavs` with shape `1x512x125` in `float32`) from [`gradium/phonon-voices`](https://huggingface.co/gradium/phonon-voices) (Apache 2.0). All voices work interchangeably across both `gradium/phonon-31m-en` (Apache 2.0, default) and `gradium/phonon-40m-en` (CC BY-NC 4.0, optional gated checkpoint).

Voice names are matched case-insensitively (`Zoey` and `zoey` are equivalent).

---

## American English (`en-us`) — Cached Locally by Default

`phonon_installer.sh` pre-caches all 12 US English voices (~3.1 MB total) into `$HOME/contained_apps/uv/dusky_phonon/models/voices/` so switching voices works completely offline.

### Female

| Name | Role | Voice ID | File |
| ---- | ---- | -------- | ---- |
| **Zoey** | **Dusky Phonon Default** | `NbpkqMVS3CJeq2j8` | `voices/NbpkqMVS3CJeq2j8.safetensors` |
| Juniper | Catalog US Female | `NIWIOv5vTi5eRMj8` | `voices/NIWIOv5vTi5eRMj8.safetensors` |
| Everly | Catalog US Female | `vjFyp2BcCyTlUmYb` | `voices/vjFyp2BcCyTlUmYb.safetensors` |
| Harper | Catalog US Female | `4SZHfMpw-p46Ywgs` | `voices/4SZHfMpw-p46Ywgs.safetensors` |
| Hadley | Catalog US Female | `bXwrkHhURL1VFJdG` | `voices/bXwrkHhURL1VFJdG.safetensors` |
| Delia | Catalog US Female | `nGzMHMPAWGaJFHOo` | `voices/nGzMHMPAWGaJFHOo.safetensors` |

### Male

| Name | Role | Voice ID | File |
| ---- | ---- | -------- | ---- |
| **Easton** | Recommended US Male | `LMDIYE0Oa377Qh6Z` | `voices/LMDIYE0Oa377Qh6Z.safetensors` |
| Micah | Catalog US Male | `40QrMVgAxFiUnP9f` | `voices/40QrMVgAxFiUnP9f.safetensors` |
| Trevor | Catalog US Male | `0zLApsZfVLLNaEGl` | `voices/0zLApsZfVLLNaEGl.safetensors` |
| Russell | Catalog US Male | `_6Aslh2DxfmnRLmP` | `voices/_6Aslh2DxfmnRLmP.safetensors` |
| Preston | Catalog US Male | `qIxlZ7Ei8KvWlyQH` | `voices/qIxlZ7Ei8KvWlyQH.safetensors` |
| Miles | Catalog US Male | `d9XCyhjo4JhkHF1d` | `voices/d9XCyhjo4JhkHF1d.safetensors` |

### Built-In Checkpoint Voice

| Name | Description | File |
| ---- | ----------- | ---- |
| `default` | Bundled inside each Phonon checkpoint | `default-voice.safetensors` |

---

## Optional English Voices (UK & Character Catalog)

Re-running `phonon_installer.sh --all-en-voices` caches the remaining 25 English voices (~6.4 MB additional) from `gradium/phonon-voices` into the local offline catalog:

* **British English (`en-gb`, Female — 7):** `Bryony`, `Elodie-Rose`, `Freya`, `Imogen`, `Lottie`, `Maeve`, `Pippa`
* **British English (`en-gb`, Male — 6):** `Alfie`, `Edwin`, `Hugh`, `Spencer`, `Teddy`, `Toby`
* **English Character Voices (Voice Design — 12):** `Azgorath`, `Captain Silas Blackwater`, `Fairy Godmother`, `Fennick the Young Elf`, `Grub the Ogre`, `Master Aldric`, `Morwenna of the Deep`, `Old Mortlake`, `Sir Bramwell`, `The Snow Queen`, `The Thing Under the Stairs`, `Vyrmathrax the Ancient`

Run `dusky_phonon --voices` at any time to list every voice currently available in your local catalog and custom voices folder.

---

## Custom `.safetensors` Voices

Phonon ships a decoder-only Mimi audio codec and does not perform on-device audio-to-latent cloning. Custom cloned or designed voices can be exported as `.safetensors` files (format `ba7a5a45@300`) from Gradium Studio or upstream `xn-ptts` scripts (`scripts/clone-voice.py` / `scripts/download-voice.py`).

Three ways to use a custom `.safetensors` voice in Dusky Phonon:

1. **Auto-registered directory (recommended):** Drop `my_voice.safetensors` into `$HOME/contained_apps/uv/dusky_phonon/models/custom_voices/` and select it by filename stem (`--voice my_voice`). New or updated files are discovered automatically on the next request (run `dusky_phonon --reload` only after removing a previously loaded custom voice).
2. **Configured default file:** Set `custom_file = "/path/to/my_voice.safetensors"` under `[voice]` in `${XDG_CONFIG_HOME:-$HOME/.config}/dusky_phonon/config.toml`.
3. **One-off CLI override:** Pass the path directly to `--voice`:
   ```sh
   dusky_phonon --voice "$HOME/voices/my_voice.safetensors" --text "Testing a custom voice."
   ```

## Speaking Rate & Loudness Guidance

Dusky Phonon exposes two independent speed controls:

- **Neural pacing (`[voice] duration_delta`, CLI `--duration-delta`):** Adjusts Phonon's flow-matching speech pacing directly (`-0.50` to `+0.50`, default `0.0`).
  - **Negative values speak faster** (e.g., `-0.20` is brisk and clear).
  - **Positive values speak slower** (e.g., `+0.20` is deliberate and measured).
  - Keep values moderate (`-0.30` to `+0.30`); extreme values can reduce prosody stability.
- **Pitch-preserving playback tempo (`[playback] mpv_speed`, CLI `--speed`):** Applies `mpv` `scaletempo2` (`0.50` to `2.00`, default `1.0`). Ideal for speed-reading (`1.15`–`1.40`) without stressing the neural duration model.
- **Output loudness (`[voice] gain_db`):** Phonon outputs slightly lower RMS loudness than some engines. Increase `gain_db` (e.g., `+2.0` to `+4.0` dB) in `config.toml`; Dusky Phonon applies a smooth `-1 dBFS` peak limiter automatically to prevent clipping.

### Quick Examples

```bash
# Speak with the default Zoey voice
dusky_phonon --text "Hello from Dusky Phonon."

# Switch to Easton with slightly brisker neural pacing
dusky_phonon --voice Easton --duration-delta -0.15 --text "Reading with Easton."

# Speed-read an EPUB using pitch-preserving mpv tempo
dusky_phonon --voice Zoey --speed 1.25 --file book.epub

# List all locally cached and custom voices
dusky_phonon --voices
```
