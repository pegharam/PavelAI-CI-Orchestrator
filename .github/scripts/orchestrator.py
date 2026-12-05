"""Short-lived GitHub Actions orchestration for the two PavelAI CI repos.

The token is read from the process environment only. Request headers, response
bodies, and token values are never written to stdout or the Actions summary.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

API = "https://api.github.com"
TARGETS = {
    "backend": {
        "repo": "pegharam/Backend_PavelAI",
        "workflows": ("test.yml", "desktop-ci.yml", "desktop-release.yml"),
    },
    "desktop": {
        "repo": "pegharam/Desktop_App_PavelAI",
        "workflows": ("desktop-ci.yml", "desktop-release.yml"),
    },
}


class ApiError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, token: str, opener=None):
        if not token:
            raise ApiError("PAVELAI_ADMIN_TOKEN is unavailable")
        self._token = token
        self._opener = opener or urllib.request.urlopen

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(
            API + path,
            data=data,
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "PavelAI-CI-Orchestrator",
            },
        )
        try:
            with self._opener(request, timeout=30) as response:
                raw = response.read()
                if not raw:
                    return response.status, None
                return response.status, json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as error:
            # Do not log the response body or request headers; errors can contain
            # repository data and must never risk reflecting credentials.
            raise ApiError(f"GitHub API {error.code} for {method} {path}") from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            raise ApiError(f"GitHub API request failed for {method} {path}: {type(error).__name__}") from None

    def json(self, method: str, path: str, payload: dict[str, Any] | None = None):
        status, body = self.request(method, path, payload)
        if status < 200 or status >= 300:
            raise ApiError(f"GitHub API returned HTTP {status} for {method} {path}")
        return body


def repo_path(repo: str) -> str:
    return "/repos/" + repo


def target_for(name: str) -> dict[str, Any]:
    if name not in TARGETS:
        raise ApiError("Unsupported target; choose backend or desktop")
    return TARGETS[name]


def append_summary(lines: list[str]) -> None:
    text = "\n".join(lines) + "\n"
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(text)
    print("\n".join(line for line in lines if line and not line.startswith("|")))


def check_repo_permissions(client: GitHubClient, name: str) -> dict[str, Any]:
    target = target_for(name)
    repo = target["repo"]
    metadata = client.json("GET", repo_path(repo))
    if metadata.get("full_name", "").lower() != repo.lower():
        raise ApiError(f"Repository identity check failed for {repo}")
    if metadata.get("permissions", {}).get("admin") is not True:
        raise ApiError(f"Token lacks repository administration access for {repo}")

    workflows = []
    for filename in target["workflows"]:
        workflow = client.json("GET", f"{repo_path(repo)}/actions/workflows/{filename}")
        if workflow.get("state") != "active":
            raise ApiError(f"Expected workflow is not active: {repo}/{filename}")
        workflows.append({"name": filename, "id": workflow.get("id")})

    # A same-value PATCH does not change repository visibility. It verifies the
    # Administration: write permission without making a repo public/private.
    visibility = metadata.get("visibility")
    if visibility not in ("private", "public"):
        raise ApiError(f"Unexpected visibility for {repo}")
    client.json("PATCH", repo_path(repo), {"visibility": visibility})
    checked = client.json("GET", repo_path(repo))
    if checked.get("visibility") != visibility:
        raise ApiError(f"Visibility changed during no-op permission check for {repo}")
    return {"repo": repo, "visibility": visibility, "workflows": workflows}


def set_visibility(client: GitHubClient, repo: str, visibility: str) -> None:
    client.json("PATCH", repo_path(repo), {"visibility": visibility})
    actual = client.json("GET", repo_path(repo)).get("visibility")
    if actual != visibility:
        raise ApiError(f"Visibility verification failed for {repo}; expected {visibility}")


def list_runs(client: GitHubClient, repo: str, **filters) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({**filters, "per_page": 100})
    result = client.json("GET", f"{repo_path(repo)}/actions/runs?{query}")
    return result.get("workflow_runs", [])


def validate_rerun(client: GitHubClient, repo: str, run_id: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    run = client.json("GET", f"{repo_path(repo)}/actions/runs/{run_id}")
    run_repo = (run.get("repository") or {}).get("full_name", "").lower()
    if run_repo != repo.lower():
        raise ApiError(f"Run {run_id} does not belong to {repo}")
    if run.get("status") != "completed" or run.get("conclusion") != "failure":
        raise ApiError(f"Run {run_id} is not a completed failure; refusing to rerun")
    jobs = client.json("GET", f"{repo_path(repo)}/actions/runs/{run_id}/jobs").get("jobs", [])
    failed_jobs = [job for job in jobs if job.get("conclusion") == "failure"]
    if not failed_jobs:
        raise ApiError(f"Run {run_id} has no failed jobs to rerun")
    failed_steps = [
        f"{job.get('name', 'unnamed job')} / {step.get('name', 'unnamed step')}"
        for job in failed_jobs
        for step in (job.get("steps") or [])
        if step.get("conclusion") == "failure"
    ]
    if failed_steps:
        summary = ", ".join(failed_steps[:8])
        raise ApiError(f"Run {run_id} contains code/test step failures; refusing blind rerun: {summary}")
    if any(job.get("steps") for job in failed_jobs):
        raise ApiError(f"Run {run_id} has failed jobs with recorded steps but no clear startup-only failure; refusing blind rerun")
    return run, failed_jobs


def parse_time(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def wait_for_dispatch_run(client: GitHubClient, repo: str, workflow_id: int, ref: str, before_ids: set[int], started_at: dt.datetime) -> dict[str, Any]:
    path = f"{repo_path(repo)}/actions/workflows/{workflow_id}/runs"
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        query = urllib.parse.urlencode({"event": "workflow_dispatch", "branch": ref, "per_page": 50})
        result = client.json("GET", f"{path}?{query}")
        candidates = [
            run for run in result.get("workflow_runs", [])
            if int(run.get("id", 0)) not in before_ids
            and run.get("head_branch") == ref
            and parse_time(run["created_at"]) >= started_at - dt.timedelta(seconds=45)
        ]
        if candidates:
            return max(candidates, key=lambda run: run["created_at"])
        time.sleep(10)
    raise ApiError("Timed out waiting for the dispatched workflow to appear")


def wait_for_run(client: GitHubClient, repo: str, run_id: int, expected_attempt: int | None = None) -> dict[str, Any]:
    deadline = time.monotonic() + 5400
    while time.monotonic() < deadline:
        run = client.json("GET", f"{repo_path(repo)}/actions/runs/{run_id}")
        if expected_attempt is None or int(run.get("run_attempt", 0)) >= expected_attempt:
            if run.get("status") == "completed":
                return run
        time.sleep(15)
    raise ApiError(f"Timed out waiting for workflow run {run_id}")


def wait_for_repository_quiet(client: GitHubClient, repo: str) -> None:
    """Wait for all queued/running runs, requiring two empty snapshots."""
    deadline = time.monotonic() + 900
    empty_snapshots = 0
    while time.monotonic() < deadline:
        active = []
        for status in ("queued", "in_progress", "waiting", "requested"):
            active.extend(list_runs(client, repo, status=status))
        active = [run for run in active if run.get("status") != "completed"]
        if not active:
            empty_snapshots += 1
            if empty_snapshots >= 2:
                return
        else:
            empty_snapshots = 0
        time.sleep(20)
    raise ApiError(f"Timed out waiting for active workflows to finish in {repo}")


def run_orchestration(client: GitHubClient, target_name: str, mode: str, ref: str, run_id_text: str) -> list[str]:
    target = target_for(target_name)
    repo = target["repo"]
    info = check_repo_permissions(client, target_name)
    lines = ["## PavelAI CI Orchestrator", f"- Target: `{repo}`", f"- Secret: `PAVELAI_ADMIN_TOKEN` available (value not read to logs)"]
    lines.append(f"- Safe API check: repository metadata, active workflow definitions, and Administration write verified; current visibility is `{info['visibility']}`.")

    if mode == "verify":
        for other in TARGETS:
            check_repo_permissions(client, other)
        lines.append("- Result: permission preflight passed for both target repositories; no visibility or workflow state was changed.")
        return lines
    if mode not in ("dispatch", "rerun"):
        raise ApiError("Unsupported operation")
    if mode == "dispatch" and target_name != "desktop":
        raise ApiError("Backend test.yml has no workflow_dispatch trigger; use rerun with a reviewed failed run ID")

    run: dict[str, Any] | None = None
    public_attempted = False
    operation_error: Exception | None = None
    prepared_run = None
    prepared_jobs = None
    workflow = None
    workflow_id = None
    before_ids: set[int] = set()
    if mode == "dispatch":
        ref = ref.strip()
        if not ref or "\n" in ref or "\r" in ref:
            raise ApiError("A valid branch or tag ref is required")
        workflow = client.json("GET", f"{repo_path(repo)}/actions/workflows/desktop-ci.yml")
        workflow_id = int(workflow["id"])
        before = list_runs(client, repo, event="workflow_dispatch", branch=ref)
        before_ids = {int(item["id"]) for item in before}
    else:
        if not run_id_text.isdigit():
            raise ApiError("Rerun requires a numeric run_id")
        prepared_run, prepared_jobs = validate_rerun(client, repo, int(run_id_text))
        lines.append(f"- Failure classification: {len(prepared_jobs)} failed job(s) have no recorded execution steps; no code/test failure was detected, so a retry is permitted.")

    try:
        public_attempted = True
        set_visibility(client, repo, "public")
        lines.append("- Visibility: set to `public` and verified by GET before starting CI.")

        if mode == "dispatch":
            started_at = dt.datetime.now(dt.timezone.utc)
            dispatch_status, _ = client.request(
                "POST", f"{repo_path(repo)}/actions/workflows/{workflow_id}/dispatches", {"ref": ref}
            )
            if dispatch_status not in (201, 202, 204):
                raise ApiError(f"Workflow dispatch returned HTTP {dispatch_status}")
            run = wait_for_dispatch_run(client, repo, workflow_id, ref, before_ids, started_at)
            lines.append(f"- Started workflow: `{workflow.get('name')}` on ref `{ref}`; run ID `{run['id']}`.")
        else:
            run_id = int(run_id_text)
            rerun_status, _ = client.request(
                "POST", f"{repo_path(repo)}/actions/runs/{run_id}/rerun-failed-jobs"
            )
            if rerun_status not in (201, 202, 204):
                raise ApiError(f"Rerun request returned HTTP {rerun_status}")
            run = wait_for_run(client, repo, run_id, int(prepared_run.get("run_attempt", 1)) + 1)
            lines.append(f"- Reran failed jobs for run ID `{run_id}`; attempt `{run.get('run_attempt')}`.")

        wait_for_run(client, repo, int(run["id"]))
        wait_for_repository_quiet(client, repo)
        final = client.json("GET", f"{repo_path(repo)}/actions/runs/{run['id']}")
        lines.append(f"- Workflow result: `{final.get('conclusion')}` ([run]({final.get('html_url')})).")
        if final.get("conclusion") != "success":
            raise ApiError(f"Workflow run {run['id']} finished with {final.get('conclusion')}")
    except Exception as error:
        operation_error = error
        lines.append(f"- Orchestration error: `{type(error).__name__}: {error}`")
    finally:
        if public_attempted:
            try:
                set_visibility(client, repo, "private")
                lines.append("- Visibility: restored to `private` and verified by GET.")
            except Exception as restore_error:
                lines.append(f"- **RESTORE FAILURE:** `{repo}` could not be verified private: `{type(restore_error).__name__}: {restore_error}`. Recovery workflow will retry; manual action is required if it remains public.")
                operation_error = operation_error or restore_error

    if operation_error:
        append_summary(lines)
        raise operation_error
    lines.append("- Result: completed successfully.")
    return lines


def main() -> int:
    token = os.environ.get("PAVELAI_ADMIN_TOKEN", "")
    if not token:
        print("PAVELAI_ADMIN_TOKEN is unavailable; secret value was not printed.", file=sys.stderr)
        return 2
    try:
        client = GitHubClient(token)
        lines = run_orchestration(
            client,
            os.environ.get("TARGET", ""),
            os.environ.get("MODE", ""),
            os.environ.get("REF", "main"),
            os.environ.get("RUN_ID", ""),
        )
        append_summary(lines)
        return 0
    except Exception as error:
        append_summary([
            "## PavelAI CI Orchestrator — failed",
            f"- Target: `{os.environ.get('TARGET', 'unknown')}`",
            f"- Secret: `PAVELAI_ADMIN_TOKEN` was not printed.",
            f"- Error: `{type(error).__name__}: {error}`",
            "- Visibility recovery workflow will check both allowlisted repositories.",
        ])
        print(f"Orchestration failed: {type(error).__name__}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

