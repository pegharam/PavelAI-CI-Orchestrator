from __future__ import annotations

import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).parents[1]))
import runner
import github_local


class LocalRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.old_db = runner.DB
        runner.DB = Path(self.temp.name) / "runs.db"
        self.addCleanup(setattr, runner, "DB", self.old_db)

    def test_subprocess_environment_drops_github_secrets(self):
        old = os.environ.get("GH_TOKEN")
        os.environ["GH_TOKEN"] = "never-forward-this"
        self.addCleanup(lambda: os.environ.pop("GH_TOKEN", None) if old is None else os.environ.__setitem__("GH_TOKEN", old))
        env = runner.clean_env({"API_TOKEN": "also-secret", "SECRET_KEY": "test-only"})
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("API_TOKEN", env)
        self.assertEqual(env["SECRET_KEY"], "test-only")

    def test_profile_runs_in_copy_and_records_passing_result(self):
        root = Path(self.temp.name) / "source"
        (root / "tests").mkdir(parents=True)
        marker = root / "keep.txt"
        marker.write_text("unchanged", encoding="utf-8")
        (root / "tests" / "test_example.py").write_text("import unittest\nclass TestOne(unittest.TestCase):\n def test_ok(self): self.assertEqual(2+2,4)\n", encoding="utf-8")
        result = runner.run_profile("orchestrator", root)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(marker.read_text(encoding="utf-8"), "unchanged")
        self.assertEqual(runner.rows()[0][5], "passed")

    def test_failed_checks_are_not_reported_as_passed(self):
        root = Path(self.temp.name) / "source"
        (root / "tests").mkdir(parents=True)
        (root / "tests" / "test_failure.py").write_text("import unittest\nclass TestOne(unittest.TestCase):\n def test_bad(self): self.fail('expected failure')\n", encoding="utf-8")
        result = runner.run_profile("orchestrator", root)
        self.assertEqual(result["status"], "failed")
        self.assertIn("expected failure", result["details"][0]["output"])

    def test_snapshot_rejects_archive_path_traversal(self):
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("repo-root/../../outside.txt", "bad")
        class FakeGitHub:
            def request(self, *_args):
                return archive_bytes.getvalue(), {}
        dest = Path(self.temp.name) / "out"
        dest.mkdir()
        with self.assertRaisesRegex(RuntimeError, "Unsafe path"):
            github_local.GitHub.download_snapshot(FakeGitHub(), "owner/repo", "a" * 40, dest)
        self.assertFalse((Path(self.temp.name).parent / "outside.txt").exists())

    def test_snapshot_does_not_extract_secret_files(self):
        archive_bytes = io.BytesIO()
        with zipfile.ZipFile(archive_bytes, "w") as archive:
            archive.writestr("repo-root/app.py", "print('ok')")
            archive.writestr("repo-root/.env", "PRODUCTION_KEY=do-not-copy")
            archive.writestr("repo-root/.env.example", "KEY=placeholder")
            archive.writestr("repo-root/private.pem", "private key")
        class FakeGitHub:
            def request(self, *_args): return archive_bytes.getvalue(), {}
        dest = Path(self.temp.name) / "safe"
        dest.mkdir()
        github_local.GitHub.download_snapshot(FakeGitHub(), "owner/repo", "a" * 40, dest)
        self.assertTrue((dest / "app.py").exists())
        self.assertFalse((dest / ".env").exists())
        self.assertTrue((dest / ".env.example").exists())
        self.assertFalse((dest / "private.pem").exists())

    def test_monitor_runs_new_commit_once_and_persists_ref(self):
        class FakeClient:
            calls = 0
            def list_repositories(self):
                return [{"name": "PavelAI-CI-Orchestrator", "full_name": "pegharam/PavelAI-CI-Orchestrator", "default_branch": "main"}]
            def commit_sha(self, _repo, _ref): return "a" * 40
            def pull_requests(self, _repo): return []
            def download_snapshot(self, _repo, _sha, destination):
                self.calls += 1
                tests = destination / "tests"
                tests.mkdir()
                (tests / "test_monitor.py").write_text("import unittest\nclass TestOne(unittest.TestCase):\n def test_ok(self): self.assertTrue(True)\n", encoding="utf-8")
        client = FakeClient()
        first = runner.monitor_once(client)
        second = runner.monitor_once(client)
        self.assertEqual(first[0]["status"], "passed")
        self.assertEqual(second, [])
        self.assertEqual(client.calls, 1)
        self.assertEqual(runner.repo_refs()[0][2], "a" * 40)

    def test_monitor_skips_fork_pr_source(self):
        class FakeClient:
            def list_repositories(self):
                return [{"name": "PavelAI-CI-Orchestrator", "full_name": "pegharam/PavelAI-CI-Orchestrator", "default_branch": "main"}]
            def commit_sha(self, _repo, _ref): return "b" * 40
            def pull_requests(self, _repo):
                return [{"number": 5, "head": {"sha": "c" * 40, "repo": {"full_name": "someone/fork"}}}]
            def download_snapshot(self, *_args): raise AssertionError("Fork source must not run")
        result = runner.monitor_once(FakeClient())
        self.assertTrue(any(x.get("status") == "skipped" and "fork" in x.get("reason", "") for x in result))

    def test_monitor_lists_unknown_pavelai_repo_without_running_it(self):
        class FakeClient:
            def list_repositories(self):
                return [{"name": "PavelAI-NewThing", "full_name": "pegharam/PavelAI-NewThing", "default_branch": "trunk"}]
            def commit_sha(self, _repo, ref):
                self.assert_ref = ref
                return "d" * 40
            def pull_requests(self, _repo): return []
            def download_snapshot(self, *_args): raise AssertionError("Unknown profile must not execute")
        client = FakeClient()
        result = runner.monitor_once(client)
        self.assertEqual(result[0]["status"], "skipped")
        self.assertEqual(client.assert_ref, "trunk")
        self.assertEqual(runner.repo_refs()[0][0], "pegharam/PavelAI-NewThing")

    def test_postgres_url_must_be_local_and_test_named(self):
        remote = runner.run_profile("backend", Path(self.temp.name), "postgresql://db.example/prod_test")
        self.assertEqual(remote["status"], "failed")
        self.assertIn("localhost", remote["details"][0]["reason"])
        production = runner.run_profile("backend", Path(self.temp.name), "postgresql://localhost/production")
        self.assertEqual(production["status"], "failed")
        self.assertIn("localhost", production["details"][0]["reason"])


if __name__ == "__main__":
    unittest.main()
