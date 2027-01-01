"""Encrypted, owner-scoped work in progress and non-sensitive Ads task history."""

import base64
import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from contracts.ads_catalog import graph_digest, normalize_graph

from . import storage
from .ads_inputs import AdsRequest, parse_request
from .storage import ClientError, vault

PUBLIC = "task_id,environment,mode,version,stage,status,message,updated,snapshot"
RESUMABLE = {"queued", "running", "paused", "unknown", "reviewing", "supplement", "api_pending"}
_cleanup_lock = Lock()
_INTRO_RESULT = "导航结果待核对，禁止重复点击。"


def _origin(owner: str) -> str:
    return "auto-magic/ads-task/" + owner


def _project_ref(root: Path, owner: str, task_id: str) -> str | None:
    with closing(storage._read(root)) as db:
        row = db.execute(
            "SELECT ref FROM ads_api_projects WHERE owner=? AND task_id=?", (owner, task_id)
        ).fetchone()
        return row["ref"] if row else None


def created_project(root: Path, task_id: str) -> str:
    """Reveal a generated ID locally on demand, never include it in history or events."""
    profile = storage.profile(root)
    ref = _project_ref(root, profile.device_id, task_id) if profile.token_ref else None
    if not ref:
        raise ClientError("当前账号没有此任务的新项目记录。")
    project = vault.read(f"auto-magic/ads-project/{profile.device_id}/{task_id}", ref)
    if storage.profile(root) != profile:
        raise ClientError("账号已切换，请重新选择任务。")
    return project


def _public(row) -> dict:
    data = dict(row)
    snapshot = json.loads(data.pop("snapshot"))
    return {**data, **snapshot}


def history(root: Path) -> list[dict]:
    profile = storage.profile(root)
    if not profile.token_ref:
        return []
    owner = profile.device_id
    retry_cleanup(root, owner)
    with closing(storage._read(root)) as db:
        # A full import must not push an older recoverable task out of the UI.
        rows = db.execute(
            f"""SELECT {PUBLIC} FROM ads_runs WHERE owner=? AND (
                   sealed IS NOT NULL OR rowid IN (
                       SELECT rowid FROM ads_runs WHERE owner=? AND sealed IS NULL
                       ORDER BY updated DESC, rowid DESC LIMIT 1000
                   )
               ) ORDER BY updated DESC, rowid DESC""",
            (owner, owner),
        ).fetchall()
    results = []
    holds = storage.holds(root)
    for row in rows:
        result = _public(row)
        hold = holds.get(result["environment"])
        # Older clients did not save the eligibility flag. Only examine a
        # retained, unresolved navigation for the current owner.
        legacy_navigation = (
            "can_recover_intro" not in result
            and result["mode"] == "create"
            and result["status"] == "unknown"
            and result["message"].endswith(_INTRO_RESULT)
        )
        if legacy_navigation or (hold and result.get("can_recover_intro") is True):
            result["can_recover_intro"] = False
            try:
                stored = find(root, owner, result["task_id"])
                if stored and stored["updated"] == result["updated"]:
                    record = Checkpoint.restore(root, stored)
                    result["can_recover_intro"] = record.can_recover_intro and (
                        not hold or hold.marker == record.state.get("intro_recovery_marker")
                    )
            except ClientError:
                pass
        results.append(result)
    return results


def find(root: Path, owner: str, task_id: str):
    with closing(storage._read(root)) as db:
        return db.execute(
            "SELECT * FROM ads_runs WHERE owner=? AND task_id=?", (owner, task_id)
        ).fetchone()


def public_result(root: Path, owner: str, task_id: str) -> dict[str, Any]:
    with closing(storage._read(root)) as db:
        row = db.execute(
            f"SELECT {PUBLIC} FROM ads_runs WHERE owner=? AND task_id=?",
            (owner, task_id),
        ).fetchone()
        if not row:
            raise ClientError("本地任务记录缺失，请先核对。")
        return _public(row)


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def retry_cleanup(root: Path, owner: str) -> None:
    """Keep concurrent workers from deleting the same pending vault reference."""
    with _cleanup_lock:
        with closing(storage._read(root)) as db:
            pending = db.execute("SELECT key_ref FROM ads_cleanup WHERE owner=?", (owner,)).fetchall()
        for row in pending:
            if vault.forget(_origin(owner), row["key_ref"]):
                with storage.writing(root) as db:
                    db.execute(
                        "DELETE FROM ads_cleanup WHERE owner=? AND key_ref=?", (owner, row["key_ref"])
                    )


