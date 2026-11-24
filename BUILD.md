# Building SARA AI for Windows

This guide builds the Windows one-folder application with PyInstaller. The
specification and its hooks/resources are tracked source inputs; do not build
from a checkout that omits `sara_ai.spec`, `packaging_hooks/`, or
`packaging_resources/`.

## Requirements

- Windows x64 and Python 3.11.5 or newer, within the Python 3.11 line.
  Python 3.11.0–3.11.4 and Python 3.12+ are unsupported.
- Python 3.11.9+ is the verified environment baseline for the pinned profiles.
- Install the locked CPU runtime and build dependencies in a clean environment:

```powershell
py -3.11 -c "import sys; assert (3, 11, 5) <= sys.version_info[:3] < (3, 12), f'SARA AI requires Python >=3.11.5,<3.12; found {sys.version.split()[0]}'"
py -3.11 -m venv .venv-build
$python = Join-Path $PWD ".venv-build\Scripts\python.exe"
& $python -c "import sys; assert (3, 11, 9) <= sys.version_info[:3] < (3, 12), f'Use Python 3.11.9+ for the verified build profile; found {sys.version.split()[0]}'"
& $python -m pip install --upgrade pip==26.3
& $python -c "import pip; assert pip.__version__ == '26.3', f'Expected pip 26.3, got {pip.__version__}'"
& $python -m pip install --require-hashes -r requirements-build.lock.txt
& $python -m pip check
```

`requirements-build.lock.txt` is the complete Python 3.11.5+ Windows CPU runtime
plus PyInstaller build profile. `requirements-cpu.lock.txt` is the runtime-only
profile. The GPU profile is currently unsupported: Kokoro, faster-whisper and
OpenWakeWord require the `onnxruntime` distribution, while the GPU wheel is
published as `onnxruntime-gpu`. pip installs both into the same package path;
installing only the GPU wheel leaves declared dependencies unsatisfied. Do not
combine `requirements-gpu.txt` with the runtime requirements.

The locks pin every resolved package version and include SHA-256 digests for
the published wheels and source archives for each release. pip enforces those
digests during installation with `--require-hashes`. To update them, review
the direct requirement changes, then in a disposable Python 3.11.5+ Windows
environment install the pinned lock generator and run:

```powershell
py -3.11 -m venv .venv-lock-tools
$lockPython = Join-Path $PWD ".venv-lock-tools\Scripts\python.exe"
& $lockPython -c "import sys; assert (3, 11, 9) <= sys.version_info[:3] < (3, 12), f'Use Python 3.11.9+; found {sys.version.split()[0]}'"
& $lockPython -m pip install --upgrade pip==26.3
& $lockPython -c "import pip; assert pip.__version__ == '26.3', f'Expected pip 26.3, got {pip.__version__}'"
& $lockPython -m pip install -r requirements-lock-tools.txt
& $lockPython -m pip check
& $lockPython -m piptools compile --resolver=backtracking --allow-unsafe --upgrade-package soupsieve --upgrade-package setuptools --upgrade-package webrtcvad-wheels --output-file=requirements-cpu.lock.txt requirements.txt requirements-cpu.txt
& $lockPython -m piptools compile --resolver=backtracking --allow-unsafe --upgrade-package soupsieve --upgrade-package setuptools --upgrade-package webrtcvad-wheels --output-file=requirements-build.lock.txt requirements.txt requirements-cpu.txt requirements-build.txt
& $lockPython -m piptools compile --resolver=backtracking --allow-unsafe --upgrade-package soupsieve --upgrade-package setuptools --upgrade-package webrtcvad-wheels --output-file=requirements-dev.lock.txt requirements.txt requirements-cpu.txt requirements-dev.txt
& $lockPython scripts/pin_lock_hashes.py requirements-cpu.lock.txt requirements-build.lock.txt requirements-dev.lock.txt
```

The hash helper uses only the release SHA-256 digests published by the PyPI
JSON API; it fails closed if a pinned release or digest is unavailable. Its
hash list covers the release's published wheels and source archives across
platforms, while pip selects the compatible Windows/Python artifact and
verifies that artifact against the list. Review package-version diffs and run
fresh `pip install --require-hashes`, `pip check`, and `pip-audit` for each
profile before releasing. Never install both CPU and GPU ONNX Runtime
distributions in one environment.

`pip==26.3` is bootstrap/build tooling, not an application runtime dependency.
The development lock also selects it through its audit tooling. CI and the
setup instructions pin and verify it before installing any project lock, so a
fresh venv cannot silently retain the pip 24.0 seeded by ensurepip. The app's
Python support policy remains Python 3.11.5+ within the 3.11 line.

## Check and build

The generated GUI bundle is committed. Verify it matches its source before
packaging:

```powershell
py -3.11 -m sara.gui.build --check
```

Use a unique temporary output directory so existing `build/` and `dist/`
artifacts are left untouched:

```powershell
$out = Join-Path $env:TEMP ("SaraAI-build-" + [guid]::NewGuid().ToString("N"))
py -3.11 -m PyInstaller --clean --noconfirm --distpath (Join-Path $out "dist") --workpath (Join-Path $out "work") sara_ai.spec
```

The executable is `$out\dist\SaraAI\SaraAI.exe`. This is an onedir build;
the Python application, GUI, fonts and required small openwakeword preprocessing
models are placed beside the executable in the generated directory.

## Runtime profiles and external configuration

The tested CPU profile uses `onnxruntime==1.21.0`. GPU inference is not a
supported install profile until the upstream audio packages can depend on the
GPU distribution without also pulling the CPU distribution. The intended ORT
1.21 GPU provider requires compatible NVIDIA drivers, CUDA 12 and cuDNN 9; a
successful package resolution alone would not verify hardware inference.

Secrets and user data are never included in the executable. Create a private
`.env` beside the executable (or set the environment variables before launch)
for the selected LLM provider and other local settings. Do not copy
`credentials.json`, OAuth tokens, databases, logs, or a development `.env`
into a release.

Kokoro voice models are large runtime assets and are intentionally external:
place `kokoro-v1.0.onnx` and `voices-v1.0.bin` in a `models` directory beside
the executable, or set `KOKORO_MODEL_PATH` and `KOKORO_VOICES_PATH` to their
locations. Relative model paths resolve from the repository root in source
mode and from the executable directory in a frozen build, not from the
current working directory. Absolute paths are also supported, including
paths containing spaces.

The small OpenWakeWord ONNX preprocessing assets (`melspectrogram.onnx` and
`embedding_model.onnx`) are bundled at the package resource path expected by
OpenWakeWord. The custom wake-word model (`hey_sara.onnx`) is a separate,
optional model and is not supplied by OpenWakeWord or this project. Place a
compatible custom ONNX model at `models/wakewords/hey_sara.onnx` beside the
executable, or set `WAKE_WORD_MODEL_PATH` to its absolute path. If it is
missing, passive wake detection remains disabled; SARA reports the missing
path and setup status exposes that the model is absent. Installing a custom
model is not required to build or launch SARA AI. None of these model files
are copied from the developer's ignored `models/` directory.

The target machine needs the Microsoft Edge WebView2 Runtime for the GUI.
The documented CPU build does not require NVIDIA drivers or CUDA/cuDNN. A
compatible, supported GPU dependency profile is not currently available; the
requirements file records the upstream package-name conflict.

## Runtime check

Launch `SaraAI.exe` from the generated folder and inspect the console output
for startup errors. Confirm `sara/gui/index.html` loads, the setup status is
available, and the expected model files are detected. A completed PyInstaller
build alone does not verify audio devices, model inference, OAuth services, or
optional GPU execution on the target machine.
