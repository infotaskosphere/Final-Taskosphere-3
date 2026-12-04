"""Portable Taskosphere application backup / restore.

The portable .taskosphere file is a single encrypted container. It stores a
manifest, MongoDB documents in Canonical Extended JSON (BSON type preserving),
and index definitions. Full backups cover the complete application MongoDB
collection set. Custom backups can select modules or individual collections.

Authentication sessions/tokens are never exported. The current administrator's
live authentication credentials are preserved during restore so the restore
cannot lock the active administrator out of the application.
"""

from __future__ import annotations

import base64
import asyncio
import inspect
import json
import logging
import hashlib
import os
import secrets
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from typing import Any

import bson
from bson import ObjectId, json_util
from pymongo import ReturnDocument
from motor.motor_asyncio import AsyncIOMotorGridFSBucket
from bson.json_util import CANONICAL_JSON_OPTIONS
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask

from backend import portable_secrets
from backend import onx_format
from backend.dependencies import DB_NAME, MONGO_URL, client, db, get_current_user, get_user_permissions
from backend.models import User
from backend.permission_governance import GOVERNED_MODULES

logger = logging.getLogger(__name__)

# Backup is a Permission Governance capability. Administrators retain their
# bypass; other users must be explicitly approved for this flag before they
# can create or inspect backups. Restore remains administrator-only.
GOVERNED_MODULES.setdefault(
    "backup_restore",
    {"flag": "can_view_backup_restore", "label": "Backup & Restore"},
)

router = APIRouter(prefix="/app-backup", tags=["Application Backup"])

FORMAT_MAGIC = b"TASKOSPHERE-BACKUP-V1\n"
FORMAT_VERSION = 1
PBKDF2_ITERATIONS = 390_000
CHUNK_SIZE = 1024 * 1024
MAX_BACKUP_UPLOAD_BYTES = 100 * 1024 * 1024
NEW_BACKUP_EXTENSION = onx_format.ONX_EXTENSION  # compressed + encrypted, Taskosphere-only
LEGACY_BACKUP_EXTENSIONS = {".onenexa", ".taskosphere"}
SUPPORTED_BACKUP_EXTENSIONS = {NEW_BACKUP_EXTENSION, *LEGACY_BACKUP_EXTENSIONS}
BACKUP_HISTORY_COLLECTION = "backup_history"
BACKUP_GRIDFS_BUCKET = "taskosphere_backups"
BACKUP_JOBS_COLLECTION = "backup_jobs"
MAX_BACKUP_ATTEMPTS = 2

EXCLUDED_COLLECTIONS = {
    "sessions", "refresh_tokens", "access_tokens", "password_resets",
    "password_reset_tokens", "verification_tokens", "email_verification_tokens",
    "oauth_states", "oauth_tokens", "rate_limits",
    "staff_activity", "system_logs", "system_metrics", "integration_logs", "security_events",
    BACKUP_HISTORY_COLLECTION,
    BACKUP_JOBS_COLLECTION,
    f"{BACKUP_GRIDFS_BUCKET}.files",
    f"{BACKUP_GRIDFS_BUCKET}.chunks",
}

AUTH_FIELDS_TO_PRESERVE = {
    "password", "password_hash", "hashed_password", "hash", "auth_provider",
    "google_id", "google_sub", "mfa_secret", "two_factor_secret",
    "reset_token", "reset_token_expires", "verification_token",
    "token_version", "session_version", "security_stamp",
    # The restoring administrator keeps the email(s) they sign in with; a
    # backup from another installation must not change their login.
    "email", "email_normalized", "login_emails", "status",
}

USER_LINKED_FIELDS = {
    "user_id", "created_by", "updated_by", "owner_id", "assigned_to",
    "assigned_to_user_id", "employee_id", "requested_by", "approved_by",
    "decided_by", "actor_user_id", "admin_id", "manager_id", "staff_id",
}

MODULE_COLLECTION_MAP = {
    "taskosphere": {"tasks", "todos", "reminders", "notification_history", "notifications"},
    "records": {"clients", "knowledge_base", "learning_events", "documents", "passwords"},
    "proposals": {"leads", "quotations", "proposals", "client_discussions", "client_activities"},
    "finix": {
        "invoices", "payments", "purchase_invoices", "purchase_payments", "purchases",
        "bank_accounts", "bank_transactions", "chart_of_accounts", "journal_entries", "journal_lines",
    },
    "people_matrix": {"attendance", "leave_requests", "payroll_records", "hr_records", "performance_records", "recruitment"},
    "compliance": {"compliance", "gst_reconciliation", "roc_records", "salary_slips", "due_dates"},
    "automation": {"workflow_definitions", "workflow_instances", "workflow_history", "approval_requests", "approval_history", "automation_rules", "business_events", "workflow_audit"},
    "analytics": {"analytics_data", "kpi_history", "recommendation_history", "learning_audit"},
    "settings": {"settings", "app_settings", "general_settings", "email_settings", "whatsapp_settings", "automation_settings", "feature_settings", "user_settings", "notification_settings", "integration_settings", "role_definitions"},
}


def _is_admin(user: User) -> bool:
    role = getattr(user, "role", "")
    # User.role is a UserRole enum: on Python 3.11+ str(UserRole.admin) is
    # "UserRole.admin", which locked every administrator out of restore.
    return str(getattr(role, "value", role)).lower() == "admin"


def _require_backup_access(user: User) -> None:
    if _is_admin(user):
        return
    permissions = get_user_permissions(user)
    if permissions.get("can_view_backup_restore", False):
        return
    raise HTTPException(status_code=403, detail="Backup access has not been approved for your account.")


def _require_admin(user: User) -> None:
    if _is_admin(user):
        return
    raise HTTPException(status_code=403, detail="Only an administrator can restore an application backup.")


def _raw_db():
    # Final-Taskosphere-3 exposes the active Motor/Mongo mock database
    # directly through backend.dependencies.db.
    return db


def _job_crypto_key() -> bytes:
    source = (
        os.getenv("SECRET_KEY")
        or os.getenv("JWT_SECRET")
        or f"{MONGO_URL or ''}|{DB_NAME}"
    ).encode("utf-8")
    return hashlib.sha256(source).digest()


def _protect_job_password(password: str) -> str:
    nonce = secrets.token_bytes(12)
    encryptor = Cipher(algorithms.AES(_job_crypto_key()), modes.GCM(nonce)).encryptor()
    ciphertext = encryptor.update(password.encode("utf-8")) + encryptor.finalize()
    return base64.b64encode(nonce + encryptor.tag + ciphertext).decode("ascii")


def _unprotect_job_password(value: str) -> str:
    payload = base64.b64decode(str(value).encode("ascii"))
    nonce, tag, ciphertext = payload[:12], payload[12:28], payload[28:]
    decryptor = Cipher(algorithms.AES(_job_crypto_key()), modes.GCM(nonce, tag)).decryptor()
    return (decryptor.update(ciphertext) + decryptor.finalize()).decode("utf-8")


async def _persist_backup_job(progress_id: str, current_user: User, password: str, requested):
    raw = _raw_db()
    now = datetime.now(timezone.utc)
    await raw[BACKUP_JOBS_COLLECTION].update_one(
        {"_id": progress_id},
        {"$set": {
            "type": "application_backup",
            "owner_user_id": _s(current_user.id),
            "company_id": _s(getattr(current_user, "company_id", None)),
            "requested": requested,
            "password_encrypted": _protect_job_password(password),
            "status": "queued",
            "phase": "queued",
            "percent": 0.0,
            "processed_documents": 0,
            "total_documents": 0,
            "processed_bytes": 0,
            "total_bytes": 0,
            "eta_seconds": None,
            "elapsed_seconds": 0.0,
            "current_collection": None,
            "download_ready": False,
            "created_at": now,
            "updated_at": now,
        }},
        upsert=True,
    )


