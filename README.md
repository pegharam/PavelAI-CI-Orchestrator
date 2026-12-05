# PavelAI CI Orchestrator

This public repository contains a bounded GitHub Actions orchestrator for exactly two private repositories:

- `pegharam/Backend_PavelAI`
- `pegharam/Desktop_App_PavelAI`

It does not change any other repository. It publishes a selected target only after a manual dispatch, waits for the selected workflow and other active runs in that target, then requests `private` and verifies the result with a fresh GitHub API read. A scheduled and `workflow_run` recovery workflow retries restoration after cancellation, timeout, or a failed cleanup step.

## Manual use

Open **Actions → PavelAI CI Orchestrator → Run workflow** and select:

- `verify`: safe preflight only. Checks that `PAVELAI_ADMIN_TOKEN` is available, both repositories and workflow definitions are readable, and a same-value visibility update is accepted. It does not change visibility.
- `dispatch` + `desktop`: starts the existing `desktop-ci.yml` Windows build on the selected ref.
- `rerun` + either repository: requires an exact completed failed Actions run ID. It refuses to rerun if failed jobs contain failed steps or recorded execution steps, so code/test failures are not blindly retried.

The Backend `test.yml` currently has no `workflow_dispatch` trigger. Backend runs can therefore be retried by exact run ID, but a new Backend test cannot be dispatched until that existing workflow is separately given a manual trigger.

## Secret permissions

Create a fine-grained PAT restricted to the two target repositories and store it as the Actions repository secret `PAVELAI_ADMIN_TOKEN`. Required permissions:

- **Administration: Read and write** — required for repository visibility updates.
- **Actions: Read and write** — required to dispatch or rerun workflows and read run/job status.
- **Metadata: Read-only** — GitHub grants this automatically.

The workflow reads the secret from its process environment. It never writes the token to logs, step summaries, files, artifacts, URLs, or command-line arguments. Errors report only the HTTP status and API path. Do not expose this secret to pull-request workflows.

## Limits

GitHub Actions cannot guarantee cleanup after a platform outage, disabled Actions, or an account-level billing block. The normal orchestration path uses `always`-style `finally` cleanup in the script and verifies the private state. A separate recovery workflow runs on workflow completion and every 15 minutes. A failed restore makes the run fail with a visible summary. The exact Actions checks still depend on the target workflow being enabled and the token retaining its permissions.

## Tests

The repository's `tests/test_orchestrator.py` tests the allowlist, missing-token handling, safe authorization-header handling, and that HTTP error bodies are never reflected into logs. The Actions push self-check additionally exercises the configured secret and safe API permissions without publishing either target repository.

