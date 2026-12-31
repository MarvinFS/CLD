<div align="center">

# CLD - ClaudeCli-Dictate

Version 0.10.0 | Local voice dictation for Windows 10 and 11

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](https://www.gnu.org/licenses/gpl-3.0)
[![Windows](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?logo=windows)](https://github.com/MarvinFS/CLD)
[![Vulkan](https://img.shields.io/badge/GPU-Vulkan%20%2B%20CPU-AC162C?logo=vulkan)](https://vulkan.org)

</div>

CLD types what you say into any active Windows app as you speak. Speech recognition runs locally in memory on your GPU or CPU, with no account and no cloud API.

<div align="center">

https://github.com/user-attachments/assets/581e5ec1-b7af-47f8-93b2-9f47d97e5a8f

</div>

## Quick start

1. Download and run `CLD-0.10.0-Setup.exe` from [Releases](https://github.com/MarvinFS/CLD/releases).
2. Open CLD from the Start menu and click **Download Now** to install the speech model (556 MB, verified with SHA-256).
3. Focus any app and hold **Right Alt** while you speak. Settled words type live into the window, and the final clause flushes when you pause or release the key.

## Why CLD ships one model

We benchmarked over 10 open speech models across clean speech, noisy room microphones, and silence clips. Tested candidates included `GigaAM Multilingual v2`, `Parakeet TDT 0.6B v3`, `Cohere Transcribe 2`, `Cohere 2 Nano`, `Qwen3-ASR`, `SenseVoice`, `TinyASR`, `Moonshine`, `Whisper Large v3 Turbo`, `Whisper Medium`, and `Nemotron 3.5`. CLD ships one model for every PC: **`GigaAM Multilingual v2`** (`Q5_K_M`, 556 MB) on `transcribe.cpp`, paired with **`Silero VAD v6.2`**.

![CLD Speech Model Benchmark](assets/benchmark.svg)

- `GigaAM Multilingual v2` delivered the lowest word error rate in our local A/B suite: `2.7%` WER on noisy far-field Russian (versus `12.8%` on `Whisper Large v3 Turbo` and `14.1%` on `Nemotron 3.5`), `3.9%` on clean Russian FLEURS, and `5.1%` on English FLEURS (`2.4%` on LibriSpeech test-other).
- One 556 MB GGUF runs on any Vulkan GPU (`NVIDIA`, `AMD`, `Intel`) at `23x` real-time (`174 ms` for 5 seconds of audio) and on CPU at `15x` real-time (`366 ms`, `41 ms` memory-mapped load). Keeping smaller or CPU-only fallback models lowered accuracy without saving meaningful time.
- `Silero VAD v6.2` (1.2 MB) rejects room noise and microphone hiss in under `2 ms` (`0/10` silence hallucinations while preserving `-61 dBFS` quiet speech) and commits finished live clauses on `576 ms` pauses.

### Supported languages

`GigaAM Multilingual v2` auto-detects and punctuates **21 languages**:

Armenian (`hy`), Azerbaijani (`az`), Bashkir (`ba`), Belarusian (`be`), Dutch (`nl`), English (`en`), French (`fr`), Georgian (`ka`), German (`de`), Italian (`it`), Kazakh (`kk`), Kyrgyz (`ky`), Polish (`pl`), Portuguese (`pt`), Romanian (`ro`), Russian (`ru`), Spanish (`es`), Tajik (`tg`), Tatar (`tt`), Turkmen (`tk`), and Uzbek (`uz`).

> [!IMPORTANT]
> **Ukrainian is not supported.** Upstream `GigaAM Multilingual v2` excluded Ukrainian (`uk`) from its 21-language training set, so Ukrainian speech is transcribed in Russian or Belarusian script.

## Settings

Open **Settings** from the system tray icon or the overlay gear button. CLD stores configuration in `%LOCALAPPDATA%\CLD\settings.json` and model files in `%LOCALAPPDATA%\CLD\models\`.

| Setting | Description |
|---|---|
| **Activation Key & Mode** | **Right Alt** in **Push-to-talk** mode by default. Supports `Ctrl`, `Shift`, or `Alt` modifiers and **Toggle** mode (`300 ms` debounce). |
| **Language** | `auto` (default) detects across all 21 languages, or pin a single ISO language code. |
| **Type while speaking** | Enabled by default on both Vulkan GPUs and CPUs. Freezes completed clauses on `576 ms` Silero VAD pauses, protects existing text if you click elsewhere in the same editor, and previews live words in the floating overlay. |
| **Live Typing Style** | **Stable words (no backspaces)** types settled words only so terminals and IDE autocomplete never flicker. **Instant preview (in-place)** types tentative words immediately and revises the active clause in place. |
| **Force CPU Only / GPU Device** | Selects the first Vulkan GPU automatically when available, pins a specific GPU, or runs on CPU. |
| **Output Mode** | `auto` injects UTF-16 Unicode keystrokes in paced batches and falls back to the clipboard if an elevated window blocks input. |
| **Input Device** | Select a specific microphone or follow the Windows default recording device. |

## Command line

Run `CLD.exe` (installed) or `.venv\Scripts\python.exe -m cld.cli` (from source):

| Command | Action |
|---|---|
| `cld` | Start CLD in the background with the floating overlay. |
| `cld --debug` | Run in the foreground with a live debug console. |
| `cld status` | Check whether the background daemon is running. |
| `cld stop` | Stop the running daemon cleanly. |
| `cld transcribe <in.wav> [out.txt]` | Transcribe a 16-bit WAV file headlessly. |

## Building from source

Prebuilt Windows x64 Vulkan and CPU binaries install directly from PyPI through `transcribe-cpp`, so you do not need a C++ compiler or the Vulkan SDK. See [build.md](build.md) for source setup, PyInstaller builds, and Inno Setup packaging.

## Credits and license

CLD is released under the [GNU General Public License v3.0](LICENSE). Originally forked from [claude-stt](https://github.com/jarrodwatts/claude-stt) (MIT) and rebuilt for Windows.

| Component | Author | License |
|---|---|---|
| [GigaAM Multilingual v2](https://huggingface.co/ai-sage/GigaAM-Multilingual-v2) ([GGUF](https://huggingface.co/handy-computer/gigaam-multilingual-v2-e2e-rnnt-gguf)) | SaluteDevices / Handy Computer | MIT |
| [Silero VAD v6.2](https://github.com/snakers4/silero-vad) ([GGUF](https://huggingface.co/handy-computer/silero-vad-v6.2-gguf)) | Silero Team / Handy Computer | MIT |
| [transcribe.cpp](https://github.com/handy-computer/transcribe.cpp) | Handy Computer (built on [ggml](https://github.com/ggml-org/ggml)) | MIT |
| [sounddevice](https://github.com/spatialaudio/python-sounddevice), [keyboard](https://github.com/boppreh/keyboard), [Pillow](https://github.com/python-pillow/Pillow) | Respective authors | MIT / MIT-CMU |
| [pynput](https://github.com/moses-palmer/pynput), [pystray](https://github.com/moses-palmer/pystray) | Moses Palmer | LGPL-3.0 |
| [numpy](https://github.com/numpy/numpy), [pyperclip](https://github.com/asweigart/pyperclip), [psutil](https://github.com/giampaolo/psutil) | Respective authors | BSD-3-Clause |
| [Kenney Interface & Digital SFX](https://kenney.nl/assets/interface-sounds) | Kenney.nl | CC0 |