async def _persist_backup_progress(progress_id: str, values: dict):
    try:
        raw = _raw_db()
        phase = str(values.get("phase") or "")
        # Keep queued jobs queued. The initial _set_backup_progress() runs
        # asynchronously and must not race _persist_backup_job() by changing
        # a fresh queued job into a heartbeat-protected running job.
        status = (
            "queued"
            if phase == "queued"
            else "ready"
            if phase == "ready"
            else "error"
            if phase == "error"
            else "running"
        )
        payload = dict(values)
        # Queued state is written atomically by _persist_backup_job(). Do not
        # write status="queued" from this asynchronous progress callback after
        # a worker has already claimed the job, otherwise a second worker can
        # claim the same job while the first worker is still running.
        if status != "queued":
            payload["status"] = status
        payload["updated_at"] = datetime.now(timezone.utc)
        if status == "running":
            payload["worker_heartbeat_at"] = datetime.now(timezone.utc)
        await raw[BACKUP_JOBS_COLLECTION].update_one(
            {"_id": progress_id},
            {"$set": payload},
            upsert=False,
        )
    except Exception:
        logger.debug("Durable backup progress update failed for %s", progress_id, exc_info=True)


async def _claim_backup_job(raw):
    stale = datetime.now(timezone.utc).timestamp() - 120
    stale_dt = datetime.fromtimestamp(stale, timezone.utc)
    try:
        job = await raw[BACKUP_JOBS_COLLECTION].find_one_and_update(
            {
                "type": "application_backup",
                "$or": [
                    {"status": "queued"},
                    {"status": "running", "worker_heartbeat_at": {"$lt": stale_dt}},
                    {"status": "running", "worker_heartbeat_at": None},
                ],
            },
            {
                "$set": {
                    "status": "running",
                    "phase": "queued",
                    "worker_heartbeat_at": datetime.now(timezone.utc),
                    "updated_at": datetime.now(timezone.utc),
                },
                "$inc": {"attempts": 1},
            },
            sort=[("created_at", 1)],
            return_document=ReturnDocument.AFTER,
        )
        if job:
            logger.info(
                "Backup job claimed: id=%s attempt=%s owner=%s db=%s",
                job.get("_id"),
                job.get("attempts"),
                job.get("owner_user_id"),
                DB_NAME,
            )
        return job
    except (AttributeError, TypeError):
        job = await raw[BACKUP_JOBS_COLLECTION].find_one({"type": "application_backup", "status": "queued"})
        if not job:
            return None
        await raw[BACKUP_JOBS_COLLECTION].update_one(
            {"_id": job["_id"]},
            {
                "$set": {"status": "running", "phase": "queued", "worker_heartbeat_at": datetime.now(timezone.utc)},
                "$inc": {"attempts": 1},
            },
        )
        job["status"] = "running"
        job["attempts"] = int(job.get("attempts") or 0) + 1
        return job


async def run_backup_worker_forever():
    logger.info(
        "Backup worker started. pid=%s db=%s mongo_configured=%s",
        os.getpid(),
        DB_NAME,
        bool(MONGO_URL),
    )
    raw = _raw_db()
    while True:
        try:
            job = await _claim_backup_job(raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A transient Mongo error must never kill the worker loop,
            # otherwise every later backup would sit in "queued" forever.
            logger.error("Backup worker could not poll for jobs: %s", exc, exc_info=True)
            await asyncio.sleep(5)
            continue
        if not job:
            await asyncio.sleep(1)
            continue
        progress_id = _s(job.get("_id"))
        if int(job.get("attempts") or 0) > MAX_BACKUP_ATTEMPTS:
            # This job was already claimed several times and never finished,
            # i.e. it keeps crashing the worker (typically out of memory).
            # Fail it permanently instead of crash-looping the server.
            logger.error("Backup job %s abandoned after %s attempts.", progress_id, job.get("attempts"))
            await raw[BACKUP_JOBS_COLLECTION].update_one(
                {"_id": progress_id},
                {"$set": {
                    "status": "error",
                    "phase": "error",
                    "error": (
                        "Backup stopped: it was attempted repeatedly and the server "
                        "ran out of resources or restarted each time. Try a smaller "
                        "selection (One Module / Selected Data) or increase server memory."
                    ),
                    "download_ready": False,
                    "updated_at": datetime.now(timezone.utc),
                }},
            )
            continue
        try:
            owner_user_id = _s(job.get("owner_user_id"))
            user_doc = await raw.users.find_one({
                "$or": [
                    {"id": owner_user_id},
                    {"_id": ObjectId(owner_user_id) if ObjectId.is_valid(owner_user_id) else None},
                    {"_id": owner_user_id}
                ]
            }) if owner_user_id else None

            if user_doc:
                user_dict = dict(user_doc)
                user_dict.pop("_id", None)
                for k, v in list(user_dict.items()):
                    if v == "":
                        user_dict[k] = None
                try:
                    current_user = User.model_validate(user_dict)
                except Exception:
                    current_user = User(
                        id=owner_user_id or "admin",
                        email=user_dict.get("email") or "admin@taskosphere.com",
                        name=user_dict.get("name") or "Administrator",
                        role=user_dict.get("role") or "admin"
                    )
            else:
                current_user = User(
                    id=owner_user_id or "admin",
                    email="admin@taskosphere.com",
                    name="Administrator",
                    role="admin"
                )
            password = _unprotect_job_password(job.get("password_encrypted") or "")

            async def _heartbeat():
                # Keeps the job marked alive during long silent phases
                # (encrypting / uploading) so it is not re-claimed as stale.
                while True:
                    await asyncio.sleep(20)
                    try:
                        await raw[BACKUP_JOBS_COLLECTION].update_one(
                            {"_id": progress_id, "status": "running"},
                            {"$set": {"worker_heartbeat_at": datetime.now(timezone.utc)}},
                        )
                    except Exception:
                        pass

            hb = asyncio.get_running_loop().create_task(_heartbeat())
            try:
                await _run_backup_job(progress_id, current_user, password, job.get("requested"))
            finally:
                hb.cancel()
        except Exception as exc:
            logger.error("Backup worker job %s failed: %s", progress_id, exc, exc_info=True)
            await raw[BACKUP_JOBS_COLLECTION].update_one(
                {"_id": progress_id},
                {"$set": {
                    "status": "error",
                    "phase": "error",
                    "error": f"Backup worker failed: {exc}",
                    "download_ready": False,
                    "updated_at": datetime.now(timezone.utc),
                }},
            )


_INLINE_BACKUP_WORKER_TASK = None
_BACKUP_WORKER_PROC = None
_BACKUP_WORKER_INFO = {
    "mode": None,
    "pid": None,
    "restarts": 0,
    "last_exit_code": None,
    "last_exit_at": None,
}


async def _supervise_backup_worker_process():
    """Run the backup worker as a separate, low-priority OS process.

    Exporting a database is CPU/memory heavy. Doing it inside the web process
    starves the API (health checks and polling time out -> 502 / "Network
    Error") and an out-of-memory kill takes the whole API down. A child
    process keeps the API responsive and, if the child dies, the API keeps
    running and the child is restarted with a back-off.
    """
    global _BACKUP_WORKER_PROC
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    backoff = 5
    while True:
        started = time.monotonic()
        try:
            def _lower_priority():
                try:
                    os.nice(10)
                except Exception:
                    pass

            _BACKUP_WORKER_PROC = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "backend.backup_restore",
                cwd=root,
                env={**os.environ, "BACKUP_WORKER_CHILD": "1", "PYTHONUNBUFFERED": "1"},
                preexec_fn=_lower_priority,
            )
            _BACKUP_WORKER_INFO.update(mode="process", pid=_BACKUP_WORKER_PROC.pid)
            logger.info("Backup worker process started (pid=%s).", _BACKUP_WORKER_PROC.pid)
            code = await _BACKUP_WORKER_PROC.wait()
            _BACKUP_WORKER_INFO.update(
                last_exit_code=code,
                last_exit_at=datetime.now(timezone.utc).isoformat(),
                pid=None,
                restarts=_BACKUP_WORKER_INFO["restarts"] + 1,
            )
            logger.error("Backup worker process exited with code %s; restarting in %ss.", code, backoff)
        except asyncio.CancelledError:
            proc = _BACKUP_WORKER_PROC
            if proc and proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass
            raise
        except Exception as exc:
            # Could not spawn a subprocess on this platform: fall back to
            # running the worker inside this process.
            logger.error("Could not start backup worker process (%s); running in-process.", exc)
            _BACKUP_WORKER_INFO.update(mode="in-process")
            await run_backup_worker_forever()
            return
        backoff = 5 if (time.monotonic() - started) > 60 else min(backoff * 2, 120)
        await asyncio.sleep(backoff)


