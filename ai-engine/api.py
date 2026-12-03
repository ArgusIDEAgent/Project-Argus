"""
api.py — FastAPI server for the CodeMind (Argus) AI engine.

Exposes REST endpoints consumed by the VS Code extension for repository
registration, background indexing, semantic code search, and documentation.

Security model:
  - Every route (current and future) requires a session token via the
    app-level dependency below.  The token is generated at startup, stored
    with owner-only permissions at ~/.codemind/data/session_token, and the
    extension reads it from that file.
  - Swagger/OpenAPI are disabled and the Host header is pinned to loopback,
    which (together with the token) blocks DNS-rebinding attacks.
  - The server binds 127.0.0.1 only.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager, closing
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from answer_runtime import AnswerCancelled, AnswerRun, checkpoint, current_run, timed
from pydantic import BaseModel, Field, field_validator
import config
from qdrant_client.models import Filter, FieldCondition, MatchValue, MatchAny
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware

from config import (
    COLLECTION_NAME,
    DEFAULT_REPOSITORY_DATA_DIR as DEFAULT_DATA_DIR,
    REPO_ID_RE,
    SESSION_TOKEN_FILENAME,
    atomic_write_text,
    embed_texts,
    ensure_private_dir,
    get_qdrant_client,
    make_repo_id,
)
from indexer import index_directory, _redact_secrets
from lexical_search import search_exact_code
from answers import answer_question, failure_question, rank_failure_evidence

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from knowledge_base.graph import KnowledgeGraph, build_graph
from knowledge_base.metadata import SCHEMA_VERSION, trace, validate_vector
from knowledge_base.identity import relative_path as normalized_relative_path
from knowledge_base.semantic import keyword_search, matches_filters
from knowledge_base.retrieval import HybridRetriever, plan_query
from knowledge_base.synchronization import SnapshotStore, SyncManager
from knowledge_base.conversation_memory import ConversationMemory, ChatWindow
from knowledge_base.personal_preferences import PersonalPreferences
from query_system.query_understanding import classify_conversational_intent
from documentation import DocumentationError, DocumentationService

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────
# Session token validation
# ─────────────────────────────────────────────────────────────

_SESSION_TOKEN = ""   # set at startup by lifespan(); empty => every request is rejected (fail closed)
_SYNC_MANAGER = None


def _issue_session_token() -> str:
    token = os.environ.get("CODEMIND_SESSION_TOKEN", "").strip() or secrets.token_hex(32)
    import config
    runtime = DEFAULT_DATA_DIR or config.DEFAULT_DATA_DIR
    ensure_private_dir(runtime)
    path = os.path.join(runtime, SESSION_TOKEN_FILENAME)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    os.chmod(path, 0o600)
    return token


async def _require_session(x_codemind_session: str | None = Header(default=None)) -> None:
    supplied = (x_codemind_session or "").encode("utf-8")
    if not _SESSION_TOKEN or not hmac.compare_digest(supplied, _SESSION_TOKEN.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Invalid or missing session token")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _SESSION_TOKEN, _SYNC_MANAGER
    _SESSION_TOKEN = _issue_session_token()
    try:
        _load_registry()
        if os.environ.get('CODEMIND_AUTO_SYNC','1')!='0':
            _SYNC_MANAGER = SyncManager(DEFAULT_DATA_DIR,lambda rid:_enqueue_job(rid,False,None))
            for rid,entry in list(_REGISTERED_REPOS.items()): _SYNC_MANAGER.add(rid,entry['rootPath'])
        yield
    finally:
        _SESSION_TOKEN = ""
        try:
            if _SYNC_MANAGER: _SYNC_MANAGER.close()
        finally:
            _SYNC_MANAGER = None


app = FastAPI(title="Argus Python AI Engine", lifespan=lifespan,
              dependencies=[Depends(_require_session)],        # guards EVERY route, including future ones
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])   # anti DNS-rebinding


# ─────────────────────────────────────────────────────────────
# In-memory state
# ─────────────────────────────────────────────────────────────

# Repos registered during this session (repoId → metadata).
_REGISTERED_REPOS: dict[str, dict] = {}

_REPOS_LOCK = threading.Lock()
_REGISTRY_FILE = None  # Historical registries are preserved but never read/written.
_MAX_REPOS = 64
_FORBIDDEN_COMPONENTS = {".ssh", ".aws", ".gnupg", ".kube", ".docker"}


class JobState(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


# Running / completed jobs (jobId → job record).
_JOBS: dict[str, dict[str, Any]] = {}

_JOBS_LOCK = threading.Lock()
_INDEX_RUN_LOCK = threading.Lock()      # one heavy indexing run at a time (local, single user)
_MAX_JOBS = 50

_EMPTY_DOCS_STATUS = {"sectionCount": 0, "currentCount": 0, "staleCount": 0, "affectedCount": 0, "generatedCount": 0}


# ─────────────────────────────────────────────────────────────
# Repository registry
# ─────────────────────────────────────────────────────────────

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _validate_root(raw: str) -> tuple[str, str]:
    if not raw.strip() or "\x00" in raw:
        raise HTTPException(status_code=400, detail="Invalid rootPath.")
    abs_root = os.path.abspath(os.path.expanduser(raw))
    real_root = os.path.realpath(abs_root)
    if not os.path.isdir(real_root):
        raise HTTPException(status_code=400, detail="rootPath is not an existing directory.")
    parts = {p.lower() for p in real_root.replace("\\", "/").split("/")}
    if (real_root == os.path.dirname(real_root) or real_root == os.path.realpath(os.path.expanduser("~"))
            or parts & _FORBIDDEN_COMPONENTS):
        raise HTTPException(status_code=400,
                            detail="Refusing to index a filesystem root, a home directory or a credentials directory.")
    return abs_root, make_repo_id(real_root)


def _save_registry() -> None:                      # caller holds _REPOS_LOCK
    # Re-register open folders each session; the repository holds its knowledge.
    pass


def _load_registry() -> None:
    pass  # Historical registries remain untouched; open folders register each session.


# ─────────────────────────────────────────────────────────────
# Git helpers
# ─────────────────────────────────────────────────────────────

def _git(root: str, *args: str) -> str | None:
    """Read-only git: no shell, 5 s timeout, fsmonitor disabled (a hostile repo's core.fsmonitor can execute code),
    no optional locks (otherwise `status` rewrites .git/index and re-triggers the extension's file watcher)."""
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            cwd=root, capture_output=True, text=True, timeout=5, check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _git_head(root: str) -> dict:
    return {"commitHash": _git(root, "rev-parse", "HEAD") or "unborn",
            "branch": _git(root, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"}


def _git_state(root: str) -> dict:
    porcelain = _git(root, "status", "--porcelain=v1", "--untracked-files=normal")
    dirty = hashlib.sha256(porcelain.encode()).hexdigest()[:12] if porcelain else "clean"
    return {**_git_head(root), "dirtyFingerprint": dirty}


# ─────────────────────────────────────────────────────────────
# Job management
# ─────────────────────────────────────────────────────────────

def _enqueue_job(repo_id: str, full: bool, background_tasks: BackgroundTasks | None) -> dict:
    entry = _REGISTERED_REPOS.get(repo_id)
    if not entry:
        raise HTTPException(status_code=404, detail=f"Repo '{repo_id}' not registered")
    with _JOBS_LOCK:
        for job in _JOBS.values():
            if job["repoId"] == repo_id and job["state"] in (JobState.QUEUED, JobState.RUNNING):
                return {"jobId": job["id"], "state": job["state"].value}      # coalesce duplicates
        job_id = uuid.uuid4().hex
        _JOBS[job_id] = {"id": job_id, "repoId": repo_id, "state": JobState.QUEUED,
                         "error": None, "result": None, "createdAt": time.time()}
        finished = sorted((j for j in _JOBS.values() if j["state"] in (JobState.COMPLETED, JobState.FAILED)),
                          key=lambda j: j["createdAt"])
        for old in finished[:max(0, len(_JOBS) - _MAX_JOBS)]:
            _JOBS.pop(old["id"], None)
    if background_tasks is not None:
        background_tasks.add_task(_run_index_job, job_id, repo_id, entry["rootPath"], full)
    else:
        threading.Thread(target=_run_index_job,args=(job_id,repo_id,entry['rootPath'],full),daemon=True).start()
    return {"jobId": job_id, "state": "queued"}


def _run_index_job(job_id: str, repo_id: str, root_path: str, full_reindex: bool = False) -> None:
    with _INDEX_RUN_LOCK:
        job = _JOBS[job_id]
        job["state"], job["startedAt"] = JobState.RUNNING, time.time()
        store = None
        try:
            store = SnapshotStore(root_path,repo_id,DEFAULT_DATA_DIR)
            from knowledge_base.storage import RepositoryStorage
            with RepositoryStorage(root_path, DEFAULT_DATA_DIR).scope():
                result = store.publish(client=get_qdrant_client(),collection=COLLECTION_NAME,
                    index_directory=index_directory,build_graph=build_graph,full=full_reindex,
                    on_progress=lambda msg:logger.info('[job %s] %s',job_id[:8],msg))
            chunk_count = result['chunk_count']
            job["result"] = {
                "fileCount": result["files_indexed"] + result["files_skipped"],
                **_git_state(root_path),
                "semantic": {"state": "ready", "error": None, "chunkCount": chunk_count},
                "docs": dict(_EMPTY_DOCS_STATUS),
                "graph": {"state":"ready","statistics":result['graph']['graph'],"snapshotId":result['graph']['graph_snapshot_id']},
                "metadata": {"schemaVersion": SCHEMA_VERSION, "snapshotId": result.get('snapshot_id'),
                             "activeSnapshotId":result['activeSnapshotId'],"savedFilesOnly":True},
                "incremental": {k:result.get(k) for k in ('files_indexed','files_skipped','files_pruned','chunks_embedded','chunks_reused','unchanged')},
            }
            job["state"] = JobState.COMPLETED
        except Exception as exc:
            logger.exception("Indexing job %s failed", job_id[:8])
            job["error"], job["state"] = "Indexing failed unexpectedly; see the engine log.", JobState.FAILED
            if store:
                try: store.failed(exc)
                except Exception: logger.exception('Unable to record synchronization failure')
        finally:
            job["completedAt"] = time.time()


# ─────────────────────────────────────────────────────────────
# Exception handlers
# ─────────────────────────────────────────────────────────────

@app.exception_handler(StarletteHTTPException)          # replaces the FastAPI-HTTPException handler
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and "error" in detail:
        detail = detail["error"]
    return JSONResponse(status_code=exc.status_code, content={"error": str(detail)})


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(status_code=422, content={"error": "Invalid request parameters."})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s", request.url.path)
    return JSONResponse(status_code=500, content={"error": "Internal engine error."})


# ─────────────────────────────────────────────────────────────
# Request / Response models
# ─────────────────────────────────────────────────────────────

class HelloRequest(BaseModel):
    message: str = ""

class ChatIntentRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)

    @field_validator('message')
    @classmethod
    def non_empty_message(cls,value):
        if not value.strip():
            raise ValueError('Message is empty')
        return value

class RegisterRequest(BaseModel):
    rootPath: str = Field(min_length=1, max_length=4096)
    config: dict = Field(default_factory=dict)     # accepted for compatibility, intentionally ignored

class SearchFilters(BaseModel):
    files: list[str] = Field(default_factory=list,max_length=25)
    modules: list[str] = Field(default_factory=list,max_length=25)
    languages: list[str] = Field(default_factory=list,max_length=25)
    symbolTypes: list[str] = Field(default_factory=list,max_length=25)

    @field_validator('files','modules')
    @classmethod
    def safe_paths(cls,values):
        return [normalized_relative_path(value) for value in values]

    @field_validator('languages','symbolTypes')
    @classmethod
    def labels(cls,values):
        if any(not value or len(value)>64 for value in values):
            raise ValueError('Invalid metadata filter')
        return [value.lower() for value in values]


class SearchRequest(BaseModel):
    repoId: str = Field(pattern=r"^[a-f0-9]{24}$")
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=5, ge=1, le=25)
    filters: SearchFilters = Field(default_factory=SearchFilters)
    retrieval: Literal['auto','hybrid','semantic','keyword'] = 'auto'
    sessionId: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')

    @field_validator('query')
    @classmethod
    def searchable_query(cls,value):
        plan_query(value)
        return value


class DocsSyncRequest(BaseModel):
    repoId: str = Field(pattern=r"^[a-f0-9]{24}$")
    mode: Literal['baseline', 'incremental'] = 'incremental'


class MemoryFactRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    path: str = Field(min_length=1, max_length=1000)
    sourceHash: str = Field(pattern=r'^[a-f0-9]{64}$')


class PreferenceRequest(BaseModel):
    text: str = Field(min_length=1, max_length=300)


@app.get('/memory/preferences')
def memory_preferences():
    return {'preferences': PersonalPreferences(config.DEFAULT_DATA_DIR).list()}


@app.post('/memory/preferences')
def memory_add_preference(req: PreferenceRequest):
    PersonalPreferences(config.DEFAULT_DATA_DIR).add(req.text)
    return {'saved': True}


@app.delete('/memory/preferences/{identifier}')
def memory_delete_preference(identifier: int):
    PersonalPreferences(config.DEFAULT_DATA_DIR).delete(identifier)
    return {'deleted': True}


def _memory(repo_id):
    entry = _REGISTERED_REPOS.get(repo_id)
    if entry is None:
        raise HTTPException(404, 'Repository is not registered.')
    try:
        return ConversationMemory(entry['rootPath'], repo_id)
    except (ValueError, OSError) as exc:
        raise HTTPException(409, 'Repository memory is unavailable.') from exc


@app.get('/repos/{repo_id}/memory')
def memory_overview(repo_id: str):
    return _memory(repo_id).overview()


@app.post('/repos/{repo_id}/memory/facts')
def memory_add_fact(repo_id: str, req: MemoryFactRequest):
    try:
        return {'id': _memory(repo_id).put_fact(req.text, req.path, req.sourceHash)}
    except (ValueError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc


@app.delete('/repos/{repo_id}/memory/{kind}/{identifier}')
def memory_delete(repo_id: str, kind: str, identifier: str):
    try:
        _memory(repo_id).delete(kind, identifier)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {'deleted': True}


@app.delete('/repos/{repo_id}/memory')
def memory_clear(repo_id: str):
    _memory(repo_id).clear()
    return {'cleared': True}


@app.delete('/repos/{repo_id}/chat/{session_id}')
def close_chat(repo_id: str, session_id: str):
    if not re.fullmatch(r'[a-f0-9]{32}', session_id):
        raise HTTPException(400, 'Invalid chat session.')
    _memory(repo_id)  # Validate the selected repository before clearing its state.
    ChatWindow.close(repo_id, session_id)
    return {'closed': True}


def _resolved_followup_query(question: str, target: dict) -> str:
    """Give retrieval an explicit, source-scoped operand instead of a pronoun."""
    name, path = target['name'], target['path']
    resolved = re.sub(r'\b(?:it|its|their|them|that|this)\b', f'`{name}`', question, count=1, flags=re.I)
    return f'{resolved} in {path}'[:2000]


# ─────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────

@app.post("/hello")
def hello(req: HelloRequest | None = None):
    """Handshake endpoint.  Requires the shared session token (app-level dependency)."""
    return {"reply": "Python AI Engine connected. Ready to analyze code."}


@app.post("/v1/chat/intent")
def chat_intent(req: ChatIntentRequest):
    """Deterministic Phase-5 conversational boundary; performs no repository access."""
    reply = classify_conversational_intent(req.message)
    return {"handled": reply is not None, "category": reply.category if reply else None,
            "reply": reply.text if reply else None}


@app.post('/v1/chat/warm')
def warm_chat():
    from query_system.local_model_policy import schedule_warmup
    schedule_warmup()
    return {'scheduled': True}


# ── Repository registration & indexing lifecycle ─────────────

@app.post("/repos/register")
def register_repo(req: RegisterRequest):
    abs_root, repo_id = _validate_root(req.rootPath)
    if os.environ.get('QDRANT_URL'):
        raise HTTPException(status_code=400, detail='Unset QDRANT_URL: repository-local storage uses local FAISS.')
    from knowledge_base.storage import RepositoryStorage
    RepositoryStorage(abs_root, DEFAULT_DATA_DIR).prepare()
    with _REPOS_LOCK:
        if repo_id not in _REGISTERED_REPOS and len(_REGISTERED_REPOS) >= _MAX_REPOS:
            raise HTTPException(status_code=429, detail="Too many registered repositories.")
        previous = _REGISTERED_REPOS.get(repo_id)
        entry = dict(previous) if previous else {"createdAt": _utc_now_iso()}
        entry["rootPath"] = abs_root               # NOT realpath: the extension compares paths by prefix
        _REGISTERED_REPOS[repo_id] = entry
        try:
            _save_registry()
        except Exception:
            if previous is None: _REGISTERED_REPOS.pop(repo_id, None)
            else: _REGISTERED_REPOS[repo_id] = previous
            raise
    if _SYNC_MANAGER: _SYNC_MANAGER.add(repo_id,abs_root)
    return {"repository": {"id": repo_id, "rootPath": abs_root, "defaultBranch": "main",
                           "createdAt": entry["createdAt"], "config": {}}}


@app.post("/repos/{repo_id}/index")
def index_repo(repo_id: str, background_tasks: BackgroundTasks, full: bool = False):
    return _enqueue_job(repo_id, full, background_tasks)   # incremental unless ?full=true (fingerprint forces full when needed)


@app.post("/repos/{repo_id}/refresh")
def refresh_repo(repo_id: str, background_tasks: BackgroundTasks):
    return _enqueue_job(repo_id, False, background_tasks)


@app.get("/jobs/{job_id}")
def get_job(job_id: str):
    """Return the current state of an indexing job."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    result = job.get("result") or {
        "fileCount": 0, "commitHash": "latest", "branch": "main", "dirtyFingerprint": "clean",
        "semantic": {"state": "pending", "error": None, "chunkCount": 0},
        "docs": dict(_EMPTY_DOCS_STATUS),
    }
    if os.environ.get("CODEMIND_ENABLE_DOCS") == "1" and job["state"] == JobState.COMPLETED:
        try:
            result = {**result, "docs": _documentation(job["repoId"]).list()["status"]}
        except (DocumentationError, ValueError, OSError):
            pass
    return {
        "id": job["id"],
        "state": job["state"].value if isinstance(job["state"], JobState) else job["state"],
        "error": job.get("error"),
        "result": result,
    }


@app.get("/repos/{repo_id}/live-state")
def live_state(repo_id: str):
    """Return the latest known state for a repo (git HEAD + most recent job).

    Never runs `git status` here — this endpoint is polled every 3 s.
    """
    entry = _REGISTERED_REPOS.get(repo_id)
    if not entry:
        raise HTTPException(status_code=404, detail=f"Repo '{repo_id}' not registered")
    with _JOBS_LOCK:
        repo_jobs = [j for j in list(_JOBS.values()) if j.get("repoId") == repo_id]
    latest_job = max(repo_jobs, key=lambda j: j.get("createdAt", 0)) if repo_jobs else None

    result: dict[str, Any] = {**_git_head(entry["rootPath"]), "indexState": None, "jobId": None}
    if latest_job:
        result["indexState"] = (
            latest_job["state"].value
            if isinstance(latest_job["state"], JobState)
            else latest_job["state"]
        )
        result["jobId"] = latest_job["id"]
    store = SnapshotStore(entry['rootPath'],repo_id,DEFAULT_DATA_DIR)
    view = store.view()
    result['storage'] = {'directory': str(store.path), 'mode': 'repository-local' if store.storage.local else 'explicit-offline',
                         'snapshotReadOnly': bool(store.storage.local and view['manifest']), 'legacyDataPreserved': True,
                         'snapshotId': view['snapshotId'],
                         'cacheBytes': (store.path/'cache.db').stat().st_size if (store.path/'cache.db').is_file() else 0}
    if _SYNC_MANAGER and not view['manifest']:
        view.update(fresh=False,error='Waiting for the first consistent knowledge snapshot.')
    result['synchronization'] = {k:view[k] for k in ('snapshotId','fresh','state','error','savedFilesOnly')}
    if _SYNC_MANAGER: result['synchronization'].update(_SYNC_MANAGER.status(repo_id))
    return result


# ── Documentation ────────────────────────────────────────────

@app.post('/repos/{repo_id}/cache/clear')
def clear_repository_cache(repo_id: str):
    entry = _REGISTERED_REPOS.get(repo_id)
    if not entry: raise HTTPException(status_code=404, detail='Repository is not registered.')
    from knowledge_base.storage import RepositoryStorage
    from knowledge_base.cache import RepositoryCache
    RepositoryCache(RepositoryStorage(entry['rootPath'], DEFAULT_DATA_DIR)).clear()
    return {'cleared': True}

def _documentation(repo_id: str) -> DocumentationService:
    if os.environ.get("CODEMIND_ENABLE_DOCS") != "1":
        raise HTTPException(status_code=503, detail="Documentation is awaiting the product scope decision. Set CODEMIND_ENABLE_DOCS=1 only in an approved environment.")
    if not re.fullmatch(r"[a-f0-9]{24}", repo_id):
        raise HTTPException(status_code=422, detail="Invalid repository identity.")
    entry = _REGISTERED_REPOS.get(repo_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Repository is not registered.")
    try:
        return DocumentationService(entry["rootPath"], repo_id, DEFAULT_DATA_DIR)
    except (ValueError, OSError) as exc:
        raise HTTPException(status_code=409, detail="Repository identity or root is unavailable.") from exc


def _docs_call(action):
    try:
        return action()
    except DocumentationError as exc:
        code = {"missing_snapshot": 409, "stale_source": 409, "resource_limit": 429,
                "unsupported": 400, "failed": 500}.get(exc.status, 500)
        raise HTTPException(status_code=code, detail=str(exc)) from exc


@app.get("/docs/sections")
def doc_sections(repoId: str):
    service = _documentation(repoId)
    return _docs_call(service.list)


@app.get("/docs/overview")
def doc_overview(repoId: str):
    service = _documentation(repoId)
    return _docs_call(service.overview)


@app.get("/docs/section/{section_id}")
def doc_section(section_id: str, repoId: str):
    if not re.fullmatch(r"[a-f0-9]{40}", section_id):
        raise HTTPException(status_code=422, detail="Invalid documentation section identity.")
    result = _docs_call(lambda: _documentation(repoId).section(section_id))
    if result is None:
        raise HTTPException(status_code=404, detail="Documentation section not found.")
    return result


@app.get("/docs/stale")
def doc_stale(repoId: str):
    service = _documentation(repoId)
    listing = _docs_call(service.list)
    return {**listing, "sections": [row for row in listing["sections"] if row["freshness"] != "current"]}


@app.post("/docs/sync")
def doc_sync(req: DocsSyncRequest):
    service = _documentation(req.repoId)
    return _docs_call(lambda: service.sync(req.mode))


# ── Analysis / Reuse ─────────────────────────────────────────

@app.post("/analysis/reuse")
def analysis_reuse():
    return {"mode": "not_implemented", "warning": "Reuse analysis is not implemented yet.", "results": []}


@app.post("/analysis/reuse/feedback")
def analysis_reuse_feedback():
    """Submit feedback on a reuse suggestion.  Stub."""
    return {"status": "ok"}


# ── Knowledge graph ──────────────────────────────────────────

@app.get("/graph/file/{file_path:path}")
def graph_file(file_path: str, repoId: str = ""):
    if repoId not in _REGISTERED_REPOS:
        raise HTTPException(404, 'Repository is not registered.')
    with SnapshotStore(_REGISTERED_REPOS[repoId]['rootPath'],repoId,DEFAULT_DATA_DIR).pin_view() as view:
        return _graph_file_pinned(file_path,repoId,view)


def _graph_file_pinned(file_path,repoId,view):
    if repoId not in _REGISTERED_REPOS:
        raise HTTPException(404, "Repository is not registered.")
    store = SnapshotStore(_REGISTERED_REPOS[repoId]['rootPath'],repoId,DEFAULT_DATA_DIR)
    if _SYNC_MANAGER and not view['manifest']:
        view.update(fresh=False,error='Waiting for the first consistent knowledge snapshot.')
    if not view['fresh']:
        return {'nodes':[],'edges':[],'warning':view['error'],'knowledgeSnapshotId':view['snapshotId']}
    database = os.path.join(view['data_dir'], repoId, "metadata.db")
    if not os.path.isfile(database):
        return {"nodes": [], "edges": [], "warning": "Knowledge graph is not indexed yet."}
    try:
        graph = KnowledgeGraph(database, repoId)
        with closing(graph._connection()) as db:
            nodes = [dict(row) for row in db.execute("""SELECT n.id, n.kind AS type,
                n.kind, s.start_line AS startLine, s.end_line AS endLine
                FROM graph_nodes n JOIN symbols s ON n.symbol_id=s.id
                WHERE n.repository_id=? AND n.relative_path=?""", (repoId, file_path))]
            edges = [dict(row) for row in db.execute("""SELECT e.* FROM graph_relationships e
                JOIN graph_nodes n ON n.id=e.source_id WHERE e.repository_id=?
                AND n.relative_path=? AND e.resolution='resolved'""", (repoId, file_path))]
        if view['snapshotId'] and not store.matches(view['snapshotId']):
            return {'nodes':[],'edges':[],'warning':'Saved files changed during graph retrieval.'}
        return {"nodes": nodes, "edges": edges,'knowledgeSnapshotId':view['snapshotId']}
    except Exception as exc:
        logger.warning("Graph unavailable: %s", exc)
        return {"nodes": [], "edges": [], "warning": "Graph is stale or unavailable. Refresh the index."}


# ── Semantic code search ─────────────────────────────────────

def _enrich_graph(req, results, data_dir=None):
    database = os.path.join(data_dir or DEFAULT_DATA_DIR, req.repoId, "metadata.db")
    if not os.path.isfile(database):
        return results
    try:
        with closing(KnowledgeGraph(database, req.repoId)._connection()) as db:
            for item in results:
                nodes = db.execute("""SELECT n.id, n.label FROM graph_nodes n
                    JOIN symbols s ON n.symbol_id=s.id WHERE n.repository_id=?
                    AND n.relative_path=? AND s.start_line<=? AND s.end_line>=?""",
                    (req.repoId, item["path"], item["endLine"], item["startLine"])).fetchall()
                callers = {}
                for node in nodes:
                    rows = db.execute("""SELECT n.id, n.label, e.evidence_file, e.evidence_line
                        FROM graph_relationships e JOIN graph_nodes n ON n.id=e.source_id
                        WHERE e.repository_id=? AND e.target_id=? AND e.relationship='CALLS'
                        AND e.resolution='resolved'""", (req.repoId, node["id"]))
                    for row in rows:
                        callers[row["id"]] = {"name": row["label"], "path": row["evidence_file"], "line": row["evidence_line"]}
                item["callers"] = list(callers.values())
                item["graphVerified"] = bool(nodes)
    except Exception:
        # Retrieval remains usable when the graph is absent/stale; don't invent facts.
        pass
    return results

@app.post("/retrieve")
@app.post("/search/code")
def search_code(req: SearchRequest):
    entry = _REGISTERED_REPOS.get(req.repoId)
    if not entry: raise HTTPException(status_code=404, detail='Repository is not registered.')
    with SnapshotStore(entry['rootPath'],req.repoId,DEFAULT_DATA_DIR).pin_view() as view:
        return _retrieve_pinned(req,view)


def _retrieve_pinned(req,view):
    entry = _REGISTERED_REPOS.get(req.repoId)
    if not entry:
        raise HTTPException(status_code=404, detail="Repository is not registered.")
    if _SYNC_MANAGER and not view['manifest']:
        view.update(fresh=False,error='Waiting for the first consistent knowledge snapshot.')
    data_dir = str(view['data_dir'])
    collection = view['manifest']['collection'] if view['manifest'] else COLLECTION_NAME
    def channel(fn, name):
        def call(query,filters,limit):
            request = req.model_copy(update={'query':query,'filters':SearchFilters(**filters),'limit':limit})
            with timed('channel_' + name):
                return fn(request,data_dir=data_dir,collection=collection) if view['managed'] else fn(request)
        return call
    retriever = HybridRetriever(entry['rootPath'],req.repoId,data_dir,indexed_ready=view['fresh'],
        exact_search=lambda query,filters,limit: search_exact_code(entry['rootPath'],req.repoId,query,limit,filters=filters),
        keyword_search=channel(_keyword_search, 'keyword'),semantic_search=channel(_semantic_search, 'semantic'))
    result = retriever.retrieve(req.query,filters=req.filters.model_dump(),limit=req.limit,retrieval=req.retrieval)
    if view['fresh']: result['results'] = _enrich_graph(req,result['results'],data_dir)
    if view['manifest'] and not SnapshotStore(entry['rootPath'],req.repoId,DEFAULT_DATA_DIR).matches(view['snapshotId']):
        result['results'] = [r for r in result['results'] if r.get('sourceOrigin')=='current_disk']
        result['uncertainty'] = []
        result['status'] = 'found' if result['results'] else 'not_found'
        view.update(fresh=False,error='Saved files changed during retrieval; indexed evidence was discarded.')
    result['knowledgeSnapshotId'] = view['snapshotId']
    result['knowledgeSourceHash'] = view['manifest']['sources']['digest'] if view['manifest'] else None
    result['synchronization'] = {k:view[k] for k in ('fresh','state','error','savedFilesOnly')}
    if view['error']: result['warning'] = ' '.join(filter(None,(view['error'],result.get('warning'))))
    return result


def _semantic_search(req, *, data_dir=None, collection=None):
    from knowledge_base.storage import storage_base
    data_dir,collection = data_dir or str(storage_base(_REGISTERED_REPOS[req.repoId]['rootPath'], DEFAULT_DATA_DIR)),collection or COLLECTION_NAME
    entry = _REGISTERED_REPOS[req.repoId]
    conversational = bool(re.match(r"^(?:where|what|how|why|which|explain|describe|tell|who)\b", req.query, re.I))
    try:
        client = get_qdrant_client()
        if not client.collection_exists(collection):
            return {"mode": "semantic", "warning": "No exact match. This repository has no semantic index yet.", "results": []}
        conditions = [FieldCondition(key="repo_id",match=MatchValue(value=req.repoId))]
        for key,column in (('files','file_path'),('modules','module'),('languages','language'),('symbolTypes','symbol_kind')):
            values = getattr(req.filters,key)
            if values:
                conditions.append(FieldCondition(key=column,match=MatchAny(any=values)))
        scope = Filter(must=conditions)
        if client.count(collection, exact=True, count_filter=scope).count == 0:
            return {"mode": "semantic", "warning": "No semantic evidence is indexed for this repository. Refresh its index.", "results": []}
        from knowledge_base.cache import query_cache, cache_get, cache_put
        from types import SimpleNamespace
        from config import EMBEDDING_MODEL_NAME
        from knowledge_base.synchronization import PIPELINE_VERSION
        cache = query_cache()
        key = [collection, req.query, req.filters.model_dump(), req.limit, EMBEDDING_MODEL_NAME, PIPELINE_VERSION]
        cached = cache_get(cache, 'semantic-candidates-v1', key)
        if isinstance(cached, list) and all(isinstance(p, dict) and set(p) == {'id','payload','score'}
                and isinstance(p['payload'],dict) and isinstance(p['score'],(int,float)) for p in cached):
            points = [SimpleNamespace(**point) for point in cached]
        else:
            vector_key = [req.query, EMBEDDING_MODEL_NAME]
            vector = cache_get(cache, 'query-embedding-v1', vector_key)
            if not isinstance(vector, list) or len(vector) != 384 or not all(isinstance(v,(int,float)) for v in vector):
                vector = embed_texts([req.query])[0]
                cache_put(cache, 'query-embedding-v1', vector_key, vector)
            points = client.query_points(collection_name=collection, query=vector,
                query_filter=scope, score_threshold=0.5, limit=req.limit * 3).points
            cache_put(cache, 'semantic-candidates-v1', key,
                [{'id': str(p.id), 'payload': p.payload, 'score': float(p.score)} for p in points])
    except Exception:
        logger.exception("Semantic search unavailable")
        return {"mode": "unavailable", "warning": "No exact match. Semantic search is unavailable; check the local embedding/vector engine log.", "results": []}

    results = []
    stale = False
    if conversational:
        def implementation_rank(point):
            path = str((point.payload or {}).get("file_path", "")).lower()
            penalty = 0.15 if (path.endswith((".md", ".markdown")) or
                any(part in {"tests", "test", "__tests__"} for part in path.split("/")) or
                os.path.basename(path).startswith("test_")) else 0
            return point.score - penalty
        points = sorted(points, key=implementation_rank, reverse=True)
    for pt in points:
        payload = pt.payload or {}
        if not matches_filters(payload,req.filters.model_dump()):
            continue
        rel_path = str(payload.get("file_path") or "")
        if not rel_path or os.path.isabs(rel_path) or ".." in rel_path.replace("\\", "/").split("/"):
            continue                                # malformed or poisoned payload
        absolute = os.path.realpath(os.path.join(entry["rootPath"], rel_path))
        if os.path.commonpath([absolute, os.path.realpath(entry["rootPath"])]) != os.path.realpath(entry["rootPath"]):
            continue
        try:
            with open(absolute, "rb") as source:
                current_hash = hashlib.sha256(source.read()).hexdigest()
            if current_hash != payload.get("file_hash"):
                stale = True
                continue
        except OSError:
            stale = True
            continue
        try:
            chunk_index = int(payload.get("chunk_index", 0))
            start_line = int(payload.get("start_line", 1))
            end_line = int(payload.get("end_line", 1))
            if start_line < 1 or end_line < start_line:
                continue
        except (ValueError, TypeError):
            continue
        try:
            provenance = validate_vector(os.path.join(data_dir,req.repoId,'metadata.db'),req.repoId,pt,collection)
        except (ValueError, OSError, sqlite3.Error):
            stale = True
            continue
        results.append({
            "entityId": provenance['entityId'],
            "fileId": provenance['fileId'], "symbolId": provenance['symbolId'],
            "snapshotId": provenance['snapshotId'], "sourceOrigin": provenance['sourceOrigin'],
            "schemaVersion": provenance['schemaVersion'],
            "path": rel_path,
            "name": payload.get('qualified_name') or os.path.basename(rel_path),
            "language": payload.get('language'), "module": payload.get('module'),
            "symbolType": payload.get('symbol_kind'), "chunkKind": payload.get('chunk_kind'),
            "retrievalKind": 'semantic',
            "startLine": start_line,
            "endLine": end_line,
            "reason": f"Semantic similarity score: {pt.score:.4f}; relevance, not proof of dependency" + ("; implementation-first ranking" if conversational else ""),
            "confidence": float(pt.score),
            "revision": "latest",
            "sourceHash": str(payload.get("file_hash", "")),   # hash AT INDEX TIME
            "callers": [], "tests": [],
        })
        if len(results) >= req.limit:
            break
    warning = "Some indexed files or metadata changed. Refresh the repository index." if stale else None
    if not results and not warning:
        warning = "No sufficiently relevant semantic matches found. Try a more specific question or identifier."
    return {"mode": "semantic", "warning": warning, "results": results}


def _keyword_search(req, *, data_dir=None, collection=None):
    from knowledge_base.storage import storage_base
    base = data_dir or storage_base(_REGISTERED_REPOS[req.repoId]['rootPath'], DEFAULT_DATA_DIR)
    database = os.path.join(base,req.repoId,'metadata.db')
    results,stale = [],False
    try:
        rows = keyword_search(database,req.repoId,req.query,filters=req.filters.model_dump(),limit=req.limit*3)
        for row in rows:
            try:
                info = trace(database,req.repoId,row['id'])
            except (ValueError,OSError,sqlite3.Error):
                stale = True
                continue
            results.append({'entityId':info['entityId'],'fileId':info['fileId'],'symbolId':info['symbolId'],
                'snapshotId':info['snapshotId'],'sourceOrigin':info['sourceOrigin'],'schemaVersion':info['schemaVersion'],
                'path':info['path'],'name':row['qualified_name'] or os.path.basename(info['path']),
                'startLine':info['startLine'],'endLine':info['endLine'],'sourceHash':info['sourceHash'],
                'language':row['language'],'module':row['module'],'symbolType':row['symbol_kind'],'chunkKind':row['chunk_kind'],
                'retrievalKind':'keyword','keywordScore':-row['rank'],'confidence':0.8,'revision':'latest',
                'reason':'Keyword evidence ranked by SQLite FTS5 BM25; not a dependency','callers':[],'tests':[]})
            if len(results)>=req.limit:
                break
    except sqlite3.Error:
        logger.exception('Keyword index unavailable')
        return {'mode':'keyword','results':[],'warning':'Keyword index is unavailable. Refresh the repository index.'}
    warning = 'Some keyword evidence changed. Refresh the repository index.' if stale else None if results else 'No keyword evidence matched the query and filters.'
    return {'mode':'keyword','results':results,'warning':warning}


@app.post("/ask")
def ask(req: SearchRequest):
    return _answer_response(req, AnswerRun())


def _answer_response(req, run):
    with run.scope():
        result = _ask(req)
        checkpoint()
        result['diagnostics'] = run.diagnostics()
        return result


_ANSWER_STREAM_SLOTS = threading.BoundedSemaphore(2)


@app.post('/ask/stream')
async def ask_stream(req: SearchRequest, request: Request):
    # Validate before starting the stream, preserving normal HTTP errors.
    if classify_conversational_intent(req.query) is None and req.repoId not in _REGISTERED_REPOS:
        raise HTTPException(404, 'Repository is not registered.')
    if not _ANSWER_STREAM_SLOTS.acquire(blocking=False):
        raise HTTPException(429, 'Answer capacity is busy. Try again shortly.')
    loop = asyncio.get_running_loop()
    events = asyncio.Queue(maxsize=32)
    run = AnswerRun()

    def send(event):
        def deliver():
            if not run.cancelled.is_set() and not events.full():
                events.put_nowait(event)
        if not loop.is_closed():
            loop.call_soon_threadsafe(deliver)
    run.emit = send

    def work():
        try:
            result = _answer_response(req, run)
            send({'type': 'final', 'response': result})
        except AnswerCancelled:
            pass
        except Exception as exc:
            logger.exception('Streamed answer failed')
            send({'type': 'error', 'message': exc.detail if isinstance(exc, HTTPException)
                  else 'Answer could not be completed. Please try again.'})
        finally:
            _ANSWER_STREAM_SLOTS.release()

    async def body():
        worker = asyncio.create_task(asyncio.to_thread(work))
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(events.get(), timeout=0.25)
                except asyncio.TimeoutError:
                    if worker.done() and events.empty():
                        break
                    continue
                yield json.dumps(event) + '\n'
                if event['type'] in ('final', 'error'):
                    break
        finally:
            run.cancelled.set()
            # A Python thread cannot be killed while waiting for HTTP headers.
            # It retains its capacity slot until the bounded model call returns;
            # checkpoints prevent further generation/session publication.
            worker.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
    return StreamingResponse(body(), media_type='application/x-ndjson',
                             headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


def _ask(req):
    run = current_run()
    if run:
        run.event('stage', stage='retrieving')
    static = classify_conversational_intent(req.query)
    if static is not None:
        return {'mode':'static','results':[],'citations':[],'warning':None,'status':'success',
                'answer':static.text,'answerMode':'static','staticCategory':static.category}
    memory = _memory(req.repoId)
    session_id = ChatWindow.open(req.repoId, req.sessionId)
    root = _REGISTERED_REPOS[req.repoId]['rootPath']
    active = SnapshotStore(root, req.repoId, DEFAULT_DATA_DIR).active() or {}
    followup = bool(re.search(r'\b(?:it|its|their|them|that|this|earlier|previous|above)\b', req.query, re.I))
    if run:
        run.cache_allowed = not followup
    context = ChatWindow.context(req.repoId, session_id, root, active.get('id')) if followup else {'status': 'not_needed', 'topics': '', 'turn': None}
    deictic = bool(re.search(r'\b(?:it|its|their|them|that|this)\b', req.query, re.I))
    if deictic and (context['status'] == 'stale' or context['turn'] and context['turn']['target'] is None):
        return {'mode': 'clarification', 'results': [], 'citations': [], 'warning': None,
                'status': 'ambiguous', 'answerMode': 'evidence',
                'answer': 'Which function or file do you mean? Name it so I can check current repository evidence.',
                'sessionId': session_id, 'contextStatus': context['status'] if context['status'] == 'stale' else 'ambiguous'}
    retrieval_query = req.query
    if context['turn'] and context['turn']['target']:
        target = context['turn']['target']
        retrieval_query = _resolved_followup_query(req.query, target)
    elif followup and context['turn']:
        retrieval_query = f'{req.query} (regarding: {context["turn"]["question"][:300]})'[:2000]
    # Recover the common missing-space form "what doesgraph.py do" before
    # file routing; the original question remains intact in chat history.
    retrieval_query = re.sub(r'\b(what\s+does)(?=[A-Za-z_]\w*\.py\b)', r'\1 ', retrieval_query, flags=re.I)
    failure = failure_question(req.query)
    with timed('retrieval'):
        retrieval = search_code(req.model_copy(update={'query': retrieval_query,
            'limit': min(20, req.limit * 4) if failure else req.limit}))
    checkpoint()
    # The verified relationship graph covers checker-bound JS/TS calls. For a
    # source-scoped Python follow-up, retrieve the exact definition instead of
    # treating absent graph edges as evidence that the function makes no calls.
    if (not retrieval.get('results') and context['turn'] and context['turn']['target']
            and context['turn']['target']['path'].endswith('.py')
            and retrieval.get('intent') == 'callees'):
        target = context['turn']['target']
        definition = search_code(req.model_copy(update={
            'query': f"Where is `{target['name']}` defined? in {target['path']}", 'limit': 5}))
        matches = [row for row in definition.get('results', [])
                   if row.get('name') == target['name'] and row.get('path') == target['path']]
        if len(matches) == 1:
            retrieval = {**definition, 'results': matches, 'mode': 'source-calls',
                         'intent': 'callees', 'warning': None}
    if failure:
        retrieval['results'] = rank_failure_evidence(root, retrieval['results'], req.limit)
    topics = context['topics'][:900]
    try:
        terms = {term.casefold() for term in re.findall(r'[A-Za-z_][A-Za-z_0-9]{3,}', req.query)}
        matching = [row for row in memory.facts() if row['current'] and
                    terms.intersection(re.findall(r'[A-Za-z_][A-Za-z_0-9]{3,}', row['text'].casefold() + ' ' + row['path'].casefold()))]
        if matching:
            topics += ' | Source-linked notes (check against evidence): ' + ' | '.join(
                f"{row['text']} [{row['path']}]" for row in matching[:2])[:300]
    except (ValueError, OSError, sqlite3.Error):
        pass
    try:
        preferences = '; '.join(row['text'] for row in PersonalPreferences(config.DEFAULT_DATA_DIR).list())[:300]
    except (ValueError, OSError, sqlite3.Error):
        preferences = ''
    with timed('answer'):
        result = answer_question(root,req.query,retrieval, topics, preferences) if topics or preferences else answer_question(root,req.query,retrieval)
    checkpoint()
    if retrieval.get('knowledgeSourceHash'):
        from knowledge_base.synchronization import observe_sources
        try:
            with timed('repository_freshness'):
                current = observe_sources(root)['digest']==retrieval['knowledgeSourceHash']
        except (OSError,ValueError): current = False
    else: current = True
    if not current:
        result.pop('answerSupport', None)
        result.pop('answerValidation', None)
        result.update(results=[],citations=[],status='not_found',answerMode='evidence',
            answer='Saved repository files changed during this answer. Synchronization is updating the index; ask again after it completes.',
            warning='Answer discarded because its knowledge snapshot is stale.')
        result['synchronization']['fresh'] = False
    checkpoint()
    result['sessionId'] = session_id
    result['contextStatus'] = context['status']
    if result.get('status') not in ('stale_index', 'error') and result.get('answer') and result.get('results'):
        unique = {(row.get('name'), row.get('path')) for row in result['results'] if row.get('name') and row.get('path')}
        target = context['turn']['target'] if deictic and context['turn'] and context['turn']['target'] else None
        if target is None and len(unique) == 1:
            name, path = next(iter(unique))
            target = {'name': name, 'path': path}
        ChatWindow.record(req.repoId, session_id, question=req.query, answer=result['answer'], redact=_redact_secrets,
                          snapshot_id=retrieval.get('knowledgeSnapshotId'), sources=result.get('citations', []),
                          target=target)
    return result


from hybrid_api import create_hybrid_router
app.include_router(create_hybrid_router(sys.modules[__name__]))


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run("api:app", host="127.0.0.1", port=int(os.environ.get("CODEMIND_PORT", "8000")))
