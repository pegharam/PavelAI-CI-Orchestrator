import io
import json
import sys
from pathlib import Path
import urllib.error
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / ".github" / "scripts"))
from orchestrator import ApiError, GitHubClient, TARGETS, target_for, validate_rerun


class Response:
    def __init__(self, body=b"{}", status=200):
        self._body = body
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return self._body


class OrchestratorTests(unittest.TestCase):
    def test_only_two_allowlisted_repositories_are_selectable(self):
        self.assertEqual(set(TARGETS), {"backend", "desktop"})
        with self.assertRaises(ApiError):
            target_for("Dashboard_PavelAI")

    def test_empty_token_is_rejected_without_printing(self):
        with self.assertRaisesRegex(ApiError, "unavailable"):
            GitHubClient("")

    def test_http_error_does_not_reflect_token_or_response_body(self):
        token = "sensitive-test-token"

        def fail(_request, timeout):
            raise urllib.error.HTTPError("https://api.github.com/private", 403, "bad", {}, io.BytesIO(token.encode()))

        client = GitHubClient(token, opener=fail)
        with self.assertRaises(ApiError) as caught:
            client.request("GET", "/repos/owner/repo")
        self.assertNotIn(token, str(caught.exception))

    def test_api_request_keeps_token_only_in_authorization_header(self):
        token = "sensitive-test-token"
        observed = {}

        def capture(request, timeout):
            observed["authorization"] = request.get_header("Authorization")
            observed["url"] = request.full_url
            observed["timeout"] = timeout
            return Response(b'{"ok":true}')

        client = GitHubClient(token, opener=capture)
        self.assertEqual(client.json("GET", "/repos/owner/repo"), {"ok": True})
        self.assertEqual(observed["authorization"], f"Bearer {token}")
        self.assertNotIn(token, observed["url"])
        self.assertEqual(observed["timeout"], 30)

    def test_rerun_rejects_failed_code_or_test_steps(self):
        class FakeClient:
            def json(self, method, path, payload=None):
                if path.endswith("/actions/runs/99"):
                    return {"repository": {"full_name": "pegharam/Backend_PavelAI"}, "status": "completed", "conclusion": "failure"}
                return {"jobs": [{"name": "backend", "conclusion": "failure", "steps": [{"name": "pytest", "conclusion": "failure"}]}]}

        with self.assertRaisesRegex(ApiError, "code/test step failures"):
            validate_rerun(FakeClient(), "pegharam/Backend_PavelAI", 99)

    def test_rerun_accepts_only_runner_startup_failure_without_steps(self):
        class FakeClient:
            def json(self, method, path, payload=None):
                if path.endswith("/actions/runs/100"):
                    return {"repository": {"full_name": "pegharam/Backend_PavelAI"}, "status": "completed", "conclusion": "failure", "run_attempt": 1}
                return {"jobs": [{"name": "backend", "conclusion": "failure", "steps": None}]}

        run, jobs = validate_rerun(FakeClient(), "pegharam/Backend_PavelAI", 100)
        self.assertEqual(run["run_attempt"], 1)
        self.assertEqual([job["name"] for job in jobs], ["backend"])


if __name__ == "__main__":
    unittest.main()

