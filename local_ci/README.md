# PavelAI Local CI for Windows

This module extends the existing `PavelAI-CI-Orchestrator`; it does not create another repository and does not change any PavelAI application repo. Python standard library only; the tested host uses Python 3.12.10 / Node 26.13. The app workflows currently use Python 3.13 and Node 20/22, so results report runtime differences and must not be treated as exact hosted-runner parity.

## Features

- Discovers accessible repositories owned by `pegharam` whose names include PavelAI. Audited profiles are currently limited to Backend, Dashboard, Desktop_App, and this Orchestrator; additional PavelAI repositories are reported as unsupported and are not executed.
- Tracks default-branch commits and open same-repository PR heads. Fork PRs are skipped. Changed snapshots download to temporary folders; source working copies are never reset, overwritten, or deleted.
- Runs Backend SQLite migrations, backend pytest, JS syntax/extension checks, Dashboard server/manifest checks, Windows Desktop npm tests and NSIS build, backend nested Windows desktop build, and Orchestrator unit tests. PostgreSQL migrations require an explicit localhost test database. macOS builds and release publishing never run locally.
- Test subprocesses receive a minimal environment, no GitHub token, no production credentials, and no user npm config. Pip/npm downloads use a local cache. Test results, commit refs, summaries and bounded logs persist in SQLite.
- Dashboard is loopback-only: `python runner.py dashboard`. Manual snapshots: `python runner.py run dashboard --source C:\path\to\Dashboard_PavelAI`. History: `python runner.py status`.
- Token input is hidden and stored with Windows DPAPI for the current Windows user. Before saving, it verifies all four known repositories plus Contents-read and Pull-requests-read access. Use a fine-grained GitHub token restricted to those repos with Metadata read, Contents read and Pull requests read only. It is never passed to test/build processes. Do not reuse the Actions admin token.

## Set up

1. Install a supported Python runtime and the native project toolchains. For exact parity, use Python 3.13 for the Backend workflow, Node 20 for its extension job, and Node 22 + Rust/Tauri prerequisites for Windows desktop builds. The backend `.python-version` currently says 3.14.2 while Actions uses 3.13; this is a project configuration inconsistency.
2. From this folder, run `python runner.py setup-token`. The prompt will not echo the token. If repository access validation fails, it will not be stored.
3. Run `python runner.py monitor-once` to check repositories immediately. It discovers all tracked commits/PR heads, runs tests for new snapshots, and exits. Same-repo PR code runs without GitHub or production credentials; fork PRs are skipped.
4. Run `python runner.py dashboard` to see refs, status and logs at `http://127.0.0.1:8765`.
5. To register the user-level Windows startup + 10 minute scheduled monitor, from PowerShell run `./install-task.ps1 -PythonExe 'C:\full\path\to\python.exe'`. This is a separate explicit environment change. To remove the scheduled task run `./uninstall-task.ps1`; token and run history remain in `%LOCALAPPDATA%\PavelAI-Local-CI`.

## Known limits

- Startup monitoring has not been enabled from this workspace: no local read-only GitHub token is configured. The installer is present but has not been run.
- This machine has no Docker/PostgreSQL tools, `act`, Windows Sandbox, actionlint, or Rust/Cargo. PostgreSQL migration checks, native Tauri builds, macOS builds and `act` are unverified/skipped here.
- There is no operating-system sandbox in this environment. Same-repository source is run as the current Windows user, but its process environment is minimized and contains no GitHub/production credentials. Do not run code from untrusted forks; those are not executed automatically.
- Actions release/publish workflows are intentionally never invoked. The local system does not merge, push, deploy, edit existing checkouts, delete branches, or connect to a production database.
- Local statuses are distinct from GitHub Actions statuses. A local pass does not imply a hosted check or installer release succeeded.