def start_inline_backup_worker():
    """Start the backup worker from the API process (see supervisor above).

    Backup jobs are queued in MongoDB and only processed by a worker. If the
    separate Render worker service is not deployed, jobs stay "queued" at 0%.
    Job claiming is atomic, so running this next to a dedicated worker is safe.
    Env: BACKUP_INLINE_WORKER=false disables it;
         BACKUP_INLINE_WORKER_MODE=thread runs it inside the API process.
    """
    global _INLINE_BACKUP_WORKER_TASK
    if os.getenv("BACKUP_INLINE_WORKER", "true").strip().lower() in {"0", "false", "no", "off"}:
        logger.info("Inline backup worker disabled via BACKUP_INLINE_WORKER.")
        return None
    if _INLINE_BACKUP_WORKER_TASK and not _INLINE_BACKUP_WORKER_TASK.done():
        return _INLINE_BACKUP_WORKER_TASK
    loop = asyncio.get_running_loop()

    # On the Render API service, prefer the in-process worker unless an
    # explicit mode is configured. This is the reliable fallback when the
    # dedicated Render background-worker service has not been synced yet.
    # The worker service itself runs "python -m backend.backup_restore" and
    # therefore does not execute this startup hook.
    configured_mode = os.getenv("BACKUP_INLINE_WORKER_MODE", "").strip().lower()
    worker_mode = configured_mode or "thread"

    logger.info(
        "Backup inline worker configuration: mode=%s service=%s db=%s mongo_configured=%s",
        worker_mode,
        os.getenv("RENDER_SERVICE_NAME", "unknown"),
        DB_NAME,
        bool(MONGO_URL),
    )

    if worker_mode == "thread" or worker_mode != "process":
        _BACKUP_WORKER_INFO.update(mode="in-process", pid=os.getpid())
        _INLINE_BACKUP_WORKER_TASK = loop.create_task(run_backup_worker_forever())
    else:
        _INLINE_BACKUP_WORKER_TASK = loop.create_task(_supervise_backup_worker_process())
    return _INLINE_BACKUP_WORKER_TASK


def _backup_gridfs(raw):
    return AsyncIOMotorGridFSBucket(raw, bucket_name=BACKUP_GRIDFS_BUCKET, chunk_size_bytes=CHUNK_SIZE)

# Older backups are removed automatically so History never fills the database
# (the hosted cluster has a small storage quota). BACKUP_HISTORY_KEEP=0 keeps all.
BACKUP_HISTORY_KEEP = int(os.getenv("BACKUP_HISTORY_KEEP", "5") or 5)


async def _prune_backup_history(raw, query: dict) -> int:
    if BACKUP_HISTORY_KEEP <= 0:
        return 0
    rows = await raw[BACKUP_HISTORY_COLLECTION].find(
        query, {"_id": 1, "artifact_file_id": 1}
    ).sort("created_at", -1).to_list(1000)
    removed = 0
    for row in rows[BACKUP_HISTORY_KEEP:]:
        artifact_id = row.get("artifact_file_id")
        if artifact_id is not None and not isinstance(artifact_id, ObjectId):
            artifact_id = ObjectId(artifact_id) if ObjectId.is_valid(str(artifact_id)) else None
        if artifact_id is not None:
            try:
                await _backup_gridfs(raw).delete(artifact_id)
            except Exception:
                logger.warning("Old backup artifact %s could not be removed", artifact_id, exc_info=True)
        await raw[BACKUP_HISTORY_COLLECTION].delete_one({"_id": row["_id"]})
        removed += 1
    return removed



async def _ensure_backup_history_indexes(raw):
    await raw[BACKUP_HISTORY_COLLECTION].create_index([("created_at", -1)])
    await raw[BACKUP_HISTORY_COLLECTION].create_index([("artifact_file_id", 1)], sparse=True)


def _history_document(doc: dict) -> dict:
    size = int(doc.get("file_size_bytes") or 0)
    return {
        "id": str(doc.get("_id")),
        "filename": doc.get("filename"),
        "created_at": doc.get("created_at"),
        "created_by": doc.get("created_by_name") or "Administrator",
        "mode": doc.get("mode") or "full",
        "source_application": doc.get("source_application") or "Final-Taskosphere-3",
        "collection_count": int(doc.get("collection_count") or 0),
        "document_count": int(doc.get("document_count") or 0),
        "file_size_bytes": size,
        "collections": doc.get("collections") or [],
        "deletable": bool(doc.get("artifact_file_id")),
    }


async def _persist_backup_history(output: str, filename: str, manifest: dict, current_user: User):
    raw = _raw_db()
    try:
        await _ensure_backup_history_indexes(raw)
    except Exception:
        pass
    history_id = ObjectId()
    artifact_id = None
    stream = None
    file_size = os.path.getsize(output)
    try:
        bucket = _backup_gridfs(raw)
        stream = bucket.open_upload_stream(
            filename,
            chunk_size_bytes=CHUNK_SIZE,
            metadata={
                "format": "onenexa",
                "backupHistoryId": str(history_id),
                "sourceApplication": manifest.get("source_application") or "Final-Taskosphere-3",
                "version": manifest.get("version", FORMAT_VERSION),
            },
        )
        artifact_id = stream._id
        with open(output, "rb") as source:
            while True:
                chunk = source.read(CHUNK_SIZE)
                if not chunk:
                    break
                await stream.write(chunk)
        await stream.close()
        stream = None

        collections = sorted((manifest.get("collections") or {}).keys())
        document_count = sum(
            int(meta.get("documents") or 0)
            for meta in (manifest.get("collections") or {}).values()
        )
        await raw[BACKUP_HISTORY_COLLECTION].insert_one({
            "_id": history_id,
            "created_at": datetime.now(timezone.utc),
            "created_by": _s(getattr(current_user, "id", None)),
            "created_by_name": getattr(current_user, "full_name", None) or getattr(current_user, "name", None) or getattr(current_user, "email", None) or "Administrator",
            "filename": filename,
            "mode": "full" if manifest.get("selection") == "full" else "custom",
            "source_application": manifest.get("source_application") or "Final-Taskosphere-3",
            "collections": collections,
            "collection_count": len(collections),
            "document_count": document_count,
            "file_size_bytes": file_size,
            "artifact_file_id": artifact_id,
            "format_version": manifest.get("version", FORMAT_VERSION),
        })
        try:
            await _prune_backup_history(raw, {})
        except Exception:
            logger.warning("Backup history pruning failed", exc_info=True)
        return history_id
    except Exception as exc:
        logger.warning("Could not persist backup artifact to GridFS (%s). Proceeding with local artifact fallback.", exc)
        artifact_id = None

        collections = sorted((manifest.get("collections") or {}).keys())
        document_count = sum(
            int(meta.get("documents") or 0)
            for meta in (manifest.get("collections") or {}).values()
        )
        await raw[BACKUP_HISTORY_COLLECTION].insert_one({
            "_id": history_id,
            "created_at": datetime.now(timezone.utc),
            "created_by": _s(getattr(current_user, "id", None)),
            "created_by_name": getattr(current_user, "full_name", None) or getattr(current_user, "name", None) or getattr(current_user, "email", None) or "Administrator",
            "filename": filename,
            "mode": "full" if manifest.get("selection") == "full" else "custom",
            "source_application": manifest.get("source_application") or "Final-Taskosphere-3",
            "collections": collections,
            "collection_count": len(collections),
            "document_count": document_count,
            "file_size_bytes": file_size,
            "artifact_file_id": artifact_id,
            "format_version": manifest.get("version", FORMAT_VERSION),
        })
        return history_id
    except Exception:
        if stream is not None:
            try:
                await stream.abort()
            except Exception:
                pass
        if artifact_id is not None:
            try:
                await bucket.delete(artifact_id)
            except Exception:
                pass
        raise


