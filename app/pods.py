from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml
from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

DATA = Path(os.environ.get("DATA_DIR", "/data")).resolve()
BACKUPS = DATA / "backups"
PODS = Path(os.environ.get("PODS_DIR", "/var/lydsrv/Pods")).resolve()
DB = DATA / "gitsync.sqlite3"
PODMAN_HOST = os.environ.get("PODMAN_HOST", "unix:///run/podman/podman.sock")
PODMAN = os.environ.get("PODMAN_CMD", "podman")
COMPOSE = os.environ.get("PODMAN_COMPOSE_CMD", "podman-compose")
ADMIN_USER = os.environ.get("GITSYNC_ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("GITSYNC_ADMIN_PASSWORD", "")
security = HTTPBasic(auto_error=False)
router = APIRouter(prefix="/api/pods", tags=["Pod management"])
COMPOSE_NAMES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
STACK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")


def require_admin(credentials: HTTPBasicCredentials | None = Depends(security)) -> str:
    if not ADMIN_PASSWORD:
        raise HTTPException(503, "Pod management is locked. Set GITSYNC_ADMIN_PASSWORD and restart GitSync.")
    if credentials is None or not (
        hmac.compare_digest(credentials.username, ADMIN_USER)
        and hmac.compare_digest(credentials.password, ADMIN_PASSWORD)
    ):
        raise HTTPException(401, "Pod management authentication required", headers={"WWW-Authenticate": "Basic"})
    return credentials.username


def command(args: list[str], cwd: Path | None = None, timeout: int = 900) -> str:
    env = os.environ.copy()
    env["CONTAINER_HOST"] = PODMAN_HOST
    try:
        result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise HTTPException(503, f"Required command is unavailable: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(504, f"Command timed out: {' '.join(args[:3])}") from exc
    if result.returncode:
        message = (result.stderr or result.stdout or "Command failed").strip()
        raise HTTPException(502, message[-4000:])
    return result.stdout.strip()


def stack_path(name: str, create: bool = False) -> Path:
    if not STACK_RE.fullmatch(name) or name in {".", ".."}:
        raise HTTPException(400, "Invalid stack name")
    path = PODS / name
    if path.is_symlink():
        raise HTTPException(400, "Stack directory cannot be a symlink")
    if create:
        path.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.resolve().parent != PODS:
        raise HTTPException(400, "Stack path escapes the Pods directory")
    return path


def compose_path(folder: Path) -> Path | None:
    for name in COMPOSE_NAMES:
        candidate = folder / name
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


def compose_command(folder: Path, action: str, compose_file: Path | None = None) -> str:
    file = compose_file or compose_path(folder)
    if not file or not file.is_file():
        raise HTTPException(400, "No compose file found in this stack")
    project = folder.name
    base = [COMPOSE, "-f", str(file), "-p", project]
    actions = {
        "up": ["up", "-d", "--build"],
        "down": ["down"],
        "start": ["start"],
        "stop": ["stop"],
        "restart": ["restart"],
    }
    if action not in actions:
        raise HTTPException(400, "Unsupported stack action")
    return command(base + actions[action], cwd=folder)


def safe_relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not value or path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise HTTPException(400, f"Unsafe relative path: {value}")
    if "\\" in value or "\x00" in value:
        raise HTTPException(400, f"Unsafe relative path: {value}")
    return path


def repo_info(owner: str, repo: str) -> tuple[dict[str, Any], Path]:
    if not REPO_RE.fullmatch(owner) or not REPO_RE.fullmatch(repo) or owner in {".", ".."} or repo in {".", ".."}:
        raise HTTPException(400, "Invalid repository")
    with sqlite3.connect(DB) as con:
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT owner,name,mode FROM repositories WHERE owner=? AND name=?", (owner, repo)).fetchone()
    if not row:
        raise HTTPException(404, "Repository is not registered in GitSync")
    base = BACKUPS / owner / repo
    if row["mode"] == "source":
        source = base / "source"
        if not source.is_dir():
            raise HTTPException(404, "No synced source folder exists yet. Run repository sync first.")
        return dict(row), source
    mirror = base / "git-mirror.git"
    if not mirror.is_dir():
        raise HTTPException(404, "No Git mirror exists yet. Run repository sync first.")
    return dict(row), mirror


@contextmanager
def with_source(owner: str, repo: str):
    info, path = repo_info(owner, repo)
    if info["mode"] == "source":
        yield path
        return
    with tempfile.TemporaryDirectory(prefix="gitsync-push-") as temp:
        worktree = Path(temp) / "repo"
        command(["git", "clone", "--shared", str(path), str(worktree)], timeout=300)
        yield worktree


def list_source_files(source: Path) -> list[dict[str, Any]]:
    items = []
    for item in sorted(source.rglob("*")):
        if item.is_symlink() or not item.is_file():
            continue
        rel = item.relative_to(source).as_posix()
        try:
            size = item.stat().st_size
        except OSError:
            continue
        items.append({"path": rel, "size": size})
        if len(items) > 10000:
            raise HTTPException(413, "Repository has more than 10,000 files; narrow the source before pushing")
    return items


def source_file(source: Path, relative: str) -> Path:
    rel = safe_relative(relative)
    candidate = source.joinpath(*rel.parts)
    if candidate.is_symlink() or not candidate.is_file():
        raise HTTPException(400, f"Selected source file is missing or unsafe: {relative}")
    resolved = candidate.resolve()
    if source.resolve() not in resolved.parents:
        raise HTTPException(400, f"Selected path escapes repository: {relative}")
    return resolved


def target_file(target: Path, relative: str) -> Path:
    rel = safe_relative(relative)
    candidate = target.joinpath(*rel.parts)
    parent = candidate.parent
    cursor = target
    for part in rel.parts[:-1]:
        cursor = cursor / part
        if cursor.is_symlink():
            raise HTTPException(400, f"Target path contains a symlink: {relative}")
    if candidate.is_symlink():
        raise HTTPException(400, f"Target file is a symlink: {relative}")
    if target.exists() and target.resolve() not in candidate.resolve(strict=False).parents:
        raise HTTPException(400, f"Target path escapes stack: {relative}")
    return candidate


class PushRequest(BaseModel):
    owner: str
    repo: str
    stack: str
    selected_paths: list[str] = Field(min_length=1, max_length=1000)
    exception_paths: list[str] = Field(default_factory=list, max_length=1000)


class FileRequest(BaseModel):
    content: str = Field(max_length=2_000_000)


class StructuredCompose(BaseModel):
    document: dict[str, Any]


@router.get("/status")
def pod_status(_: str = Depends(require_admin)):
    containers_raw = command([PODMAN, "--remote", "ps", "--all", "--format", "json"])
    pods_raw = command([PODMAN, "--remote", "pod", "ps", "--format", "json"])
    try:
        containers = json.loads(containers_raw or "[]")
        pods = json.loads(pods_raw or "[]")
    except json.JSONDecodeError as exc:
        raise HTTPException(502, "Podman returned invalid JSON") from exc
    return {"containers": containers, "pods": pods}



ENTITY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


@router.post("/workloads/pods/{pod_id}/action/{action}")
def pod_action(pod_id: str, action: Literal["start", "stop", "restart"], _: str = Depends(require_admin)):
    if not ENTITY_RE.fullmatch(pod_id):
        raise HTTPException(400, "Invalid Podman pod identifier")
    output = command([PODMAN, "--remote", "pod", action, pod_id])
    return {"success": True, "action": action, "output": output[-2000:]}


@router.post("/workloads/containers/{container_id}/action/{action}")
def container_action(container_id: str, action: Literal["start", "stop", "restart"], _: str = Depends(require_admin)):
    if not ENTITY_RE.fullmatch(container_id):
        raise HTTPException(400, "Invalid Podman container identifier")
    output = command([PODMAN, "--remote", action, container_id])
    return {"success": True, "action": action, "output": output[-2000:]}


@router.get("/stacks")
def list_stacks(_: str = Depends(require_admin)):
    PODS.mkdir(parents=True, exist_ok=True)
    result = []
    for folder in sorted(PODS.iterdir()):
        if not folder.is_dir() or folder.is_symlink():
            continue
        compose = compose_path(folder)
        if compose:
            result.append({"name": folder.name, "compose_file": compose.name, "has_env": (folder / ".env").is_file()})
    return result


@router.get("/stacks/{stack}/compose")
def read_compose(stack: str, _: str = Depends(require_admin)):
    folder = stack_path(stack)
    file = compose_path(folder)
    if not file:
        raise HTTPException(404, "Compose file not found")
    content = file.read_text(encoding="utf-8")
    try:
        document = yaml.safe_load(content) or {}
    except yaml.YAMLError as exc:
        raise HTTPException(422, f"Compose YAML is invalid: {exc}") from exc
    return {"filename": file.name, "content": content, "document": document}


@router.put("/stacks/{stack}/compose")
def write_compose(stack: str, payload: FileRequest, _: str = Depends(require_admin)):
    folder = stack_path(stack)
    file = compose_path(folder)
    if not file:
        raise HTTPException(404, "Compose file not found")
    try:
        parsed = yaml.safe_load(payload.content)
    except yaml.YAMLError as exc:
        raise HTTPException(422, f"Compose YAML is invalid: {exc}") from exc
    if not isinstance(parsed, dict) or not isinstance(parsed.get("services"), dict) or not parsed["services"]:
        raise HTTPException(422, "Compose file must contain a non-empty services mapping")
    file.write_text(payload.content, encoding="utf-8")
    return {"saved": True, "filename": file.name}


@router.put("/stacks/{stack}/compose/structured")
def write_structured_compose(stack: str, payload: StructuredCompose, _: str = Depends(require_admin)):
    folder = stack_path(stack)
    file = compose_path(folder)
    if not file:
        raise HTTPException(404, "Compose file not found")
    if not isinstance(payload.document.get("services"), dict) or not payload.document["services"]:
        raise HTTPException(422, "Compose document must contain a non-empty services mapping")
    file.write_text(yaml.safe_dump(payload.document, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return {"saved": True, "filename": file.name}


@router.get("/stacks/{stack}/env")
def read_env(stack: str, _: str = Depends(require_admin)):
    folder = stack_path(stack)
    file = folder / ".env"
    if not file.is_file() or file.is_symlink():
        raise HTTPException(404, ".env file not found")
    return {"content": file.read_text(encoding="utf-8")}


@router.put("/stacks/{stack}/env")
def write_env(stack: str, payload: FileRequest, _: str = Depends(require_admin)):
    folder = stack_path(stack)
    file = folder / ".env"
    if file.is_symlink():
        raise HTTPException(400, ".env cannot be a symlink")
    file.write_text(payload.content, encoding="utf-8")
    return {"saved": True}


@router.post("/stacks/{stack}/action/{action}")
def stack_action(stack: str, action: Literal["up", "down", "start", "stop", "restart"], _: str = Depends(require_admin)):
    folder = stack_path(stack)
    output = compose_command(folder, action)
    return {"success": True, "action": action, "output": output[-4000:]}


@router.get("/sources/{owner}/{repo}/files")
def source_files(owner: str, repo: str, _: str = Depends(require_admin)):
    with with_source(owner, repo) as source:
        return {"files": list_source_files(source)}


@router.post("/push")
def push_to_pods(payload: PushRequest, _: str = Depends(require_admin)):
    folder = stack_path(payload.stack, create=True)
    selected = list(dict.fromkeys(payload.selected_paths))
    exceptions = {str(safe_relative(p)).rstrip("/") for p in payload.exception_paths}
    if not selected:
        raise HTTPException(400, "Select at least one file to push")
    with with_source(payload.owner, payload.repo) as source:
        files = {item["path"] for item in list_source_files(source)}
        missing = sorted(set(selected) - files)
        if missing:
            raise HTTPException(400, f"Selected files are not in the synced repository: {', '.join(missing[:10])}")
        if len(selected) > 1000:
            raise HTTPException(413, "Too many files selected")
        skipped = [p for p in selected if any(p == e or p.startswith(e + "/") for e in exceptions)]
        selected = [p for p in selected if p not in skipped]
        if not selected:
            raise HTTPException(400, "Every selected file is in the exception list")
        old_compose = compose_path(folder)
        # Stage and validate every source file before stopping the running stack.
        with tempfile.TemporaryDirectory(prefix=".gitsync-stage-", dir=str(PODS)) as stage_name:
            stage = Path(stage_name)
            for rel in selected:
                src = source_file(source, rel)
                staged = stage.joinpath(*safe_relative(rel).parts)
                staged.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, staged)
            compose_candidates = [p for p in COMPOSE_NAMES if (stage / p).is_file()]
            if not old_compose and not compose_candidates:
                raise HTTPException(400, "A new stack push must include a compose.yaml or docker-compose.yml file")
            if old_compose:
                compose_command(folder, "down", old_compose)
            backup_root = stage / ".previous"
            backup_root.mkdir()
            existed: set[str] = set()
            created: set[str] = set()
            try:
                for rel in selected:
                    dest = target_file(folder, rel)
                    if dest.exists():
                        if not dest.is_file():
                            raise HTTPException(400, f"Destination is not a regular file: {rel}")
                        backup = backup_root.joinpath(*safe_relative(rel).parts)
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(dest, backup)
                        existed.add(rel)
                    else:
                        created.add(rel)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(stage.joinpath(*safe_relative(rel).parts), dest)
                new_compose = compose_path(folder)
                if not new_compose:
                    raise HTTPException(400, "The selected files did not leave a valid compose file in the stack")
                # Validate syntax before asking Podman to build and start the stack.
                try:
                    doc = yaml.safe_load(new_compose.read_text(encoding="utf-8"))
                except yaml.YAMLError as exc:
                    raise HTTPException(422, f"Updated compose YAML is invalid: {exc}") from exc
                if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict) or not doc["services"]:
                    raise HTTPException(422, "Updated compose file must define services")
                compose_command(folder, "up", new_compose)
            except Exception:
                for rel in created:
                    dest = target_file(folder, rel)
                    if dest.exists():
                        dest.unlink()
                for rel in existed:
                    dest = target_file(folder, rel)
                    backup = backup_root.joinpath(*safe_relative(rel).parts)
                    if backup.exists():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(backup, dest)
                if old_compose:
                    try:
                        compose_command(folder, "up", old_compose)
                    except Exception:
                        pass
                raise
    return {"success": True, "stack": payload.stack, "files_pushed": selected, "exceptions_skipped": skipped}
