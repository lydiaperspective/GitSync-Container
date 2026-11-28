from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import quote, urlparse

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from .pods import router as pods_router

DATA = Path(os.environ.get("DATA_DIR", "./data")).resolve()
BACKUPS = DATA / "backups"
DB = DATA / "gitsync.sqlite3"
API = "https://api.github.com"
TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
DEFAULT_INTERVAL = max(1, int(os.environ.get("SYNC_INTERVAL_MINUTES", "60")))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gitsync")
_lock = threading.RLock()
_jobs: dict[tuple[int, str], threading.Thread] = {}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    BACKUPS.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS repositories (
          id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT NOT NULL, name TEXT NOT NULL,
          mode TEXT NOT NULL DEFAULT 'history', interval_minutes INTEGER,
          sync_source INTEGER NOT NULL DEFAULT 1, sync_release INTEGER NOT NULL DEFAULT 1,
          enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'idle',
          progress INTEGER NOT NULL DEFAULT 0, last_sync TEXT, last_error TEXT,
          last_source_sync TEXT, last_release_sync TEXT, created_at TEXT NOT NULL,
          UNIQUE(owner,name));
        CREATE TABLE IF NOT EXISTS logs (
          id INTEGER PRIMARY KEY AUTOINCREMENT, repo_id INTEGER, kind TEXT NOT NULL,
          level TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL,
          FOREIGN KEY(repo_id) REFERENCES repositories(id) ON DELETE CASCADE);
        """)
        con.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('interval_minutes',?)", (str(DEFAULT_INTERVAL),))


class RepoIn(BaseModel):
    url: str
    mode: Literal["history", "source"] = "history"
    interval_minutes: int | None = Field(default=None, ge=1, le=525600)
    sync_source: bool = True
    sync_release: bool = True

    @field_validator("url")
    @classmethod
    def valid_repo(cls, value: str) -> str:
        value = value.strip()
        m = re.fullmatch(r"(?:https?://github\.com/)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", value)
        if not m or m.group(1) in {"", ".", ".."} or m.group(2) in {"", ".", ".."}:
            raise ValueError("Enter a GitHub repository URL or owner/name")
        return f"{m.group(1)}/{m.group(2)}"


class RepoUpdate(BaseModel):
    mode: Literal["history", "source"] | None = None
    interval_minutes: int | None = Field(default=None, ge=1, le=525600)
    sync_source: bool | None = None
    sync_release: bool | None = None
    enabled: bool | None = None


class SettingsIn(BaseModel):
    interval_minutes: int = Field(ge=1, le=525600)


def log_event(repo_id: int | None, kind: str, level: str, message: str) -> None:
    with db() as con:
        con.execute("INSERT INTO logs(repo_id,kind,level,message,created_at) VALUES(?,?,?,?,?)",
                    (repo_id, kind, level, message[:2000], utcnow()))
    getattr(log, "error" if level == "error" else "info")("%s [%s] %s", kind, repo_id, message)


def github_headers() -> dict[str, str]:
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "GitSync-Container"}
    if TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    return h


def request(url: str, *, stream: bool = False) -> httpx.Response:
    try:
        response = httpx.get(url, headers=github_headers(), follow_redirects=True, timeout=90)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"GitHub request failed: {exc}") from exc
    if response.status_code == 403 and ("rate limit" in response.text.lower() or response.headers.get("x-ratelimit-remaining") == "0"):
        reset = response.headers.get("x-ratelimit-reset")
        wait = f" Retry after {datetime.fromtimestamp(int(reset), timezone.utc).isoformat()}." if reset and reset.isdigit() else ""
        raise RuntimeError("GitHub API rate limit reached." + wait)
    if response.status_code == 404:
        raise RuntimeError("Repository or release not found. Check the URL and token access.")
    if response.status_code >= 400:
        raise RuntimeError(f"GitHub returned HTTP {response.status_code}: {response.text[:300]}")
    return response


def safe_replace(stage: Path, target: Path) -> None:
    backup = target.with_name(target.name + ".previous")
    if backup.exists():
        shutil.rmtree(backup)
    if target.exists():
        target.rename(backup)
    try:
        stage.rename(target)
    except Exception:
        if backup.exists() and not target.exists():
            backup.rename(target)
        raise
    if backup.exists():
        shutil.rmtree(backup)


def sync_history(repo: sqlite3.Row, dest: Path) -> None:
    url = f"https://github.com/{repo['owner']}/{repo['name']}.git"
    if TOKEN:
        url = f"https://x-access-token:{quote(TOKEN, safe='')}@github.com/{repo['owner']}/{repo['name']}.git"
    if dest.exists():
        subprocess.run(["git", "-C", str(dest), "remote", "set-url", "origin", url], check=True, capture_output=True, text=True, timeout=30)
        subprocess.run(["git", "-C", str(dest), "fetch", "--all", "--tags", "--prune"], check=True, capture_output=True, text=True, timeout=900)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "--mirror", url, str(dest)], check=True, capture_output=True, text=True, timeout=900)


def sync_source(repo: sqlite3.Row, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = f"{API}/repos/{repo['owner']}/{repo['name']}/zipball"
    response = request(url)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "source"
        stage.mkdir()
        try:
            with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
                for info in archive.infolist():
                    item = PurePosixPath(info.filename)
                    # Drop GitHub's generated root directory and reject traversal/symlinks.
                    parts = item.parts[1:]
                    if not parts:
                        continue
                    if item.is_absolute() or ".." in parts or info.is_dir():
                        if ".." in parts or item.is_absolute():
                            raise RuntimeError("GitHub source archive contains an unsafe path")
                        continue
                    mode = info.external_attr >> 16
                    if mode & 0o170000 == 0o120000:
                        raise RuntimeError("Symbolic links are not accepted in source archives")
                    target = stage.joinpath(*parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as src, target.open("wb") as dstfile:
                        shutil.copyfileobj(src, dstfile)
        except zipfile.BadZipFile as exc:
            raise RuntimeError("GitHub returned an invalid source archive") from exc
        if not any(stage.iterdir()):
            raise RuntimeError("The source archive was empty")
        safe_replace(stage, dest)


def sync_release(repo: sqlite3.Row, dest: Path) -> None:
    response = request(f"{API}/repos/{repo['owner']}/{repo['name']}/releases/latest")
    release = response.json()
    assets = release.get("assets", [])
    if not assets:
        raise RuntimeError(f"Latest release {release.get('tag_name', '')} has no downloadable assets")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "assets"
        stage.mkdir()
        seen: set[str] = set()
        for asset in assets:
            name = Path(asset.get("name", "")).name
            if not name or name in {".", ".."} or name in seen or "/" in asset.get("name", "") or "\\" in asset.get("name", ""):
                raise RuntimeError("Release contains an unsafe or duplicate asset filename")
            seen.add(name)
            download = asset.get("browser_download_url")
            if not download:
                raise RuntimeError(f"Release asset {name} has no download URL")
            data = request(download).content
            if asset.get("size") is not None and len(data) != asset["size"]:
                raise RuntimeError(f"Incomplete download for release asset {name}")
            (stage / name).write_bytes(data)
        (stage / "release.json").write_text(json.dumps({"tag": release.get("tag_name"), "name": release.get("name"), "published_at": release.get("published_at"), "assets": sorted(seen)}, indent=2))
        safe_replace(stage, dest)


def sync_one(repo_id: int, kind: str) -> None:
    key = (repo_id, kind)
    try:
        with db() as con:
            repo = con.execute("SELECT * FROM repositories WHERE id=?", (repo_id,)).fetchone()
        if not repo:
            return
        target_base = BACKUPS / repo["owner"] / repo["name"]
        if kind == "source":
            target = target_base / "source" if repo["mode"] == "source" else target_base / "source-folder"
            if repo["mode"] == "history":
                log_event(repo_id, kind, "info", "Source-only folder mode is disabled while full history mode is selected")
                return
            with db() as con: con.execute("UPDATE repositories SET status='syncing source',progress=10 WHERE id=?", (repo_id,))
            sync_source(repo, target)
            with db() as con: con.execute("UPDATE repositories SET last_source_sync=?,progress=100 WHERE id=?", (utcnow(), repo_id))
        elif kind == "repository":
            with db() as con: con.execute("UPDATE repositories SET status='syncing repository',progress=10 WHERE id=?", (repo_id,))
            if repo["mode"] == "history":
                sync_history(repo, target_base / "git-mirror.git")
            else:
                sync_source(repo, target_base / "source")
            with db() as con: con.execute("UPDATE repositories SET last_source_sync=?,progress=100 WHERE id=?", (utcnow(), repo_id))
        else:
            with db() as con: con.execute("UPDATE repositories SET status='syncing release',progress=10 WHERE id=?", (repo_id,))
            sync_release(repo, target_base / "releases" / "latest")
            with db() as con: con.execute("UPDATE repositories SET last_release_sync=?,progress=100 WHERE id=?", (utcnow(), repo_id))
        log_event(repo_id, kind, "info", "Sync completed successfully")
    except Exception as exc:
        log_event(repo_id, kind, "error", str(exc))
        with db() as con:
            con.execute("UPDATE repositories SET last_error=?,progress=0 WHERE id=?", (str(exc)[:1000], repo_id))
    finally:
        with db() as con:
            row = con.execute("SELECT status FROM repositories WHERE id=?", (repo_id,)).fetchone()
            if row and row["status"].startswith("syncing"):
                con.execute("UPDATE repositories SET status='idle' WHERE id=?", (repo_id,))
        with _lock:
            _jobs.pop(key, None)


def queue_sync(repo_id: int, kind: str) -> None:
    key = (repo_id, kind)
    with _lock:
        if key in _jobs and _jobs[key].is_alive():
            raise HTTPException(409, f"{kind} sync is already running")
        thread = threading.Thread(target=sync_one, args=key, daemon=True)
        _jobs[key] = thread
        thread.start()


def scheduler(stop: threading.Event) -> None:
    while not stop.wait(15):
        now = time.time()
        with db() as con:
            rows = con.execute("SELECT * FROM repositories WHERE enabled=1").fetchall()
            setting = con.execute("SELECT value FROM settings WHERE key='interval_minutes'").fetchone()
        global_interval = int(setting["value"]) if setting else DEFAULT_INTERVAL
        for repo in rows:
            interval = repo["interval_minutes"] or global_interval
            for kind, enabled, last in (("repository", repo["sync_source"], repo["last_source_sync"]), ("release", repo["sync_release"], repo["last_release_sync"])):
                if not enabled:
                    continue
                try:
                    due = not last or (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds() >= interval * 60
                except ValueError:
                    due = True
                if due:
                    with _lock:
                        busy = any(rid == repo["id"] and thread.is_alive() for (rid, _), thread in _jobs.items())
                    if not busy:
                        try: queue_sync(repo["id"], kind)
                        except HTTPException: pass


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    stop = threading.Event()
    worker = threading.Thread(target=scheduler, args=(stop,), daemon=True)
    worker.start()
    yield
    stop.set()
    worker.join(timeout=2)

app = FastAPI(title="GitSync Container", version="1.1.0", lifespan=lifespan)
app.include_router(pods_router)


def repo_dict(row: sqlite3.Row) -> dict:
    result = dict(row)
    for key in ("enabled", "sync_source", "sync_release"):
        result[key] = bool(result[key])
    return result


@app.get("/api/repos")
def list_repos():
    with db() as con: rows = con.execute("SELECT * FROM repositories ORDER BY owner,name").fetchall()
    return [repo_dict(row) for row in rows]


@app.post("/api/repos", status_code=201)
def add_repo(payload: RepoIn):
    owner, name = payload.url.split("/")
    try:
        with db() as con:
            cur = con.execute("INSERT INTO repositories(owner,name,mode,interval_minutes,sync_source,sync_release,created_at) VALUES(?,?,?,?,?,?,?)",
                (owner, name, payload.mode, payload.interval_minutes, int(payload.sync_source), int(payload.sync_release), utcnow()))
            rid = cur.lastrowid
            con.execute("INSERT INTO logs(repo_id,kind,level,message,created_at) VALUES(?,?,?,?,?)", (rid,"system","info","Repository added",utcnow()))
            return repo_dict(con.execute("SELECT * FROM repositories WHERE id=?", (rid,)).fetchone())
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Repository is already in your list")


@app.patch("/api/repos/{repo_id}")
def update_repo(repo_id: int, payload: RepoUpdate):
    values = payload.model_dump(exclude_unset=True)
    if not values: raise HTTPException(400, "No changes supplied")
    if values.get("interval_minutes") is None and "interval_minutes" in values: pass
    sql = ",".join(f"{key}=?" for key in values)
    args = [int(v) if isinstance(v, bool) else v for v in values.values()]
    with db() as con:
        cur = con.execute(f"UPDATE repositories SET {sql} WHERE id=?", (*args, repo_id))
        if not cur.rowcount: raise HTTPException(404, "Repository not found")
        return repo_dict(con.execute("SELECT * FROM repositories WHERE id=?", (repo_id,)).fetchone())


@app.delete("/api/repos/{repo_id}", status_code=204)
def delete_repo(repo_id: int):
    with _lock:
        if any(rid == repo_id and t.is_alive() for (rid, _), t in _jobs.items()): raise HTTPException(409, "Wait for sync to finish before removing this repository")
    with db() as con:
        row = con.execute("SELECT owner,name FROM repositories WHERE id=?", (repo_id,)).fetchone()
        if not row: raise HTTPException(404, "Repository not found")
        con.execute("DELETE FROM repositories WHERE id=?", (repo_id,))
    return None


@app.post("/api/repos/{repo_id}/sync/{kind}", status_code=202)
def trigger_sync(repo_id: int, kind: Literal["repository", "release", "all"]):
    with db() as con: row = con.execute("SELECT * FROM repositories WHERE id=?", (repo_id,)).fetchone()
    if not row: raise HTTPException(404, "Repository not found")
    # Keep repository and release settings independent for both automatic and manual sync.
    if kind == "all":
        kinds = (["repository"] if row["sync_source"] else []) + (["release"] if row["sync_release"] else [])
    elif kind == "repository":
        if not row["sync_source"]:
            raise HTTPException(409, "Repository backup is disabled for this repository")
        kinds = ["repository"]
    else:
        if not row["sync_release"]:
            raise HTTPException(409, "Release syncing is disabled for this repository")
        kinds = ["release"]
    if not kinds:
        raise HTTPException(400, "Both sync types are disabled")
    for item in kinds:
        queue_sync(repo_id, item)
    return {"queued": kinds}


@app.get("/api/repos/{repo_id}/logs")
def repo_logs(repo_id: int, limit: int = 100):
    with db() as con:
        if not con.execute("SELECT id FROM repositories WHERE id=?", (repo_id,)).fetchone(): raise HTTPException(404, "Repository not found")
        rows = con.execute("SELECT * FROM logs WHERE repo_id=? ORDER BY id DESC LIMIT ?", (repo_id, max(1,min(limit,500)))).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/settings")
def get_settings():
    with db() as con: row = con.execute("SELECT value FROM settings WHERE key='interval_minutes'").fetchone()
    return {"interval_minutes": int(row["value"]), "token_configured": bool(TOKEN)}


@app.put("/api/settings")
def set_settings(payload: SettingsIn):
    with db() as con: con.execute("INSERT INTO settings(key,value) VALUES('interval_minutes',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(payload.interval_minutes),))
    return {"interval_minutes": payload.interval_minutes, "token_configured": bool(TOKEN)}


app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


@app.get("/pods")
def pods_page():
    return FileResponse(Path(__file__).parent / "static" / "pods.html")


@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")