def _key(password: str, salt: bytes) -> bytes:
    if len(password or "") < 8:
        raise HTTPException(status_code=400, detail="Backup password must be at least 8 characters.")
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=PBKDF2_ITERATIONS).derive(password.encode("utf-8"))


def _header(salt: bytes, nonce: bytes) -> bytes:
    metadata = {"format": "taskosphere-backup", "version": FORMAT_VERSION, "cipher": "AES-256-GCM", "kdf": "PBKDF2-HMAC-SHA256", "iterations": PBKDF2_ITERATIONS, "salt": base64.b64encode(salt).decode(), "nonce": base64.b64encode(nonce).decode()}
    return FORMAT_MAGIC + json.dumps(metadata, separators=(",", ":")).encode() + b"\n"


def _read_header(handle):
    if handle.readline() != FORMAT_MAGIC:
        raise HTTPException(status_code=400, detail="Invalid Taskosphere backup file.")
    try:
        metadata = json.loads(handle.readline().decode())
        if metadata.get("format") != "taskosphere-backup" or metadata.get("version") != FORMAT_VERSION:
            raise ValueError("unsupported backup version")
        salt = base64.b64decode(metadata["salt"])
        nonce = base64.b64decode(metadata["nonce"])
        if len(salt) != 16 or len(nonce) != 12:
            raise ValueError("invalid encryption parameters")
        return salt, nonce
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid backup header: {exc}") from exc


def _encrypt(
    zip_path: str,
    output_path: str,
    password: str,
    progress_id: str | None = None,
    progress_start: float = 90.0,
    progress_end: float = 100.0,
    started_at: float | None = None,
) -> None:
    salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
    encryptor = Cipher(algorithms.AES(_key(password, salt)), modes.GCM(nonce)).encryptor()
    total_bytes = max(1, os.path.getsize(zip_path))
    encrypted_bytes = 0
    with open(output_path, "wb") as out, open(zip_path, "rb") as source:
        out.write(_header(salt, nonce))
        while chunk := source.read(CHUNK_SIZE):
            encrypted_bytes += len(chunk)
            out.write(encryptor.update(chunk))
            if progress_id:
                elapsed = max(0.001, time.monotonic() - (started_at or time.monotonic()))
                stage_percent = min(100.0, (encrypted_bytes / total_bytes) * 100.0)
                percent = progress_start + ((progress_end - progress_start) * stage_percent / 100.0)
                remaining = total_bytes - encrypted_bytes
                speed = encrypted_bytes / elapsed if encrypted_bytes else 0.0
                eta = (remaining / speed) if speed > 0 else None
                _set_backup_progress(
                    progress_id,
                    phase="encrypting",
                    percent=round(percent, 2),
                    processed_bytes=encrypted_bytes,
                    total_bytes=total_bytes,
                    eta_seconds=round(eta, 1) if eta is not None else None,
                    elapsed_seconds=round(elapsed, 1),
                    current_collection=None,
                )
        out.write(encryptor.finalize())
        out.write(encryptor.tag)


def _decrypt(source_path: str, password: str) -> str:
    if onx_format.is_onx(source_path):
        try:
            return onx_format.read_onx(source_path, password)
        except onx_format.OnxError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _decrypt_legacy(source_path, password)


def _write_onx_with_progress(
    zip_path: str,
    output_path: str,
    password: str,
    progress_id: str | None = None,
    progress_start: float = 90.0,
    progress_end: float = 100.0,
    started_at: float | None = None,
) -> None:
    """Compress (zstd) + encrypt the finished backup into a .onx file."""
    last = [0.0]

    def report(done: int, total: int) -> None:
        now = time.monotonic()
        if now - last[0] < 0.5 and done < total:
            return
        last[0] = now
        _set_backup_progress(
            progress_id,
            phase="encrypting",
            percent=round(progress_start + (progress_end - progress_start) * done / max(1, total) * 0.99, 2),
            processed_bytes=done,
            total_bytes=total,
            current_collection="Compressing and encrypting…",
            elapsed_seconds=round(now - (started_at or now), 1),
        )

    try:
        onx_format.write_onx(zip_path, output_path, password, progress=report)
    except onx_format.OnxError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _decrypt_legacy(source_path: str, password: str) -> str:
    with open(source_path, "rb") as source:
        salt, nonce = _read_header(source)
        payload = source.read()
    if len(payload) <= 16:
        raise HTTPException(status_code=400, detail="Backup payload is incomplete.")
    ciphertext, tag = payload[:-16], payload[-16:]
    try:
        decryptor = Cipher(algorithms.AES(_key(password, salt)), modes.GCM(nonce, tag)).decryptor()
        plaintext = decryptor.update(ciphertext) + decryptor.finalize()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Backup password is incorrect or the backup is corrupted.") from exc
    fd, path = tempfile.mkstemp(prefix="taskosphere-restore-", suffix=".zip")
    os.close(fd)
    with open(path, "wb") as out:
        out.write(plaintext)
    return path


def _dump(value: Any) -> str:
    return json_util.dumps(value, json_options=CANONICAL_JSON_OPTIONS)


def _dump_batch(values: list[Any]) -> bytes:
    return (chr(10).join(_dump(value) for value in values) + chr(10)).encode("utf-8")


def _load(value: str) -> Any:
    return json_util.loads(value, json_options=CANONICAL_JSON_OPTIONS)


def _s(value: Any) -> str:
    return str(value).strip() if value is not None else ""


async def _application_context(user: User):
    """Return application-wide backup context.

    Final-Taskosphere-3 is a single application/database and does not use the
    multi-customer/license model. Backup scope is therefore the
    complete application data set (excluding security/session collections).
    """
    raw = _raw_db()
    users = await raw.users.find({}).to_list(100000)
    user_ids = {_s(u.get("id")) for u in users if u.get("id")}
    user_ids.update(_s(u.get("_id")) for u in users if u.get("_id") is not None)
    user_ids.add(_s(user.id))
    return user_ids


async def _resolve_collections(user: User, requested: list[str] | None):
    raw = _raw_db()
    list_names = getattr(raw, "list_collection_names", None)
    available = (
        sorted(set(await list_names()) - EXCLUDED_COLLECTIONS)
        if callable(list_names)
        else sorted(set(getattr(raw, "_collections", {}).keys()) - EXCLUDED_COLLECTIONS)
    )
    if not requested:
        selected = available
    else:
        requested_set = {name for name in requested if name in available}
        if not requested_set:
            raise HTTPException(status_code=400, detail="No valid backup collections were selected.")
        selected = sorted(requested_set)
    return selected


# ---------------------------------------------------------------------------
# Module-wise cumulative backup helpers
# ---------------------------------------------------------------------------
def _backup_module_for_collection(name: str) -> str:
    for module_name, module_collections in MODULE_COLLECTION_MAP.items():
        if name in module_collections:
            return module_name
    return "other"


