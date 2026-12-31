# Changelog

All notable changes to CLD are documented here, newest first.

## [0.10.0] - 2026-12-31

### Changed
- Standardized on one speech model: `GigaAM Multilingual v2` (`Q5_K_M` GGUF, 556 MB) running on `transcribe.cpp` 0.6.0 with Vulkan GPU acceleration and automatic CPU fallback (`41 ms` memory-mapped load). Covers 21 languages with automatic punctuation (Ukrainian is not supported upstream).
- Removed `Whisper` (`pywhispercpp`) and `Nemotron` (`onnxruntime`), dropping external C++ build steps, Git LFS prebuilts, and ~45 MB of bundled ONNX Runtime binaries. Existing `settings.json` files migrate automatically.

### Added
- Bundled `Silero VAD v6.2` (`1.18 MiB` GGUF) as a speech gate and `576 ms` live clause segmenter across batch dictation and live typing, cutting silence hallucinations to `0/10` while preserving quiet (`-61 dBFS`) speech.
- Live typing on both CPU and Vulkan GPUs with Silero VAD clause commits, a two-color live transcript preview in the floating overlay, and selectable **Live Typing Style** (**Stable words (no backspaces)** by default, or **Instant preview (in-place)**).
- Paced `SendInput` batching (`<= 32` key events per call, surrogate-pair safe) and in-window mouse-click caret protection in `LiveTyper` so clicking elsewhere in the target editor detaches already-typed text instead of backspacing at the new cursor.
- Windows key capture (`cmd`, `cmd_l`, `cmd_r`) in the activation key scanner.

### Fixed
- Restoring focus to a maximized or snapped window no longer un-maximizes it (`IsIconic` check before `SW_RESTORE`).
- Alt and Win hotkeys release held modifiers cleanly without sending synthetic `Escape` or `Shift` keystrokes, and delayed clipboard restore leaves newer user copies intact.
- Hidden overlays (`+32000,+32000`) stay off-screen during recordings, mode-switch animations queue rapid transitions without stuck flags, and `SettingsPopup` clamps across negative multi-monitor coordinates.
- Right Alt and AltGr match across US and international layouts, validation strips redundant same-family hotkey modifiers, and power-resume blocks recordings until the speech model finishes reloading.

## [0.9.1] - 2026-11-22

### Changed
- Upgraded Whisper runtime to `pywhispercpp` 1.5.1 (`whisper.cpp` 1.8.5) with portable AVX2 CPU support.
- Launching CLD while an instance is already running leaves the running daemon untouched.

### Fixed
- Overlay drag positions persist reliably across multiple monitors, and elevated windows fall back to clipboard copy when `SendInput` is blocked by UIPI.

## [0.9.0] - 2026-09-11

### Added
- Live typing ("Type while speaking") on Vulkan GPUs using LocalAgreement-2 streaming with full-utterance finalization on key release.

## [0.8.3] - 2026-09-10

### Added
- Microphone selection (**Settings > Recording > Input Device**) and `Whisper Large v3 Turbo Q5`.

### Changed
- Default hotkey changed to **Right Alt** in **Push-to-talk** mode; Unicode `SendInput` typing fixed punctuation under non-English keyboard layouts.

## [0.8.2] - 2026-06-18

### Added
- In-app model download/verification manager with pinned SHA-256 digests and transactional engine switching.

## [0.7.1] - 2026-05-12

### Fixed
- Windows sleep/wake crash (`0xc0000409`) by moving post-wake recovery off Tcl's `after()` timer onto a native Python thread, plus startup cleanup of stale PID and lock files.

## [0.6.0] - 2026-03-15

### Added
- Sleep/wake GPU and audio recovery, plus ghost tray icon cleanup via `Shell_NotifyIcon(NIM_DELETE)`.

## [0.5.1] - 2026-01-30

- Initial public release for Windows 10 and 11.
