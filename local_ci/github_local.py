"""Read-only GitHub discovery and immutable commit snapshots for local CI."""
from __future__ import annotations

import getpass
import json
import os
from pathlib import Path
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

API = "https://api.github.com"
OWNER = "pegharam"
APPDATA = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local")) / "PavelAI-Local-CI"
TOKEN_FILE = APPDATA / "github-token.dpapi"
SAFE_ENV_TEMPLATES = {".env.example", ".env.sample", ".env.template"}


def sensitive_path(relative: str) -> bool:
    parts = [part.lower() for part in Path(relative).parts]
    name = parts[-1] if parts else ""
    if any(part in {".ssh", ".aws"} for part in parts):
        return True
    if name.startswith(".env") and name not in SAFE_ENV_TEMPLATES:
        return True
    if name in {".npmrc", ".pypirc", ".netrc", "id_rsa", "id_ed25519", "credentials", "credentials.json", "secrets.json"}:
        return True
    return name.endswith((".pem", ".p12", ".pfx", ".key", ".sqlite", ".sqlite3", ".db"))


def _dpapi(data: bytes, decrypt: bool) -> bytes:
    if os.name != "nt":
        raise RuntimeError("Local GitHub token storage is currently supported only on Windows (DPAPI).")
    import ctypes
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]
    def blob(raw: bytes):
        buf = (ctypes.c_ubyte * len(raw)).from_buffer_copy(raw)
        return Blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), buf
    source, source_buf = blob(data)
    target = Blob()
    if decrypt:
        ok = ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 0x1, ctypes.byref(target))
    else:
        ok = ctypes.windll.crypt32.CryptProtectData(ctypes.byref(source), "PavelAI local CI", None, None, None, 0x1, ctypes.byref(target))
    if not ok:
        raise OSError("Windows DPAPI operation failed")
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(target.pbData)


def token(*, prompt: bool = False) -> str:
    if prompt:
        value = getpass.getpass("Read-only GitHub token (input hidden): ").strip()
        if not value:
            raise RuntimeError("No GitHub token entered.")
        # Verify access before persisting; report only safe repository names.
        client = GitHub(value)
        accessible = client.list_repositories()
        expected = {"Backend_PavelAI", "Dashboard_PavelAI", "Desktop_App_PavelAI", "PavelAI-CI-Orchestrator"}
        found = {r.get("name", "") for r in accessible}
        missing = expected - found
        if missing:
            raise RuntimeError("Token cannot discover all expected PavelAI repositories (" + ", ".join(sorted(missing)) + "); no credential was saved.")
        for repo in sorted(expected):
            full_name = OWNER + "/" + repo
            client.json(f"/repos/{full_name}/contents/")
            client.pull_requests(full_name)
        APPDATA.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_bytes(_dpapi(value.encode(), False))
        return value
    if not TOKEN_FILE.exists():
        raise RuntimeError("No protected GitHub token configured. Run `python runner.py setup-token`.")
    return _dpapi(TOKEN_FILE.read_bytes(), True).decode()


class GitHub:
    def __init__(self, value: str):
        self._token = value

    def request(self, path: str, accept: str = "application/vnd.github+json"):
        req = urllib.request.Request(API + path, headers={
            "Accept": accept, "Authorization": "Bearer " + self._token,
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "PavelAI-local-ci"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read(), resp.headers
        except urllib.error.HTTPError as err:
            # Never include response body, headers, or token in local logs.
            raise RuntimeError(f"GitHub API request failed with HTTP {err.code} for {path.split('?')[0]}") from None
        except (urllib.error.URLError, TimeoutError) as err:
            raise RuntimeError(f"GitHub API request failed ({type(err).__name__})") from None

    def json(self, path: str):
        raw, headers = self.request(path)
        return json.loads(raw), headers

    def paged(self, path: str) -> list[dict]:
        result = []
        current = path
        for _ in range(20):
            data, headers = self.json(current)
            if not isinstance(data, list):
                raise RuntimeError("Unexpected GitHub API list response")
            result.extend(data)
            link = headers.get("Link", "")
            next_url = next((part.split(";", 1)[0].strip()[1:-1]
                             for part in link.split(",") if 'rel="next"' in part), None)
            if not next_url:
                return result
            if not next_url.startswith(API + "/"):
                raise RuntimeError("GitHub pagination returned an unexpected host")
            current = next_url[len(API):]
        raise RuntimeError("GitHub response exceeded the 20-page safety limit")

    def list_repositories(self) -> list[dict]:
        repos = self.paged("/user/repos?type=owner&sort=pushed&per_page=100")
        return [r for r in repos if r.get("owner", {}).get("login", "").lower() == OWNER.lower()
                and "pavelai" in r.get("name", "").lower() and not r.get("archived")]

    def commit_sha(self, full_name: str, ref: str) -> str:
        data, _ = self.json(f"/repos/{full_name}/commits/{urllib.parse.quote(ref, safe='')}")
        return data["sha"]

    def pull_requests(self, full_name: str) -> list[dict]:
        return self.paged(f"/repos/{full_name}/pulls?state=open&per_page=100")

    def pull_request_files(self, full_name: str, number: int) -> list[str]:
        files = self.paged(f"/repos/{full_name}/pulls/{number}/files?per_page=100")
        return [f.get("filename", "") for f in files]

    def download_snapshot(self, full_name: str, sha: str, destination: Path) -> None:
        raw, _ = self.request(f"/repos/{full_name}/zipball/{sha}", "application/vnd.github+json")
        max_bytes = 700 * 1024 * 1024
        if len(raw) > max_bytes:
            raise RuntimeError(f"Snapshot exceeds safety size limit ({max_bytes} bytes)")
        root = destination.resolve()
        with zipfile.ZipFile(__import__("io").BytesIO(raw)) as archive:
            members = archive.infolist()
            if sum(m.file_size for m in members) > max_bytes:
                raise RuntimeError("Expanded GitHub snapshot exceeds safety size limit")
            prefix = members[0].filename.split("/", 1)[0] + "/" if members else ""
            for item in members:
                rel = item.filename[len(prefix):] if item.filename.startswith(prefix) else item.filename
                if not rel:
                    continue
                if sensitive_path(rel):
                    continue
                target = (root / rel).resolve()
                if target != root and root not in target.parents:
                    raise RuntimeError("Unsafe path detected in GitHub source archive")
                mode = (item.external_attr >> 16) & 0xFFFF
                if mode & 0o170000 == 0o120000:
                    continue
                if item.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(item) as src, target.open("wb") as dst:
                        while chunk := src.read(1024 * 1024):
                            dst.write(chunk)


def discovered_targets(client: GitHub) -> list[dict]:
    targets = []
    for repo in client.list_repositories():
        name = repo["name"]
        profile = {
            "Backend_PavelAI": "backend", "Dashboard_PavelAI": "dashboard",
            "Desktop_App_PavelAI": "desktop", "PavelAI-CI-Orchestrator": "orchestrator",
        }.get(name)
        if profile:
            branch = repo.get("default_branch") or "main"
            targets.append({"repo": repo["full_name"], "branch": branch, "profile": profile,
                            "sha": repo.get("default_branch_commit", {}).get("sha")})
    return targets