def _order_backup_collections(selected: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    groups: dict[str, list[str]] = {}
    for name in selected:
        module_name = _backup_module_for_collection(name)
        groups.setdefault(module_name, []).append(name)

    ordered: list[str] = []
    module_order = list(MODULE_COLLECTION_MAP.keys()) + ["other"]
    for module_name in module_order:
        for name in sorted(groups.get(module_name, [])):
            ordered.append(name)

    return ordered, groups


# ---------------------------------------------------------------------------
# Resumable, proxy-safe artifact streaming
# ---------------------------------------------------------------------------
# Motor's ``open_download_stream`` is a coroutine and MUST be awaited. It was
# previously used un-awaited, so the response generator raised AttributeError
# *after* the 200 headers had been sent. The proxy then returned 502 (no CORS
# header), which the browser reported as "Network Error". Downloads are also
# served with Range support so an interrupted transfer can resume instead of
# restarting, and are marked ``Content-Encoding: identity`` so GZipMiddleware
# does not try to compress an already-encrypted (incompressible) payload.
def _parse_range_header(header: str | None, size: int):
    if not header or size <= 0 or not header.lower().startswith("bytes="):
        return None
    spec = header[6:].split(",")[0].strip()
    start_text, _, end_text = spec.partition("-")
    try:
        if start_text == "":
            suffix = int(end_text)
            if suffix <= 0:
                return None
            start, end = max(0, size - suffix), size - 1
        else:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
    except ValueError:
        return None
    if start >= size or start > end:
        raise HTTPException(
            status_code=416,
            detail="Requested range is not satisfiable.",
            headers={"Content-Range": f"bytes */{size}"},
        )
    return start, min(end, size - 1)


async def _stream_backup_artifact(request: Request, raw, doc: dict, backup_id: str):
    artifact_id = doc.get("artifact_file_id")
    if not isinstance(artifact_id, ObjectId):
        artifact_id = ObjectId(artifact_id) if ObjectId.is_valid(str(artifact_id)) else None
    if artifact_id is None:
        raise HTTPException(status_code=410, detail="The backup artifact is no longer available.")

    bucket = _backup_gridfs(raw)
    try:
        grid_out = bucket.open_download_stream(artifact_id)
        if inspect.isawaitable(grid_out):
            grid_out = await grid_out
    except Exception as exc:
        logger.error("Backup artifact missing: %s", exc, exc_info=True)
        raise HTTPException(status_code=410, detail="The backup artifact is no longer available.") from exc

    size = int(getattr(grid_out, "length", None) or doc.get("file_size_bytes") or 0)
    byte_range = _parse_range_header(request.headers.get("range"), size)
    start, end = byte_range if byte_range else (0, max(0, size - 1))
    length = (end - start + 1) if size else None

    async def stream_backup():
        skip = start
        remaining = length
        try:
            while remaining is None or remaining > 0:
                chunk = await grid_out.read(CHUNK_SIZE)
                if not chunk:
                    break
                if skip:
                    if len(chunk) <= skip:
                        skip -= len(chunk)
                        continue
                    chunk = chunk[skip:]
                    skip = 0
                if remaining is not None:
                    chunk = chunk[:remaining]
                    remaining -= len(chunk)
                yield chunk
        except Exception:
            logger.error("Backup artifact stream failed for %s", backup_id, exc_info=True)
            raise
        finally:
            try:
                await grid_out.close()
            except Exception:
                pass

    filename = (doc.get("filename") or f"onenexa-backup-{backup_id}{NEW_BACKUP_EXTENSION}").replace('"', "")
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Accept-Ranges": "bytes",
        "Content-Encoding": "identity",
        "Cache-Control": "no-store",
        "X-Backup-Size": str(size),
    }
    status = 200
    if length is not None:
        headers["Content-Length"] = str(length)
    if byte_range:
        status = 206
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        stream_backup(),
        status_code=status,
        media_type="application/octet-stream",
        headers=headers,
    )


@router.get("/info")
async def backup_info(current_user: User = Depends(get_current_user)):
    _require_backup_access(current_user)
    raw = _raw_db()
    users = await raw.users.find({}).to_list(100000)
    list_names = getattr(raw, "list_collection_names", None)
    available = (
        sorted(set(await list_names()) - EXCLUDED_COLLECTIONS)
        if callable(list_names)
        else sorted(set(getattr(raw, "_collections", {}).keys()) - EXCLUDED_COLLECTIONS)
    )
    modules = {module: sorted(set(collections) & set(available)) for module, collections in MODULE_COLLECTION_MAP.items()}
    return {
        "format": "Taskosphere Portable Backup v1",
        "scope": "single_application",
        "user_count": len(users),
        "collections": available,
        "modules": modules,
        "encrypted": True,
        "requires_password": True,
        "mongo_database": DB_NAME,
        "mongo_connection_configured": bool(MONGO_URL),
        "excluded_security_collections": sorted(EXCLUDED_COLLECTIONS),
        "notes": [
            "Full backup includes the complete application MongoDB data set and index definitions.",
            "Live sessions, reset tokens and OAuth state are never exported.",
            "Restore is designed for this standalone Taskosphere application/database and does not depend on commercial tenancy records.",
        ],
    }




# ---------------------------------------------------------------------------
# Backup progress tracking
# ---------------------------------------------------------------------------
# Progress is intentionally kept in-process because it is only used to give
# the browser a live status during the current backup request. The actual
# backup file remains on the server until the response background task removes
# it.
_BACKUP_PROGRESS = {}
_BACKUP_OUTPUTS = {}
_BACKUP_TASKS = {}
_BACKUP_PROGRESS_TTL_SECONDS = 3600
_BACKUP_OUTPUT_TTL_SECONDS = 3600

def _cleanup_backup_output(progress_id: str):
    item = _BACKUP_OUTPUTS.pop(progress_id, None)
    if item:
        try:
            os.unlink(item.get("path", ""))
        except (FileNotFoundError, TypeError):
            pass


async def _expire_backup_output(progress_id: str):
    await asyncio.sleep(_BACKUP_OUTPUT_TTL_SECONDS)
    item = _BACKUP_OUTPUTS.get(progress_id)
    if item and time.time() - float(item.get("created_at", time.time())) >= _BACKUP_OUTPUT_TTL_SECONDS:
        _cleanup_backup_output(progress_id)


_MAIN_EVENT_LOOP = None
_RUNNING_BACKUP_JOBS = set()

def _set_backup_progress(progress_id: str | None, **values):
    if not progress_id:
        return
    now = time.time()
    state = _BACKUP_PROGRESS.get(progress_id, {})
    state.update(values)
    state["updated_at"] = now
    _BACKUP_PROGRESS[progress_id] = state

    payload = dict(values)
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_persist_backup_progress(progress_id, payload))
    except RuntimeError:
        global _MAIN_EVENT_LOOP
        if _MAIN_EVENT_LOOP and _MAIN_EVENT_LOOP.is_running():
            try:
                asyncio.run_coroutine_threadsafe(
                    _persist_backup_progress(progress_id, payload),
                    _MAIN_EVENT_LOOP
                )
            except Exception:
                pass

    cutoff = now - _BACKUP_PROGRESS_TTL_SECONDS
    stale = [
        key for key, item in _BACKUP_PROGRESS.items()
        if item.get("updated_at", now) < cutoff
    ]
    for key in stale:
        _BACKUP_PROGRESS.pop(key, None)


def _get_backup_progress(progress_id: str):
    state = _BACKUP_PROGRESS.get(progress_id)
    if not state:
        raise HTTPException(status_code=404, detail="Backup progress session not found.")
    state = dict(state)
    state.pop("updated_at", None)
    return state


async def _count_collection_documents(raw, name: str) -> int:
    try:
        collection = raw[name]
        estimator = getattr(collection, "estimated_document_count", None)
        if callable(estimator):
            try:
                return int(await asyncio.wait_for(estimator(), timeout=1.0))
            except Exception:
                pass

        counter = getattr(collection, "count_documents", None)
        if callable(counter):
            try:
                return int(await asyncio.wait_for(counter({}), timeout=1.0))
            except Exception:
                pass

        count = 0
        cursor = collection.find({}, {"_id": 1})
        async for _doc in cursor:
            count += 1
            if count > 50000:
                break
        return count
    except Exception:
        return 0


@router.get("/worker-status")
async def backup_worker_status(current_user: User = Depends(get_current_user)):
    """Diagnostics: is the backup worker alive and what happened to recent jobs."""
    _require_backup_access(current_user)
    raw = _raw_db()
    jobs = await raw[BACKUP_JOBS_COLLECTION].find(
        {"type": "application_backup"},
        {"password_encrypted": 0, "requested": 0},
    ).sort("created_at", -1).limit(5).to_list(5)
    for job in jobs:
        job["id"] = _s(job.pop("_id", None))
    proc = _BACKUP_WORKER_PROC
    try:
        import resource
        api_rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)
    except Exception:
        api_rss_mb = None
    return {
        "worker": {
            **_BACKUP_WORKER_INFO,
            "child_alive": bool(proc and proc.returncode is None),
            "inline_task_running": bool(_INLINE_BACKUP_WORKER_TASK and not _INLINE_BACKUP_WORKER_TASK.done()),
            "api_peak_memory_mb": api_rss_mb,
        },
        "recent_jobs": jobs,
    }


