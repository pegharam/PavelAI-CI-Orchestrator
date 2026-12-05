"""Restore only the two allowlisted PavelAI repos to private visibility."""

from __future__ import annotations

import os
import sys

from orchestrator import ApiError, GitHubClient, TARGETS, repo_path, set_visibility


def main() -> int:
    token = os.environ.get("PAVELAI_ADMIN_TOKEN", "")
    if not token:
        print("PAVELAI_ADMIN_TOKEN is unavailable; secret value was not printed.", file=sys.stderr)
        return 2
    client = GitHubClient(token)
    selected = os.environ.get("TARGET", "")
    names = [selected] if selected in TARGETS else list(TARGETS)
    problems = []
    lines = ["## PavelAI visibility recovery"]
    for name in names:
        repo = TARGETS[name]["repo"]
        try:
            before = client.json("GET", repo_path(repo)).get("visibility")
            if before == "public":
                set_visibility(client, repo, "private")
                action = "was public; restored and verified private"
            elif before == "private":
                action = "already private; verified"
            else:
                raise ApiError(f"Unexpected visibility state for {repo}")
            lines.append(f"- `{repo}`: {action}.")
        except Exception as error:
            problems.append(repo)
            lines.append(f"- **RESTORE FAILURE** `{repo}`: {type(error).__name__}: {error}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    if problems:
        print("Visibility recovery failed for one or more repositories.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

