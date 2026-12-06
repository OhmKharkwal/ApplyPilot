"""Durable campaign state for stateless cloud sessions.

Each Claude Code cloud routine run starts from a fresh clone, so the SQLite DB,
profile, resume and generated PDFs are packed into a tar.gz, encrypted with
Fernet (AES-128-CBC + HMAC) using CAMPAIGN_STATE_KEY, and committed as a single
blob to an orphan-style branch (default ``claude/campaign-state`` — the
``claude/`` prefix is what cloud sessions are allowed to push to).

Git plumbing (hash-object / mktree / commit-tree / push) is used so the working
tree and the checked-out branch are never touched. Nothing personal is ever
committed in plaintext; ``meta.json`` holds only counters.
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from applypilot import config

BLOB_NAME = "state.enc"
# Relative to APP_DIR. Everything else (chrome profiles, logs, caches) stays out.
INCLUDE = [
    "applypilot.db", "profile.json", "resume.txt", "resume.pdf",
    "tailored_resumes", "cover_letters", "confirmations", "campaign_meta.json",
]
KEY_ENV = "CAMPAIGN_STATE_KEY"


class StateError(RuntimeError):
    pass


def _fernet():
    from cryptography.fernet import Fernet
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        key_file = config.APP_DIR / "campaign_state.key"
        if key_file.exists():
            key = key_file.read_text(encoding="utf-8").strip()
    if not key:
        raise StateError(f"{KEY_ENV} is not set (cloud env var) and no local key file exists")
    return Fernet(key.encode())


def generate_key() -> Path:
    """Create a local key file (never printed). Returns its path."""
    from cryptography.fernet import Fernet
    path = config.APP_DIR / "campaign_state.key"
    if path.exists():
        return path
    config.APP_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(Fernet.generate_key().decode(), encoding="utf-8")
    return path


def _git(*args: str, input: bytes | None = None, cwd: Path | None = None) -> str:
    from applypilot.campaign.settings import REPO_ROOT
    env = {**os.environ, "GIT_AUTHOR_NAME": os.environ.get("GIT_AUTHOR_NAME", "applypilot-campaign"),
           "GIT_AUTHOR_EMAIL": os.environ.get("GIT_AUTHOR_EMAIL", "campaign@localhost"),
           "GIT_COMMITTER_NAME": os.environ.get("GIT_COMMITTER_NAME", "applypilot-campaign"),
           "GIT_COMMITTER_EMAIL": os.environ.get("GIT_COMMITTER_EMAIL", "campaign@localhost")}
    r = subprocess.run(["git", *args], input=input, capture_output=True, cwd=cwd or REPO_ROOT, env=env)
    if r.returncode != 0:
        raise StateError(f"git {' '.join(args[:2])} failed: {r.stderr.decode(errors='replace').strip()[:400]}")
    return r.stdout.decode().strip()


def _snapshot_db(src: Path, dst: Path) -> None:
    """Consistent copy of a WAL-mode SQLite DB (sqlite backup API)."""
    s = sqlite3.connect(str(src))
    d = sqlite3.connect(str(dst))
    with d:
        s.backup(d)
    s.close()
    d.close()


def pack() -> bytes:
    app = config.APP_DIR
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory() as td, tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in INCLUDE:
            p = app / name
            if not p.exists():
                continue
            if name == "applypilot.db":
                snap = Path(td) / name
                _snapshot_db(p, snap)
                tar.add(snap, arcname=name)
            else:
                tar.add(p, arcname=name)
    return _fernet().encrypt(buf.getvalue())


def unpack(blob: bytes) -> list[str]:
    data = _fernet().decrypt(blob)
    app = config.APP_DIR
    app.mkdir(parents=True, exist_ok=True)
    names: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for m in tar.getmembers():
            # Path-traversal guard (bundle is ours, but be strict anyway).
            target = (app / m.name).resolve()
            if not str(target).startswith(str(app.resolve())) or m.issym() or m.islnk():
                raise StateError(f"unsafe member in bundle: {m.name}")
            names.append(m.name)
        tar.extractall(app, filter="data")
    for stale in ("applypilot.db-wal", "applypilot.db-shm"):
        (app / stale).unlink(missing_ok=True)
    return names


def pull(branch: str, remote: str = "origin") -> dict:
    """Fetch + decrypt state. Returns {'found': bool, ...}. Missing branch = first run."""
    try:
        _git("fetch", "--quiet", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}")
    except StateError as e:
        if "couldn't find remote ref" in str(e) or "not found" in str(e).lower():
            return {"found": False}
        raise
    ref = f"refs/remotes/{remote}/{branch}"
    blob = subprocess.run(["git", "show", f"{ref}:{BLOB_NAME}"], capture_output=True, cwd=_repo()).stdout
    if not blob:
        return {"found": False}
    names = unpack(blob)
    meta = {}
    try:
        meta = json.loads(_git("show", f"{ref}:meta.json"))
    except (StateError, json.JSONDecodeError):
        pass
    return {"found": True, "files": len(names), "commit": _git("rev-parse", ref)[:10], "meta": meta}


def _repo() -> Path:
    from applypilot.campaign.settings import REPO_ROOT
    return REPO_ROOT


def push(branch: str, meta: dict, remote: str = "origin", message: str = "campaign state") -> str:
    """Encrypt state and push it as a new commit on `branch`. Returns commit sha."""
    blob = pack()
    blob_sha = _git("hash-object", "-w", "--stdin", input=blob)
    meta = {**meta, "saved_at": datetime.now(timezone.utc).isoformat(), "bytes": len(blob)}
    meta_sha = _git("hash-object", "-w", "--stdin", input=json.dumps(meta, indent=1).encode())
    tree = _git("mktree", input=(
        f"100644 blob {meta_sha}\tmeta.json\n100644 blob {blob_sha}\t{BLOB_NAME}\n").encode())
    parent: list[str] = []
    try:
        _git("fetch", "--quiet", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}")
        parent = ["-p", _git("rev-parse", f"refs/remotes/{remote}/{branch}")]
    except StateError:
        pass  # first push
    env_msg = message.encode()
    commit = _git("commit-tree", tree, *parent, input=env_msg)
    _git("push", "--quiet", remote, f"{commit}:refs/heads/{branch}")
    return commit
