"""Local, non-publishing PavelAI CI runner for Windows and compatible hosts.

Runs checks against a disposable source snapshot, records every run in SQLite,
and never passes GitHub credentials into test/build subprocesses.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import html
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from github_local import sensitive_path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "runs.sqlite3"
LOCK = threading.Lock()
PROFILES = {
    "backend": ("Backend_PavelAI", "Ubuntu workflow parity: backend Python checks, SQLite migrations, pytest; PostgreSQL migration check is optional."),
    "dashboard": ("Dashboard_PavelAI", "Ubuntu workflow parity: server.js syntax and package.json validation."),
    "desktop": ("Desktop_App_PavelAI", "Windows workflow parity: npm tests and Windows NSIS Tauri build; never publishes releases."),
    "backend-desktop": ("Backend_PavelAI/desktop", "Windows nested desktop CI parity; macOS build is not runnable on Windows."),
    "orchestrator": ("PavelAI-CI-Orchestrator", "Orchestrator unit tests only; does not call GitHub or change repository visibility."),
}
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", "dist", "build"}


def ignore_source(directory: str, names: list[str]) -> set[str]:
    ignored = {name for name in names if name in SKIP_DIRS}
    ignored.update(name for name in names if sensitive_path(str(Path(directory) / name)))
    return ignored


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


@contextmanager
def db_conn():
    ROOT.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=30)
    conn.execute("""CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY, profile TEXT NOT NULL, source TEXT NOT NULL,
        started TEXT NOT NULL, finished TEXT, status TEXT NOT NULL,
        summary TEXT NOT NULL, detail TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS processed (
        repo TEXT NOT NULL, ref_name TEXT NOT NULL, sha TEXT NOT NULL,
        status TEXT NOT NULL, processed TEXT NOT NULL, PRIMARY KEY(repo, ref_name, sha))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS refs (
        repo TEXT NOT NULL, ref_name TEXT NOT NULL, sha TEXT NOT NULL,
        url TEXT NOT NULL, seen TEXT NOT NULL, PRIMARY KEY(repo, ref_name))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS monitor_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT NOT NULL,
        status TEXT NOT NULL, message TEXT NOT NULL)""")
    conn.commit()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def record(run_id: str, profile: str, source: str, started: str, finished: str | None,
           status: str, summary: str, detail: list[dict]) -> None:
    with LOCK, db_conn() as db:
        db.execute("INSERT OR REPLACE INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (run_id, profile, source, started, finished, status, summary,
                    json.dumps(detail, ensure_ascii=False)))


def clean_env(test_env: dict[str, str] | None = None) -> dict[str, str]:
    """Keep toolchain variables, drop credentials, then add only CI test values."""
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE",
               "APPDATA", "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
               "COMSPEC", "PATHEXT", "HOMEDRIVE", "HOMEPATH"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    env.update({"CI": "true", "PYTHONUNBUFFERED": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"})
    cache_dir = ROOT / "cache"
    (cache_dir / "pip").mkdir(parents=True, exist_ok=True)
    (cache_dir / "npm").mkdir(parents=True, exist_ok=True)
    npmrc = cache_dir / "empty.npmrc"
    npmrc.touch(exist_ok=True)
    env.update({"PIP_CACHE_DIR": str(cache_dir / "pip"), "PIP_CONFIG_FILE": os.devnull,
                "npm_config_cache": str(cache_dir / "npm"), "NPM_CONFIG_USERCONFIG": str(npmrc)})
    env.update(test_env or {})
    # Do not let caller-provided environment accidentally inject credentials.
    for key in list(env):
        if any(s in key.upper() for s in ("TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")):
            if key not in {"SECRET_KEY", "SECRET_ENCRYPTION_KEY"}:
                del env[key]
    return env


def run_step(name: str, args: list[str], cwd: Path, timeout: int,
             test_env: dict[str, str] | None = None) -> dict:
    started = time.monotonic()
    try:
        result = subprocess.run(args, cwd=cwd, env=clean_env(test_env), text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=timeout, check=False, shell=False)
        out = result.stdout[-16000:]
        return {"name": name, "status": "passed" if result.returncode == 0 else "failed",
                "returncode": result.returncode, "seconds": round(time.monotonic()-started, 2),
                "output": out}
    except FileNotFoundError:
        return {"name": name, "status": "skipped", "reason": f"Required executable not found: {args[0]}",
                "seconds": round(time.monotonic()-started, 2), "output": ""}
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout or ""
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        return {"name": name, "status": "failed", "reason": f"Timed out after {timeout}s",
                "seconds": round(time.monotonic()-started, 2), "output": out[-16000:]}


def copy_source(src: Path, dest: Path) -> None:
    shutil.copytree(src, dest, ignore=ignore_source, dirs_exist_ok=True)


def command_plan(profile: str, src: Path, postgres_url: str | None) -> tuple[list[tuple], list[str]]:
    plan: list[tuple] = []
    warnings: list[str] = []
    if profile == "backend":
        py = sys.executable
        venv = src / ".local-ci-venv"
        plan += [("Create isolated Python environment", [py, "-m", "venv", str(venv)], src, 180, None)]
        vpy = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        plan += [("Install backend CI dependencies", [str(vpy), "-m", "pip", "install", "-r", "requirements.txt", "pytest", "pytest-asyncio"], src, 1200, None)]
        ci_env = {"DATABASE_URL": "sqlite:///./_tmp_phase5j_migrations.db",
                  "SECRET_KEY": "ci-migration-test-only-not-a-production-secret",
                  "SECRET_ENCRYPTION_KEY": "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=",
                  "PLUGIN_ALLOW_UNSIGNED": "true"}
        alembic = [str(vpy), "-m", "alembic", "-c", "pavelai/alembic.ini", "upgrade", "head"]
        plan += [("SQLite Alembic migration", alembic, src, 600, ci_env),
                 ("Backend pytest regression suite", [str(vpy), "-m", "pytest", "-q"], src, 1800,
                  {**ci_env, "DATABASE_URL": "sqlite:///./test.db", "SECRET_KEY": "ci-test-only-not-a-production-secret"})]
        if postgres_url:
            plan.append(("PostgreSQL Alembic migration", alembic, src, 600, {**ci_env, "DATABASE_URL": postgres_url}))
        else:
            warnings.append("PostgreSQL migration job skipped: provide --postgres-url for a disposable local PostgreSQL test database.")
        node_file = src / "pavelai/frontend/assets/app.js"
        if node_file.exists():
            plan += [("Dashboard JavaScript ES module syntax", ["node", "--input-type=module", "--check", "<", str(node_file)], src, 120, None)]
            # Redirection is shell syntax; use node's input file through Python to avoid shell=True.
            plan[-1] = ("Dashboard JavaScript ES module syntax", [sys.executable, "-c", "import subprocess,sys; p=subprocess.run(['node','--input-type=module','--check'],stdin=open(sys.argv[1],'rb'));sys.exit(p.returncode)", str(node_file)], src, 120, None)
            plan.append(("Dashboard JavaScript classic syntax", ["node", "--check", str(node_file)], src, 120, None))
        ext = src / "extension"
        if (ext / "package.json").exists():
            plan.append(("Install extension npm dependencies", ["npm", "install", "--no-audit", "--no-fund"], ext, 600, None))
            plan.append(("Extension npm tests", ["npm", "test"], ext, 600, None))
    elif profile == "dashboard":
        plan += [("Dashboard server syntax", ["node", "--check", "server.js"], src, 120, None),
                 ("Dashboard package metadata", ["node", "-e", "JSON.parse(require('fs').readFileSync('package.json','utf8'))"], src, 120, None)]
    elif profile == "desktop":
        plan += [("Install npm dependencies", ["npm", "install", "--prefer-offline", "--no-audit", "--no-fund", "--no-progress"], src, 900, None),
                 ("Desktop workspace integration tests", ["npm", "test"], src, 900, None)]
        if os.name != "nt":
            warnings.append("Windows NSIS build skipped: this host is not Windows.")
        else:
            plan.append(("Build Windows NSIS installer", ["npm", "run", "tauri", "build", "--", "--bundles", "nsis"], src, 3600, None))
    elif profile == "backend-desktop":
        if os.name != "nt":
            warnings.append("Windows nested desktop build skipped: this host is not Windows.")
        plan += [("Install nested desktop dependencies", ["npm", "install"], src, 900, None),
                 ("Build nested Windows NSIS app", ["npm", "run", "tauri", "build", "--", "--bundles", "nsis"], src, 3600, None)]
        warnings.append("macOS universal build is not supported on this Windows host.")
    elif profile == "orchestrator":
        plan.append(("Orchestrator unit tests", [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"], src, 300, None))
    return plan, warnings


def run_profile(profile: str, source: Path, postgres_url: str | None = None,
                provenance: str | None = None) -> dict:
    run_id = str(uuid.uuid4())
    started = now()
    source_label = provenance or str(source)
    record(run_id, profile, source_label, started, None, "running", "Run in progress", [])
    details: list[dict] = []
    warnings: list[str] = []
    try:
        if postgres_url:
            parsed = __import__("urllib.parse", fromlist=["urlparse"]).urlparse(postgres_url)
            if (parsed.hostname not in ("localhost", "127.0.0.1", "::1")
                    or "test" not in (parsed.path or "").lower()
                    or parsed.username or parsed.password):
                raise ValueError("PostgreSQL URL must target localhost and a database name containing 'test'.")
        if profile == "backend" and sys.version_info[:2] != (3, 13):
            warnings.append(f"Python runtime is {sys.version_info.major}.{sys.version_info.minor}; GitHub backend workflow uses Python 3.13 (repo .python-version currently says 3.14.2).")
        if profile in ("backend", "desktop", "backend-desktop", "dashboard"):
            expected = "20" if profile == "backend" else "22"
            try:
                version = subprocess.run(["node", "--version"], env=clean_env(), text=True,
                                         capture_output=True, timeout=10, check=False)
                if version.returncode == 0 and not version.stdout.strip().lstrip("v").startswith(expected + "."):
                    warnings.append(f"Node runtime is {version.stdout.strip()}; the corresponding GitHub workflow uses Node {expected}.")
            except (FileNotFoundError, subprocess.TimeoutExpired):
                warnings.append("Node runtime is not available; JavaScript steps will be marked skipped.")
        source = source.resolve(strict=True)
        if not source.is_dir():
            raise ValueError(f"Source path is not a directory: {source}")
        with tempfile.TemporaryDirectory(prefix=f"pavelai-{profile}-") as tmp:
            snapshot = Path(tmp) / "source"
            copy_source(source, snapshot)
            plan, warnings = command_plan(profile, snapshot, postgres_url)
            for name, args, cwd, timeout, env in plan:
                result = run_step(name, args, cwd, timeout, env)
                details.append(result)
                if result["status"] == "failed":
                    break
        states = {d["status"] for d in details}
        status = "failed" if "failed" in states else ("passed" if details and "skipped" not in states and not warnings else "partial")
    except Exception as exc:
        status, summary = "failed", f"{type(exc).__name__}: {exc}"
        details.append({"name": "Runner", "status": "failed", "reason": summary, "output": ""})
    for warning in warnings:
        details.append({"name": "Note", "status": "skipped", "reason": warning, "output": ""})
    summary = f"{sum(d['status']=='passed' for d in details)} passed, {sum(d['status']=='failed' for d in details)} failed, {sum(d['status']=='skipped' for d in details)} skipped"
    finished = now()
    record(run_id, profile, source_label, started, finished, status, summary, details)
    return {"id": run_id, "profile": profile, "status": status, "summary": summary, "details": details,
            "started": started, "finished": finished}


def monitor_once(client=None) -> list[dict]:
    if client is None:
        from github_local import GitHub, token
        client = GitHub(token())
    results = []
    repositories = client.list_repositories()
    supported = {"Backend_PavelAI": "backend", "Dashboard_PavelAI": "dashboard",
                 "Desktop_App_PavelAI": "desktop", "PavelAI-CI-Orchestrator": "orchestrator"}
    for repo in repositories:
        name, full_name = repo.get("name", ""), repo.get("full_name", "")
        profile = supported.get(name)
        branch = repo.get("default_branch") or "main"
        default_sha = client.commit_sha(full_name, branch)
        if not profile:
            refs = [(branch, default_sha)]
            for pr in client.pull_requests(full_name):
                head = pr.get("head") or {}
                sha = (head.get("sha") or "").strip()
                if sha:
                    refs.append((f"PR #{pr.get('number')}", sha))
            with LOCK, db_conn() as db:
                for ref_name, sha in refs:
                    db.execute("INSERT OR REPLACE INTO refs VALUES (?, ?, ?, ?, ?)",
                               (full_name, ref_name, sha, f"https://github.com/{full_name}/tree/{sha}", now()))
                db.execute("INSERT INTO monitor_events(created,status,message) VALUES (?,?,?)",
                           (now(), "skipped", f"{full_name}: no audited CI profile; branches/PR heads listed but no code executed."))
            results.append({"repo": full_name, "status": "skipped", "reason": "No audited local CI profile exists; ref metadata was recorded and no code was executed."})
            continue
        refs = [(branch, default_sha, profile)]
        for pr in client.pull_requests(full_name):
            head = pr.get("head") or {}
            # Never execute code from a fork automatically.
            if (head.get("repo") or {}).get("full_name", "").lower() != full_name.lower():
                results.append({"repo": full_name, "ref": f"PR #{pr.get('number')}", "status": "skipped", "reason": "Pull request comes from a fork; local execution requires review."})
                continue
            sha = (head.get("sha") or "").strip()
            if sha:
                ref_name = f"pr/{pr['number']}"
                refs.append((ref_name, sha, profile))
                if name == "Backend_PavelAI":
                    paths = client.pull_request_files(full_name, int(pr["number"]))
                    if any(p.startswith("desktop/") for p in paths):
                        refs.append((ref_name + "/desktop", sha, "backend-desktop"))
        for ref_name, sha, selected_profile in refs:
            ref_url = f"https://github.com/{full_name}/tree/{sha}"
            with LOCK, db_conn() as db:
                db.execute("INSERT OR REPLACE INTO refs VALUES (?, ?, ?, ?, ?)",
                           (full_name, ref_name, sha, ref_url, now()))
            with LOCK, db_conn() as db:
                seen = db.execute("SELECT 1 FROM processed WHERE repo=? AND ref_name=? AND sha=?", (full_name, ref_name, sha)).fetchone()
            if seen:
                continue
            output = {"repo": full_name, "ref": ref_name, "sha": sha, "profile": selected_profile}
            try:
                downloaded = False
                with tempfile.TemporaryDirectory(prefix="pavelai-source-") as temp:
                    source = Path(temp) / "snapshot"
                    source.mkdir()
                    client.download_snapshot(full_name, sha, source)
                    downloaded = True
                    profile_source = source / "desktop" if selected_profile == "backend-desktop" else source
                    result = run_profile(selected_profile, profile_source, provenance=f"{full_name}@{ref_name}:{sha}")
                output.update({"status": result["status"], "run_id": result["id"], "summary": result["summary"]})
            except Exception as exc:
                output.update({"status": "failed", "reason": f"{type(exc).__name__}: {exc}"})
            if downloaded:
                with LOCK, db_conn() as db:
                    db.execute("INSERT OR REPLACE INTO processed VALUES (?, ?, ?, ?, ?)",
                               (full_name, ref_name, sha, output["status"], now()))
            results.append(output)
    return results


def rows() -> list[tuple]:
    with db_conn() as db:
        return db.execute("SELECT id,profile,source,started,finished,status,summary,detail FROM runs ORDER BY started DESC LIMIT 200").fetchall()


def repo_refs() -> list[tuple]:
    with db_conn() as db:
        return db.execute("SELECT repo,ref_name,sha,url,seen FROM refs ORDER BY repo,ref_name").fetchall()


def serve(host: str, port: int) -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            data = rows()
            monitored = repo_refs()
            with db_conn() as db:
                events = db.execute("SELECT created,status,message FROM monitor_events ORDER BY id DESC LIMIT 20").fetchall()
            parsed = __import__("urllib.parse", fromlist=["urlparse", "parse_qs"])
            selected = parsed.parse_qs(parsed.urlparse(self.path).query).get("run", [""])[0]
            body = ["<!doctype html><meta charset=utf-8><title>PavelAI Local CI</title><style>body{font:15px system-ui;max-width:1100px;margin:2rem auto;background:#111827;color:#eee}table{width:100%;border-collapse:collapse}td,th{padding:.6rem;border-bottom:1px solid #444;text-align:left}.passed{color:#65d892}.failed{color:#ff7373}.partial{color:#ffd166}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#202938;padding:1rem}</style><h1>PavelAI Local CI</h1><p>Lokale Läufe; GitHub Actions werden nicht verändert.</p><h2>Repositories and latest refs</h2><table><tr><th>Repository</th><th>Branch / PR</th><th>Commit</th><th>Last seen UTC</th></tr>"]
            for repo, ref_name, sha, url, seen in monitored:
                body.append(f"<tr><td>{html.escape(repo)}</td><td>{html.escape(ref_name)}</td><td><a href='{html.escape(url)}'>{html.escape(sha[:12])}</a></td><td>{html.escape(seen)}</td></tr>")
            body.append("</table><h2>Monitor events</h2><table><tr><th>Time UTC</th><th>Status</th><th>Message</th></tr>")
            for created, status, message in events:
                body.append(f"<tr><td>{html.escape(created)}</td><td class='{html.escape(status)}'>{html.escape(status)}</td><td>{html.escape(message)}</td></tr>")
            body.append("</table><h2>Test runs</h2><table><tr><th>Start</th><th>Profile</th><th>Source / commit</th><th>Status</th><th>Summary</th><th>ID</th></tr>")
            for run_id, profile, source, started, finished, status, summary, detail in data:
                body.append(f"<tr><td>{html.escape(started)}</td><td>{html.escape(profile)}</td><td>{html.escape(source)}</td><td class='{html.escape(status)}'>{html.escape(status)}</td><td>{html.escape(summary)}</td><td><a href='/?run={html.escape(run_id)}'>{html.escape(run_id[:8])}</a></td></tr>")
                if selected == run_id:
                    body.append(f"<tr><td colspan=6><pre>{html.escape(json.dumps(json.loads(detail), ensure_ascii=False, indent=2))}</pre></td></tr>")
            body.append("</table>")
            raw = "".join(body).encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
        def log_message(self, fmt, *args):
            print("Local dashboard: " + (fmt % args))
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("Dashboard may bind only to localhost.")
    print(f"Dashboard: http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="Run a CI profile in a disposable copy")
    run.add_argument("profile", choices=PROFILES)
    run.add_argument("--source", type=Path, required=True, help="Existing local repository or subproject path")
    run.add_argument("--postgres-url", help="Disposable local test DB URL; never use production data")
    sub.add_parser("status", help="Print recent local run history as JSON")
    web = sub.add_parser("dashboard", help="Serve a local-only run dashboard")
    web.add_argument("--host", default="127.0.0.1"); web.add_argument("--port", type=int, default=8765)
    sub.add_parser("setup-token", help="Store a read-only GitHub token protected by Windows DPAPI")
    sub.add_parser("monitor-once", help="Discover changed commits/PRs, test new snapshots, and exit")
    args = parser.parse_args()
    if args.action == "run":
        result = run_profile(args.profile, args.source, args.postgres_url)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "passed" else 1
    if args.action == "status":
        print(json.dumps([{"id": r[0], "profile": r[1], "source": r[2], "started": r[3], "finished": r[4], "status": r[5], "summary": r[6], "details": json.loads(r[7])} for r in rows()], ensure_ascii=False, indent=2))
        return 0
    if args.action == "setup-token":
        from github_local import token
        token(prompt=True)
        print("GitHub token stored encrypted for this Windows user. Token value was not displayed.")
        return 0
    if args.action == "monitor-once":
        try:
            result = monitor_once()
        except Exception as exc:
            safe_message = f"{type(exc).__name__}: {exc}"
            with LOCK, db_conn() as db:
                db.execute("INSERT INTO monitor_events(created,status,message) VALUES (?,?,?)",
                           (now(), "failed", safe_message))
            result = [{"status": "failed", "reason": safe_message}]
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if any(x["status"] == "failed" for x in result) else 0
    serve(args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
