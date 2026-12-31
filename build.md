# Build and package CLD

CLD uses prebuilt Windows x64 Vulkan and CPU binaries from PyPI (`transcribe-cpp`). You do not need Visual Studio C++ Build Tools or the Vulkan SDK.

## Prerequisites

- Windows 10 or Windows 11 (x64)
- Python 3.10 to 3.14 (x64)
- Optional for release packaging: [UPX](https://github.com/upx/upx), [Inno Setup 6](https://jrsoftware.org/isinfo.php), and Windows SDK `signtool.exe`

## Run from source

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"

# Run unit tests and linter
.venv\Scripts\python.exe -m pytest tests/ -v
.venv\Scripts\ruff.exe check src/ tests/

# Launch CLD in the foreground with the overlay
.venv\Scripts\python.exe -m cld.daemon run --overlay
```

## Build standalone executable and installer

Run the packaging commands in this order so Inno Setup bundles a signed `CLD.exe`:

```powershell
# 1. Build dist\CLD\CLD.exe (--onedir)
.venv\Scripts\python.exe -m PyInstaller -y CLD.spec

# 2. (Optional) Compress non-ML DLLs with UPX (skips CLD.exe, ggml, transcribe, Vulkan, NumPy)
powershell.exe -ExecutionPolicy Bypass -File compress_upx.ps1

# 3. (Optional) Sign dist\CLD\CLD.exe before building the installer
powershell.exe -ExecutionPolicy Bypass -File sign-exe.ps1

# 4. (Optional) Build dist\CLD-<version>-Setup.exe
& "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer.iss

# 5. (Optional) Sign the installer
powershell.exe -ExecutionPolicy Bypass -File sign-installer.ps1
```

## Smoke-test the built executable

```powershell
dist\CLD\CLD.exe --version
dist\CLD\CLD.exe transcribe path\to\sample.wav
dist\CLD\CLD.exe --debug
```
