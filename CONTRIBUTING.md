# Contributing to Sara AI

Thanks for considering a contribution. This is a solo portfolio project,
but issues, bug reports, and pull requests are welcome.

## Reporting bugs

Open an issue using the **Bug report** template. Include:

- Your OS/Python version and whether you're running from source or a
  built `.exe`
- Relevant lines from `logs/` (see `logging_config.py` — logs rotate
  under `logs/`)
- Steps to reproduce

## Suggesting features

Open an issue using the **Feature request** template. Since the project
prioritizes staying fast/free/low-latency (see [README](./README.md)),
please note if your suggestion has a paid-API or heavy-dependency
tradeoff.

## Development setup

Use 64-bit Python 3.11.5 or newer within the 3.11 line. Python 3.11.0–3.11.4
and Python 3.12+ are unsupported. Check the selected interpreter before
creating the environment:

```powershell
py -3.11 -c "import sys; assert (3, 11, 5) <= sys.version_info[:3] < (3, 12), f'SARA AI requires Python >=3.11.5,<3.12; found {sys.version.split()[0]}'"
git clone https://github.com/manvendrasingh0712/SARA-AI-Automation-Powered-Personal-Desktop-Assistant-voice-command-.git
cd SARA-AI-Automation-Powered-Personal-Desktop-Assistant-voice-command-
py -3.11 -m venv .venv-dev
.\.venv-dev\Scripts\Activate.ps1
python -m pip install --upgrade pip==26.3
python -c "import pip; assert pip.__version__ == '26.3', f'Expected pip 26.3, got {pip.__version__}'"
python -m pip install --require-hashes -r requirements-dev.lock.txt
python -m pip check
```

Python 3.11.9+ is the verified dependency-environment baseline for these
commands; the application support policy remains Python 3.11.5+ within the
3.11 line. Pin and verify pip before installing a project lock because a new
Windows venv can inherit pip 24.0 from ensurepip. pip is bootstrap tooling, not
an application runtime dependency.

The development lock includes the supported Windows CPU runtime and the
test/static-check tools. Follow the main [README](./README.md) to configure
local settings and external services; do not add credentials to source
control. See
[BUILD.md](./BUILD.md) if you're working on the PyInstaller packaging.

## Project structure

Each subsystem (audio, LLM, GUI, system tools, orchestration) lives in
its own small package under `sara/` — see the **Architecture** section
in the [README](./README.md) for the full breakdown before adding new
code, so new functionality lands in the right file/module rather than
growing an existing one back into a monolith.

## Pull requests

1. Fork the repo and create a branch off `main`
2. Keep changes focused — one logical change per PR
3. Make sure `python -m py_compile` passes on any file you touch, and
   that the app still boots (`python main.py`) before opening the PR
4. Describe what changed and why in the PR description; link the issue
   it resolves, if any

## Code style

- Keep functions/files scoped to one concern — the existing package
  split (e.g. `sara/audio/tts/`, `sara/tools/system/`) is the pattern to
  follow for new code, not a one-off restructure
- Prefer explicit, readable code over cleverness; favor clarity so that
  behavior and failure paths are easy to review
- New environment-configurable behavior goes through `config.py` and is
  documented in the setup/configuration guide, not hardcoded