@dataclass
class Checkpoint:
    root: Path
    owner: str
    task: AdsRequest
    version: str
    graph: dict
    draft: bool
    state: dict = field(default_factory=dict, repr=False)
    snapshot: dict = field(default_factory=dict)
    key_ref: str = field(default="", repr=False)
    key: bytes = field(default=b"", repr=False)
    stage: str = "ads_target"
    revision: str | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def requires_tab(self) -> bool:
        """Unresolved submissions and handoffs must stay in the original browser."""
        if self.task.mode == "api":
            return bool(
                self.state.get("tab")
                or self.state.get("api_continuation")
                or self.state.get("api_job", {}).get("waiting")
            )
        return any(
            self.state.get(key)
            for key in (
                "pending",
                "graph_pending",
                "awaiting_person",
                "resume_identity",
                "manual_terms",
                "manual_payment",
            )
        )

    @property
    def can_recover_intro(self) -> bool:
        """Only a pre-submission intro navigation can be confirmed on a restored page."""
        state = self.state
        cid = state.get("cid")
        return (
            self.task.mode == "create"
            and not self.task.new_environment
            and bool(self.task.environment and self.task.params["email"])
            and state.get("pending") == "nav:intro"
            and isinstance(cid, str)
            and re.fullmatch(r"[0-9]{10}", cid) is not None
            and self.task.params["cid"] in ("", cid)
            and bool(state.get("marker"))
            and type(state.get("tab")) is int
            and state["tab"] > 0
            and not any(
                state.get(key)
                for key in (
                    "graph_pending",
                    "used",
                    "completed_navigation",
                    "created",
                    "awaiting_person",
                    "resume_identity",
                    "manual_terms",
                    "manual_payment",
                    "payment_expected",
                    "review_until",
                    "api_job",
                    "api_continuation",
                    "provision",
                )
            )
        )

    def _aad(self) -> bytes:
        return json.dumps(
            [
                "ads-1",
                self.owner,
                self.task.task_id,
                self.task.environment,
                self.version,
                graph_digest(self.graph),
            ]
        ).encode()

    def _seal(self) -> bytes:
        # Never put raw task data in the UI history, timeline or reporting outbox.
        payload = dict(task=asdict(self.task), state=self.state, graph=self.graph, draft=self.draft)
        nonce = os.urandom(12)
        return nonce + AESGCM(self.key).encrypt(nonce, json.dumps(payload).encode(), self._aad())

    @contextmanager
    def provision(self) -> Iterator[None]:
        """Keep the key only if the whole registration transaction committed."""
        if self.key_ref:
            raise ClientError("此任务已入队，请从原任务继续。")
        self.key = AESGCM.generate_key(bit_length=256)
        origin = _origin(self.owner)
        self.key_ref = vault.write(origin, base64.b64encode(self.key).decode("ascii"))
        committed = False
        try:
            yield
            committed = True
        finally:
            if not committed:
                key_ref = self.key_ref
                self.key = b""
                self.key_ref = ""
                if not vault.forget(origin, key_ref):
                    with storage.writing(self.root) as db:
                        db.execute(
                            "INSERT OR IGNORE INTO ads_cleanup VALUES(?,?)", (self.owner, key_ref)
                        )

    def insert(self, db: sqlite3.Connection) -> None:
        """Insert the encrypted checkpoint next to its initial queue event."""
        if not self.key_ref or not self.key:
            raise ClientError("任务未完成加密准备。")
        stamp = _stamp()
        try:
            db.execute(
                """INSERT INTO ads_runs
                   (owner,task_id,environment,mode,version,digest,stage,status,message,updated,key_ref,sealed,snapshot)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    self.owner,
                    self.task.task_id,
                    self.task.environment,
                    self.task.mode,
                    self.version,
                    graph_digest(self.graph),
                    self.stage,
                    "queued",
                    "已加密暂存，等待运行。",
                    stamp,
                    self.key_ref,
                    self._seal(),
                    json.dumps(self.snapshot),
                ),
            )
            self.revision = stamp
        except sqlite3.IntegrityError:
            raise ClientError("存在已登记的任务编号，请从原任务继续。") from None

    def begin(self) -> None:
        enqueue([self])

    @classmethod
    def restore(cls, root: Path, row):
        if not row or row["status"] not in RESUMABLE or not row["sealed"] or not row["key_ref"]:
            raise ClientError("这条任务已结束或缺少恢复资料。")
        key = vault.read(_origin(row["owner"]), row["key_ref"])
        try:
            key = base64.b64decode(key, validate=True)
            data = row["sealed"]
            aad = json.dumps(
                [
                    "ads-1",
                    row["owner"],
                    row["task_id"],
                    row["environment"],
                    row["version"],
                    row["digest"],
                ]
            ).encode()
            payload = json.loads(AESGCM(key).decrypt(data[:12], data[12:], aad))
            task = parse_request(payload["task"])
            graph = normalize_graph(payload["graph"])
            if (
                task.task_id != row["task_id"]
                or task.environment != row["environment"]
                or graph_digest(graph) != row["digest"]
            ):
                raise ValueError
            record = cls(
                root,
                row["owner"],
                task,
                row["version"],
                graph,
                payload["draft"],
                payload["state"],
                json.loads(row["snapshot"]),
                row["key_ref"],
                key,
                row["stage"],
            )
            record.revision = row["updated"]
            return record
        except (ValueError, TypeError, KeyError, InvalidTag):
            raise ClientError("本机任务解密或完整性校验失败，请核对原账号和版本。") from None

    @contextmanager
    def saving(self, message: str, status: str) -> Iterator[tuple[sqlite3.Connection, dict[str, Any]]]:
        """Commit local state and an optional outbox event before retiring the key."""
        retain = status in RESUMABLE
        if self.task.mode == "create" and status in {"paused", "unknown"}:
            self.snapshot["can_recover_intro"] = self.can_recover_intro
        else:
            self.snapshot.pop("can_recover_intro", None)
        stamp = _stamp()
        sealed = self._seal() if retain else None
        expected_revision = self.revision
        # The timestamp doubles as the compare-and-swap token. Windows can
        # report the same tick for successive saves, or the clock may go back.
        if expected_revision is not None:
            previous = datetime.fromisoformat(expected_revision)
            if datetime.fromisoformat(stamp) <= previous:
                stamp = (previous + timedelta(microseconds=1)).isoformat()
        query = """UPDATE ads_runs SET environment=?,stage=?,status=?,message=?,updated=?,
                       snapshot=?,sealed=?,key_ref=?,mode=?
                   WHERE owner=? AND task_id=? AND key_ref=? AND (environment='' OR environment=?)"""
        params: list[Any] = [
            self.task.environment,
            self.stage,
            status,
            message,
            stamp,
            json.dumps(self.snapshot),
            sealed,
            self.key_ref if retain else None,
            self.task.mode,
            self.owner,
            self.task.task_id,
            self.key_ref,
            self.task.environment,
        ]
        if expected_revision is not None:
            query += " AND updated=?"
            params.append(expected_revision)
        with storage.writing(self.root) as db:
            result = db.execute(query, params)
            if result.rowcount != 1:
                raise ClientError("任务记录已变化或已由其他流程接手，已停止执行，禁止覆盖最新断点。")
            if not retain:
                db.execute("INSERT OR IGNORE INTO ads_cleanup VALUES(?,?)", (self.owner, self.key_ref))
            yield (
                db,
                {
                    "task_id": self.task.task_id,
                    "environment": self.task.environment,
                    "mode": self.task.mode,
                    "version": self.version,
                    "stage": self.stage,
                    "message": message,
                    "status": status,
                    "updated": stamp,
                    **self.snapshot,
                },
            )
        self.revision = stamp
        if not retain:
            self.key = b""
            retry_cleanup(self.root, self.owner)

    def save(self, message: str, status: str = "running") -> dict[str, Any]:
        with self.saving(message, status) as (_, result):
            return result

    def confirm_project(self) -> None:
        """Keep only the confirmed new project ID separate from disposable task inputs."""
        job = self.state["api_job"]
        task_id = self.task.task_id
        if job.get("waiting") != "create" or self.task.params.get("api_project") != "new":
            raise ClientError("未登记创建项目操作。")
        origin = f"auto-magic/ads-project/{self.owner}/{task_id}"
        existing = _project_ref(self.root, self.owner, task_id)
        if existing and vault.read(origin, existing) != job["project"]:
            raise ClientError("本机项目记录与原任务不符。")
        ref = existing or vault.write(origin, job["project"])
        self.snapshot["created_project"] = True
        job.pop("waiting")
        try:
            with self.saving("已确认新项目，可在执行记录查看项目 ID。", "running") as (db, _):
                if not existing:
                    db.execute("INSERT INTO ads_api_projects VALUES(?,?,?)", (self.owner, task_id, ref))
        except BaseException:
            job["waiting"] = "create"
            self.snapshot.pop("created_project", None)
            if not existing:
                vault.forget(origin, ref)
            raise

    def reserve_api_intent(self, action: str, message: str) -> None:
        """Commit the same-project write guard and encrypted checkpoint together.

        Memory state is mutated first so the sealed checkpoint represents the
        intended transaction. If the durable INSERT/seal fails, memory is
        restored exactly to its pre-transaction model; a later outer finish
        can then only persist the clean state, never a rolled-back ghost.
        """
        job = self.state["api_job"]
        had_used = "used" in job
        before_used = list(job.get("used", []))
        had_waiting = "waiting" in job
        before_waiting = job.get("waiting")
        job.setdefault("used", []).append(action)
        job["waiting"] = action
        intent_key = f"api-v1/{job['project']}/{action}"
        if job.get("shared_project") and action == "invite":
            intent_key = f"api-v2/{job['project']}/{action}/{self.task.params.get('cid') or self.state.get('cid') or ''}"
        digest = sha256(intent_key.encode()).hexdigest()
        try:
            with self.saving(message, "running") as (db, _):
                created = db.execute("INSERT OR IGNORE INTO ads_api_intents VALUES (?)", (digest,))
                if not created.rowcount:
                    raise ClientError("本机已有该项目的同类操作记录，请核对原任务，禁止重复提交。")
        except BaseException:
            if had_used:
                job["used"] = before_used
            else:
                job.pop("used", None)
            if had_waiting:
                job["waiting"] = before_waiting
            else:
                job.pop("waiting", None)
            raise

    def release_api_intent(self, action: str, message: str) -> None:
        """Undo one reserved intent only when it is proven never dispatched.

        The in-memory removal and durable checkpoint/ledger DELETE are one
        unit: if any part fails, both waiting/used memory and the ledger keep
        the conservative lock together. Only a fully committed release clears
        this exact action; other actions/ledger rows are never touched.
        """
        job = self.state["api_job"]
        if job.get("waiting") != action:
            raise ClientError("当前没有可撤销的未派发 API 意图。")
        had_used = "used" in job
        before_used = list(job.get("used", []))
        before_waiting = job.get("waiting")
        used = job.get("used", [])
        if action in used:
            used.remove(action)
        job.pop("waiting", None)
        intent_key = f"api-v1/{job['project']}/{action}"
        if job.get("shared_project") and action == "invite":
            intent_key = f"api-v2/{job['project']}/{action}/{self.task.params.get('cid') or self.state.get('cid') or ''}"
        digest = sha256(intent_key.encode()).hexdigest()
        try:
            with self.saving(message, "running") as (db, _):
                db.execute("DELETE FROM ads_api_intents WHERE fingerprint=?", (digest,))
        except BaseException:
            if had_used:
                job["used"] = before_used
            else:
                job.pop("used", None)
            job["waiting"] = before_waiting
            raise


def enqueue(records: list[Checkpoint]) -> None:
    """Encrypt a batch before committing any queue rows or opening a browser."""
    if not records:
        return
    root, owner = records[0].root, records[0].owner
    with ExitStack() as stack:
        for record in records:
            if record.root != root or record.owner != owner:
                raise ClientError("任务所属的本机账号不一致。")
            stack.enter_context(record.provision())
        with storage.writing(root) as db:
            for record in records:
                record.insert(db)