@router.get("/create/progress/{progress_id}")
async def backup_create_progress(progress_id: str, current_user: User = Depends(get_current_user)):
    _require_backup_access(current_user)
    if not progress_id or len(progress_id) > 120:
        raise HTTPException(status_code=400, detail="Invalid backup progress id.")

    # In-memory progress is updated live in real-time by the active task
    in_memory = _BACKUP_PROGRESS.get(progress_id)
    if in_memory:
        state = dict(in_memory)
        state.pop("updated_at", None)
        return state

    try:
        raw = _raw_db()
        job = await asyncio.wait_for(
            raw[BACKUP_JOBS_COLLECTION].find_one(
                {"_id": progress_id, "owner_user_id": _s(current_user.id)}
            ),
            timeout=2.0
        )
    except Exception:
        job = None

    if job:
        # Self-healing: if job is sitting in 'queued' state and not yet executing, immediately launch it!
        if job.get("status") == "queued" and progress_id not in _RUNNING_BACKUP_JOBS:
            try:
                raw_pwd = _unprotect_job_password(job.get("password_encrypted") or "")
                req = job.get("requested")
                loop = asyncio.get_running_loop()
                loop.create_task(_run_backup_job(progress_id, current_user, raw_pwd, req))
                logger.info(f"Self-healed and launched queued backup job {progress_id}")
            except Exception as e:
                logger.warning(f"Could not auto-start queued backup job {progress_id}: {e}")

        job.pop("password_encrypted", None)
        job.pop("worker_heartbeat_at", None)
        job.pop("_id", None)
        return job
    return _get_backup_progress(progress_id)


@router.post("/create")
async def create_backup(request: Request, current_user: User = Depends(get_current_user)):
    _require_backup_access(current_user)

    content_type = (request.headers.get("content-type") or "").lower()
    password = ""
    collections = ""

    try:
        if "multipart/form-data" in content_type:
            form = await request.form()
            password = str(form.get("password") or "")
            collections = str(form.get("collections") or "")
        elif "application/json" in content_type:
            payload = await request.json()
            if isinstance(payload, dict):
                password = str(payload.get("password") or "")
                collections = str(payload.get("collections") or "")
        else:
            try:
                payload = await request.json()
                if isinstance(payload, dict):
                    password = str(payload.get("password") or "")
                    collections = str(payload.get("collections") or "")
            except Exception:
                pass
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid backup request: {exc}") from exc

    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Backup password must be at least 8 characters.")

    requested = [item.strip() for item in collections.split(",") if item.strip()] or None
    progress_id = (request.headers.get("x-backup-progress-id") or "").strip()[:120]
    if not progress_id:
        progress_id = secrets.token_urlsafe(24)

    # Immediately show progress. The phase must be "queued": any other phase is
    # persisted as status "running" with a fresh heartbeat, and the worker then
    # ignores the job until that heartbeat is 120 s old (backups sat at 2%).
    _set_backup_progress(
        progress_id,
        owner_user_id=_s(current_user.id),
        phase="queued",
        percent=2.0,
        processed_documents=0,
        total_documents=0,
        eta_seconds=None,
        elapsed_seconds=0.0,
        current_collection="Initializing application backup…",
        download_ready=False,
    )

    # Persist job record in database
    await _persist_backup_job(progress_id, current_user, password, requested)

    # Launch execution IMMEDIATELY in background without waiting for worker poll
    # Disabled by default when a dedicated backup worker is deployed. This
    # prevents the same full backup from running in both the API and worker.
    if os.getenv("BACKUP_DIRECT_EXECUTION", "false").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            loop = asyncio.get_running_loop()
            global _MAIN_EVENT_LOOP
            _MAIN_EVENT_LOOP = loop
            loop.create_task(_run_backup_job(progress_id, current_user, password, requested))
            logger.info(f"Directly launched backup job {progress_id}")
        except Exception as exc:
            logger.error(f"Failed to launch inline backup task for {progress_id}: {exc}")

    return {
        "success": True,
        "progress_id": progress_id,
        "status": "running",
        "phase": "preparing",
        "message": "Backup job started.",
    }


async def _run_backup_job(
    progress_id: str,
    current_user: User,
    password: str,
    requested: list[str] | None,
):
    global _RUNNING_BACKUP_JOBS
    if progress_id in _RUNNING_BACKUP_JOBS:
        return
    _RUNNING_BACKUP_JOBS.add(progress_id)
    output = None
    try:
        _set_backup_progress(
            progress_id,
            owner_user_id=_s(current_user.id),
            phase="preparing",
            percent=5.0,
            current_collection="Scanning collections…",
        )
        output, manifest = await _build_archive(
            current_user,
            password,
            requested,
            progress_id,
        )
        filename = f"onenexa-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}{NEW_BACKUP_EXTENSION}"

        _set_backup_progress(
            progress_id,
            phase="storing",
            percent=90.0,
            current_collection=None,
            file_size=os.path.getsize(output),
        )
        history_id = await _persist_backup_history(
            output,
            filename,
            manifest,
            current_user,
        )

        # Retain backup output in cache for immediate download fallback
        _BACKUP_OUTPUTS[progress_id] = {
            "path": output,
            "filename": filename,
            "owner_user_id": _s(current_user.id),
            "created_at": time.time(),
        }
        asyncio.create_task(_expire_backup_output(progress_id))

        elapsed = _BACKUP_PROGRESS.get(progress_id, {}).get("elapsed_seconds", 0.0)
        _set_backup_progress(
            progress_id,
            owner_user_id=_s(current_user.id),
            phase="ready",
            percent=100.0,
            eta_seconds=0.0,
            current_collection=None,
            download_ready=True,
            filename=filename,
            history_id=str(history_id),
            history_persisted=True,
            history_warning=None,
            elapsed_seconds=elapsed,
        )
    except Exception as exc:
        previous = _BACKUP_PROGRESS.get(progress_id, {})
        _set_backup_progress(
            progress_id,
            owner_user_id=_s(current_user.id),
            phase="error",
            percent=float(previous.get("percent") or 0.0),
            processed_documents=previous.get("processed_documents", 0),
            total_documents=previous.get("total_documents", 0),
            eta_seconds=None,
            current_collection=previous.get("current_collection"),
            error=str(exc) if isinstance(exc, HTTPException) else f"Backup worker failed: {exc}",
            download_ready=False,
        )
        logger.error("Backup worker job %s failed: %s", progress_id, exc, exc_info=True)
        if output:
            try:
                os.unlink(output)
            except FileNotFoundError:
                pass
        raise
    finally:
        _RUNNING_BACKUP_JOBS.discard(progress_id)


@router.get("/create/download/{progress_id}")
async def download_created_backup(progress_id: str, request: Request, current_user: User = Depends(get_current_user)):
    _require_backup_access(current_user)
    if not progress_id or len(progress_id) > 120:
        raise HTTPException(status_code=400, detail="Invalid backup progress id.")
    raw = _raw_db()
    state = await raw[BACKUP_JOBS_COLLECTION].find_one(
        {"_id": progress_id, "owner_user_id": _s(current_user.id)}
    )
    if not state:
        state = _get_backup_progress(progress_id)
    if state.get("phase") != "ready":
        raise HTTPException(status_code=409, detail="Backup is still being created.")
    history_id = _s(state.get("history_id"))
    if ObjectId.is_valid(history_id):
        raw = _raw_db()
        doc = await raw[BACKUP_HISTORY_COLLECTION].find_one({"_id": ObjectId(history_id)})
        if doc:
            return await _stream_backup_artifact(request, raw, doc, history_id)

    item = _BACKUP_OUTPUTS.get(progress_id)
    if item and item.get("owner_user_id") == _s(current_user.id) and os.path.exists(item.get("path", "")):
        return FileResponse(item["path"], media_type="application/octet-stream", filename=item.get("filename") or "onenexa-backup.onx")
    raise HTTPException(status_code=409, detail="Backup is complete but no downloadable artifact is currently available.")


@router.get("/history")
async def list_backup_history(current_user: User = Depends(get_current_user)):
    _require_backup_access(current_user)
    raw = _raw_db()
    try:
        await _ensure_backup_history_indexes(raw)
    except Exception as exc:
        logger.warning("Backup history index check failed; continuing with history read: %s", exc)
    cursor = raw[BACKUP_HISTORY_COLLECTION].find({}).sort("created_at", -1)
    records = []
    async for doc in cursor:
        records.append(_history_document(doc))
    return {"history": records, "count": len(records)}


@router.get("/history/{backup_id}/download")
async def download_backup_history(backup_id: str, request: Request, current_user: User = Depends(get_current_user)):
    _require_backup_access(current_user)
    if not ObjectId.is_valid(backup_id):
        raise HTTPException(status_code=400, detail="Invalid backup history id.")
    raw = _raw_db()
    doc = await raw[BACKUP_HISTORY_COLLECTION].find_one({"_id": ObjectId(backup_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Backup history record not found.")
    return await _stream_backup_artifact(request, raw, doc, backup_id)


@router.delete("/history/{backup_id}")
async def delete_backup_history(backup_id: str, current_user: User = Depends(get_current_user)):
    _require_admin(current_user)
    if not ObjectId.is_valid(backup_id):
        raise HTTPException(status_code=400, detail="Invalid backup history id.")
    raw = _raw_db()
    collection = raw[BACKUP_HISTORY_COLLECTION]
    doc = await collection.find_one({"_id": ObjectId(backup_id)})
    if not doc:
        raise HTTPException(status_code=404, detail="Backup history record not found.")

    deleted = await collection.delete_one({"_id": ObjectId(backup_id)})
    if deleted.deleted_count != 1:
        raise HTTPException(status_code=409, detail="Backup history record changed before deletion. Refresh and retry.")

    artifact_id = doc.get("artifact_file_id")
    if not isinstance(artifact_id, ObjectId):
        artifact_id = ObjectId(artifact_id) if ObjectId.is_valid(str(artifact_id)) else None
    if artifact_id is not None:
        try:
            await _backup_gridfs(raw).delete(artifact_id)
        except Exception as exc:
            try:
                await collection.insert_one(doc)
            except Exception:
                logger.critical("Backup history rollback failed: %s", exc, exc_info=True)
            raise HTTPException(status_code=500, detail="Backup data could not be deleted completely. The history record was restored; please retry.") from exc

    return {"success": True, "deleted_backup_id": backup_id}




class _ArchiveDocs:
    """Records of one collection, read from the backup file on demand
    (a large backup is never held in memory at once)."""

    def __init__(self, zip_path: str, entry: str):
        self.zip_path, self.entry = zip_path, entry

    def __iter__(self):
        with zipfile.ZipFile(self.zip_path, "r") as archive, archive.open(self.entry, "r") as member:
            for line in member:
                if line.strip():
                    yield _load(line.decode("utf-8"))


async def _read_archive(zip_path: str):
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            names = set(archive.namelist())
            if "manifest.json" not in names:
                raise ValueError("manifest.json is missing")
            manifest = json.loads(archive.read("manifest.json").decode())
            if manifest.get("format") != "taskosphere-backup" or manifest.get("version") != FORMAT_VERSION:
                raise ValueError("unsupported backup format")
            collections = []
            for name, meta in (manifest.get("collections") or {}).items():
                entry = f"collections/{meta['safe_name']}.jsonl"
                if entry not in names:
                    raise ValueError(f"Collection payload missing: {name}")
                collections.append((name, _ArchiveDocs(zip_path, entry)))
            return manifest, collections
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Backup archive is invalid: {exc}") from exc


def _replace(value: Any, replacements: dict[str, str]) -> Any:
    if isinstance(value, str):
        return replacements.get(value, value)
    if isinstance(value, list):
        return [_replace(item, replacements) for item in value]
    if isinstance(value, dict):
        return {key: _replace(item, replacements) for key, item in value.items()}
    return value


RESTORE_BATCH_SIZE = 500


async def _bulk_replace(collection, docs: list[dict]) -> int:
    from pymongo import ReplaceOne

    ops = [ReplaceOne({"_id": d["_id"]} if d.get("_id") is not None else {"id": d.get("id")}, d, upsert=True) for d in docs]
    if not ops:
        return 0
    try:
        await collection.bulk_write(ops, ordered=False)
    except TypeError:
        # Test doubles (mongomock) do not accept current pymongo bulk ops.
        for op in ops:
            await collection.replace_one(op._filter, op._doc, upsert=True)
    return len(ops)


async def _restore(manifest: dict, collections, current_user: User):
    raw = _raw_db()
    restored = removed = 0
    secret_stats: dict = {}
    selected_names = {name for name, _ in collections}

    # Clear each restored collection in one operation (was one delete per record).
    for name in selected_names:
        if name in EXCLUDED_COLLECTIONS:
            continue
        if name == "users":
            result = await raw.users.delete_many({"id": {"$ne": current_user.id}})
        else:
            result = await raw[name].delete_many({})
        removed += getattr(result, "deleted_count", 0)

    for name, docs in collections:
        if name in EXCLUDED_COLLECTIONS:
            continue

        if name == "users":
            live_admin = await raw.users.find_one({"id": current_user.id})
            for doc in docs:
                doc = portable_secrets.import_doc(name, dict(doc), secret_stats)
                if _s(doc.get("id")) == _s(current_user.id) and live_admin:
                    for field in AUTH_FIELDS_TO_PRESERVE:
                        if field in live_admin:
                            doc[field] = live_admin[field]
                    doc["id"] = current_user.id
                    if live_admin.get("_id") is not None:
                        doc["_id"] = live_admin["_id"]
                query = {"id": doc.get("id")} if doc.get("id") is not None else {"_id": doc.get("_id")}
                await raw.users.replace_one(query, doc, upsert=True)
                restored += 1
            continue

        batch: list[dict] = []
        for doc in docs:
            batch.append(portable_secrets.import_doc(name, dict(doc), secret_stats))
            if len(batch) >= RESTORE_BATCH_SIZE:
                restored += await _bulk_replace(raw[name], batch)
                batch = []
        restored += await _bulk_replace(raw[name], batch)

    return {
        "restored_documents": restored,
        "removed_documents": removed,
        "secrets_reencrypted": secret_stats.get("secrets_reencrypted", 0),
        "secrets_unreadable": secret_stats.get("secrets_unreadable", 0),
        "secrets_unreadable_where": secret_stats.get("secrets_unreadable_where", {}),
    }


@router.post("/restore")
async def restore_backup(backup: UploadFile = File(...), password: str = Form(...), confirmation: str = Form(...), current_user: User = Depends(get_current_user)):
    _require_admin(current_user)
    if confirmation.strip() != "RESTORE":
        raise HTTPException(status_code=400, detail="Type RESTORE exactly to confirm the operation.")
    backup_extension = os.path.splitext(backup.filename or "")[1].lower()
    if backup_extension not in SUPPORTED_BACKUP_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Upload a .onx backup file. Older .onenexa and .taskosphere backups are also supported.")
    fd, source_path = tempfile.mkstemp(prefix="onenexa-upload-", suffix=backup_extension)
    os.close(fd)
    zip_path = None
    try:
        total = 0
        with open(source_path, "wb") as out:
            while chunk := await backup.read(CHUNK_SIZE):
                total += len(chunk)
                if total > MAX_BACKUP_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Backup file exceeds the 100 MB upload limit.")
                out.write(chunk)
        zip_path = _decrypt(source_path, password)
        manifest, collections = await _read_archive(zip_path)
        if manifest.get("scope") != "single_application":
            raise HTTPException(status_code=400, detail="Unsupported backup scope.")
        result = await _restore(manifest, collections, current_user)
        return {"success": True, "message": "Application backup restored successfully.", **result}
    finally:
        try: os.unlink(source_path)
        except FileNotFoundError: pass
        if zip_path:
            try: os.unlink(zip_path)
            except FileNotFoundError: pass


# ---------------------------------------------------------------------------
# Progressive backup builder
# ---------------------------------------------------------------------------
async def _build_archive(
    user: User,
    password: str,
    requested: list[str] | None,
    progress_id: str | None = None,
):
    selected = await _resolve_collections(user, requested)
    raw = _raw_db()
    started_at = time.monotonic()

    # Full application backups are exported module-by-module into ONE
    # cumulative archive. "other" contains collections not mapped to a module.
    selected, module_groups = _order_backup_collections(selected)
    module_order = [name for name in list(MODULE_COLLECTION_MAP.keys()) + ["other"] if name in module_groups]

    _set_backup_progress(
        progress_id,
        phase="preparing",
        percent=0.0,
        processed_documents=0,
        total_documents=0,
        eta_seconds=None,
        elapsed_seconds=0.0,
        current_collection=None,
        backup_strategy="module_wise_cumulative" if not requested else "selected_cumulative",
        module_count=len(module_order),
        completed_modules=0,
        current_module=module_order[0] if module_order else None,
    )

    # Count first so the UI can display a real cumulative percentage. The
    # actual export below still processes one module at a time.
    total_documents = 0
    for name in selected:
        total_documents += await _count_collection_documents(raw, name)

    _set_backup_progress(
        progress_id,
        phase="creating",
        percent=0.0 if total_documents else 90.0,
        processed_documents=0,
        total_documents=total_documents,
        eta_seconds=None,
        elapsed_seconds=round(time.monotonic() - started_at, 1),
        current_collection=None,
    )

    manifest = {
        "format": "taskosphere-backup",
        "version": FORMAT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "database": DB_NAME,
        "scope": "single_application",
        "owner_user_id": _s(user.id),
        "bson_encoding": "MongoDB Extended JSON v2 canonical",
        "encryption": "AES-256-GCM + PBKDF2-HMAC-SHA256",
        portable_secrets.MANIFEST_FLAG: True,
        "selection": "full" if not requested else "custom",
        "backup_strategy": "module_wise_cumulative" if not requested else "selected_cumulative",
        "modules": {
            module_name: {
                "collections": list(collection_names),
            }
            for module_name, collection_names in module_groups.items()
        },
        "collections": {},
        "excluded_collections": sorted(EXCLUDED_COLLECTIONS),
    }

    fd, zip_path = tempfile.mkstemp(prefix="taskosphere-backup-", suffix=".zip")
    os.close(fd)
    output = None
    processed_documents = 0

    try:
        with zipfile.ZipFile(
            zip_path,
            "w",
            compression=zipfile.ZIP_STORED,
            allowZip64=True,
        ) as archive:
            previous_module = None
            completed_modules = 0
            for name in selected:
                module_name = _backup_module_for_collection(name)
                if module_name != previous_module:
                    _set_backup_progress(
                        progress_id,
                        phase="creating",
                        percent=round(
                            (processed_documents / total_documents) * 90.0,
                            2,
                        ) if total_documents else 0.0,
                        processed_documents=processed_documents,
                        total_documents=total_documents,
                        eta_seconds=None,
                        elapsed_seconds=round(time.monotonic() - started_at, 1),
                        current_collection=f"Starting module: {module_name}",
                        current_module=module_name,
                        completed_modules=completed_modules,
                        module_count=len(module_order),
                    )
                    if previous_module is not None:
                        import gc
                        gc.collect()
                        completed_modules += 1
                    previous_module = module_name

                safe = name.replace("/", "_")
                document_count = 0

                with archive.open(
                    f"collections/{safe}.jsonl",
                    mode="w",
                    force_zip64=True,
                ) as entry:
                    cursor = raw[name].find({})
                    _limit_batch = getattr(cursor, "batch_size", None)
                    if callable(_limit_batch):
                        cursor = _limit_batch(100) or cursor
                    pending_lines = []
                    pending_bytes = 0
                    async for doc in cursor:
                        # Vault / portal / mailbox secrets travel as plaintext inside
                        # the encrypted archive so another installation can read them.
                        pending_lines.append(portable_secrets.export_doc(name, doc))
                        try:
                            pending_bytes += len(bson.encode(doc))
                        except Exception:
                            pending_bytes += 4096
                        document_count += 1
                        processed_documents += 1
                        # Flush by size as well as count so collections with
                        # large documents cannot exhaust server memory.
                        if len(pending_lines) >= 150 or pending_bytes >= 2 * 1024 * 1024:
                            payload = await asyncio.to_thread(_dump_batch, pending_lines)
                            entry.write(payload)
                            pending_lines.clear()
                            pending_bytes = 0
                            del payload
                            await asyncio.sleep(0.005)

                        if processed_documents % 200 == 0 or processed_documents == total_documents:
                            elapsed = max(0.001, time.monotonic() - started_at)
                            ratio = (
                                processed_documents / total_documents
                                if total_documents
                                else 1.0
                            )
                            percent = min(90.0, ratio * 90.0)
                            speed = processed_documents / elapsed if processed_documents else 0.0
                            remaining = max(0, total_documents - processed_documents)
                            eta = (remaining / speed) if speed > 0 else None

                            _set_backup_progress(
                                progress_id,
                                phase="creating",
                                percent=round(percent, 2),
                                processed_documents=processed_documents,
                                total_documents=total_documents,
                                eta_seconds=round(eta, 1) if eta is not None else None,
                                elapsed_seconds=round(elapsed, 1),
                                current_collection=f"{module_name}: {name}",
                                current_module=module_name,
                                completed_modules=completed_modules,
                                module_count=len(module_order),
                            )

                        if processed_documents % 40 == 0:
                            await asyncio.sleep(0.005)

                    if pending_lines:
                        payload = await asyncio.to_thread(_dump_batch, pending_lines)
                        entry.write(payload)
                        pending_lines.clear()
                        del payload
                        await asyncio.sleep(0.005)

                try:
                    list_indexes = getattr(raw[name], "list_indexes", None)
                    indexes = (
                        await list_indexes().to_list(1000)
                        if callable(list_indexes)
                        else []
                    )
                    indexes = [idx for idx in indexes if idx.get("name") != "_id_"]
                    if indexes:
                        archive.writestr(f"indexes/{safe}.json", _dump(indexes))
                except Exception:
                    pass

                if document_count:
                    manifest["collections"][name] = {
                        "documents": document_count,
                        "safe_name": safe,
                    }

            if previous_module is not None:
                import gc
                gc.collect()
                completed_modules = len(module_order)

            _set_backup_progress(
                progress_id,
                phase="creating",
                percent=90.0 if total_documents else 90.0,
                processed_documents=processed_documents,
                total_documents=total_documents,
                eta_seconds=None,
                elapsed_seconds=round(time.monotonic() - started_at, 1),
                current_collection="All modules exported; building cumulative manifest…",
                current_module=None,
                completed_modules=completed_modules,
                module_count=len(module_order),
            )

            archive.writestr(
                "manifest.json",
                json.dumps(manifest, indent=2, sort_keys=True),
            )

        fd, output = tempfile.mkstemp(
            prefix="onenexa-backup-",
            suffix=NEW_BACKUP_EXTENSION,
        )
        os.close(fd)

        _set_backup_progress(
            progress_id,
            phase="encrypting",
            percent=90.0,
            processed_documents=processed_documents,
            total_documents=total_documents,
            eta_seconds=None,
            elapsed_seconds=round(time.monotonic() - started_at, 1),
            current_collection=None,
        )

        await asyncio.to_thread(
            _write_onx_with_progress,
            zip_path,
            output,
            password,
            progress_id,
            90.0,
            100.0,
            started_at,
        )

        file_size = os.path.getsize(output)
        elapsed = max(0.001, time.monotonic() - started_at)
        # Not "ready" yet: the archive still has to be stored in history.
        # _run_backup_job marks the job ready once the artifact is saved.
        _set_backup_progress(
            progress_id,
            phase="storing",
            percent=90.0,
            processed_documents=processed_documents,
            total_documents=total_documents,
            eta_seconds=None,
            elapsed_seconds=round(elapsed, 1),
            current_collection=None,
            file_size=file_size,
        )

        return output, manifest

    except Exception as exc:
        _set_backup_progress(
            progress_id,
            phase="error",
            percent=0.0,
            eta_seconds=None,
            elapsed_seconds=round(time.monotonic() - started_at, 1),
            error="Backup creation failed on the server.",
        )
        logger.error("Progressive backup creation failed: %s", exc, exc_info=True)
        if output:
            try:
                os.unlink(output)
            except FileNotFoundError:
                pass
        raise
    finally:
        try:
            os.unlink(zip_path)
        except FileNotFoundError:
            pass

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s:%(name)s:%(message)s",
    )
    asyncio.run(run_backup_worker_forever())
