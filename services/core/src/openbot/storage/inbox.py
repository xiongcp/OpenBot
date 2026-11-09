"""Scoped durable ingress. Identity is supplied by a trusted authenticated boundary."""

import hashlib
import secrets
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass

from openbot.contracts import SchemaRegistry, canonicalize, strict_json
from openbot.storage.writer import LookupResult, RequestConflict, Writer, WriterCommand

# ADR-0014: room for a 200-step run with 64k-output reservations; adjustable per task.
DEFAULT_TASK_TOKEN_LIMIT = 4_000_000


@dataclass(frozen=True, slots=True)
class InboundContext:
    profile_id: str
    principal_id: str
    identity_epoch: int
    channel: str
    tenant_id: str
    app_id: str
    session_id: str
    workspace_id: str

    @property
    def source_scope(self) -> str:
        return canonicalize(
            {
                "channel": self.channel,
                "tenant": self.tenant_id,
                "app": self.app_id,
                "profile": self.profile_id,
            }
        ).decode()


def authorize(db: sqlite3.Connection, context: InboundContext) -> str:
    profile = db.execute(
        "SELECT profile_id,identity_epoch,privacy_mode FROM profile_config WHERE singleton=1"
    ).fetchone()
    actor = db.execute(
        "SELECT role,status FROM principals WHERE principal_id=?", (context.principal_id,)
    ).fetchone()
    session = db.execute(
        "SELECT owner_id,workspace_id,status FROM sessions WHERE session_id=?",
        (context.session_id,),
    ).fetchone()
    workspace = db.execute(
        "SELECT status FROM workspaces WHERE workspace_id=?", (context.workspace_id,)
    ).fetchone()
    if (
        not profile
        or profile[:2] != (context.profile_id, context.identity_epoch)
        or actor != ("OWNER", "ACTIVE")
        or session != (context.principal_id, context.workspace_id, "OPEN")
        or workspace != ("ACTIVE",)
    ):
        raise PermissionError("Trusted profile/owner/session context is no longer valid")
    return str(profile[2])


def _emit_feishu_projection_if_applicable(
    db: sqlite3.Connection,
    context: InboundContext,
    receipt: dict[str, str | int],
    now: int,
    *,
    operation_id: str | None = None,
    approval_nonce: str | None = None,
) -> None:
    state_val = str(receipt.get("state", ""))
    if state_val not in {
        "WAITING_APPROVAL",
        "SUCCEEDED",
        "PARTIAL",
        "FAILED",
        "CANCELLED",
        "PAUSED",
        "RECONCILING",
    }:
        return
    task_id = str(receipt["task_id"])
    inbox_row = db.execute(
        "SELECT source_scope FROM inbox WHERE task_id=? ORDER BY received_at ASC LIMIT 1",
        (task_id,),
    ).fetchone()
    if not inbox_row or not inbox_row[0]:
        return
    try:
        scope_doc = strict_json(str(inbox_row[0]))
    except Exception:
        return
    if not isinstance(scope_doc, dict) or scope_doc.get("channel") != "feishu":
        return
    tenant_key = str(scope_doc.get("tenant") or "")
    app_id = str(scope_doc.get("app") or "")
    if not tenant_key or not app_id:
        return
    pair_row = db.execute(
        "SELECT json_extract(e.payload_json,'$.receipt.chat_id'), "
        "json_extract(e.payload_json,'$.receipt.open_id') "
        "FROM events e WHERE e.event_type='FEISHU_PAIRED' AND e.actor_principal_id=? "
        "AND json_extract(e.payload_json,'$.receipt.tenant_key')=? "
        "AND json_extract(e.payload_json,'$.receipt.app_id')=? "
        "ORDER BY e.seq DESC LIMIT 1",
        (context.principal_id, tenant_key, app_id),
    ).fetchone()
    if not pair_row or not pair_row[0] or not pair_row[1]:
        return
    chat_id = str(pair_row[0])
    open_id = str(pair_row[1])
    rev = int(receipt["version"])
    target_key = f"feishu:{chat_id}"
    target_doc = {
        "channel": "feishu",
        "tenant_key": tenant_key,
        "app_id": app_id,
        "chat_id": chat_id,
        "open_id": open_id,
    }
    from openbot.storage.outbox import enqueue_outbox_tx

    try:
        if state_val == "WAITING_APPROVAL" and operation_id and receipt.get("approval_id"):
            approval_id = str(receipt["approval_id"])
            op_row = db.execute(
                "SELECT tool_id, proposal_canonical_json, data_class, binding_hash, "
                "authorization_expires_at, canonical_args_json "
                "FROM operations WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
            if not op_row:
                return
            tool_id = str(op_row[0])
            prop_doc = strict_json(str(op_row[1]))
            effect = (
                str(prop_doc.get("effect", "LOCAL_WRITE"))
                if isinstance(prop_doc, dict)
                else "LOCAL_WRITE"
            )
            data_class = str(op_row[2])
            binding_hash = str(receipt.get("binding_hash") or f"sha256:{op_row[3]}")
            expires_at_ms = int(op_row[4])
            raw_args = str(op_row[5] or "")
            require_local = (
                data_class in {"SENSITIVE", "SECRET"} or len(raw_args.encode("utf-8")) > 4096
            )
            if require_local:
                card_json: dict[str, object] = {
                    "config": {"wide_screen_mode": True},
                    "header": {
                        "title": {
                            "tag": "plain_text",
                            "content": f"Approval {approval_id} (REQUIRE_LOCAL)",
                        },
                        "template": "grey",
                    },
                    "elements": [
                        {
                            "tag": "div",
                            "text": {
                                "tag": "plain_text",
                                "content": (
                                    f"Task {task_id} / Tool {tool_id}: impact is {data_class} "
                                    "or truncated. Review and approve via local CLI/Desktop."
                                ),
                            },
                        }
                    ],
                }
            else:
                card_json = {
                    "config": {"wide_screen_mode": True},
                    "header": {
                        "title": {
                            "tag": "plain_text",
                            "content": f"⚠️ OpenBot 审批请求: {tool_id} ({approval_id})",
                        },
                        "template": "orange",
                    },
                    "elements": [
                        {
                            "tag": "div",
                            "text": {
                                "tag": "plain_text",
                                "content": f"Task {task_id} proposes {tool_id} ({operation_id})",
                            },
                        },
                        {
                            "tag": "action",
                            "actions": [
                                {
                                    "tag": "button",
                                    "text": {
                                        "tag": "plain_text",
                                        "content": "✅ 批准执行 (Approve)",
                                    },
                                    "type": "primary",
                                    "value": {
                                        "approval_id": approval_id,
                                        "task_id": task_id,
                                        "tool_name": tool_id,
                                        "expected_version": 1,
                                        "expected_binding_hash": binding_hash,
                                        "decision": "APPROVE",
                                        "nonce": approval_nonce or "",
                                    },
                                },
                                {
                                    "tag": "button",
                                    "text": {
                                        "tag": "plain_text",
                                        "content": "❌ 拒绝执行 (Deny)",
                                    },
                                    "type": "danger",
                                    "value": {
                                        "approval_id": approval_id,
                                        "task_id": task_id,
                                        "tool_name": tool_id,
                                        "expected_version": 1,
                                        "expected_binding_hash": binding_hash,
                                        "decision": "DENY",
                                        "nonce": approval_nonce or "",
                                    },
                                },
                            ],
                        },
                    ],
                }
            enqueue_outbox_tx(
                db,
                context,
                task_id=task_id,
                channel_account_id=None,
                target_key=target_key,
                target=target_doc,
                semantic_key=f"approval:{approval_id}",
                payload={
                    "kind": "APPROVAL_CARD",
                    "task_id": task_id,
                    "operation_id": operation_id,
                    "approval_id": approval_id,
                    "approval_version": 1,
                    "binding_hash": binding_hash,
                    "nonce": "" if require_local else (approval_nonce or ""),
                    "tool_name": tool_id,
                    "effect": effect,
                    "target_summary": f"{tool_id} ({operation_id})",
                    "expires_at_ms": expires_at_ms,
                    "require_local_review": require_local,
                    "mode": "REQUIRE_LOCAL" if require_local else "REMOTE_INTERACTIVE",
                    "remote_approve_enabled": not require_local,
                    "card_json": card_json,
                },
                delivery_class="PROVIDER_IDEMPOTENT",
                revision=1,
                provider_idempotency_key=f"feishu_apr:{approval_id}:v1",
                now_ms=now,
            )
            return

        is_terminal = state_val in {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"}
        kind = "RESULT_CARD" if is_terminal else "PROGRESS_CARD"
        semantic_key = f"task_result:{task_id}" if is_terminal else f"task_progress:{task_id}"
        delivery_class = "PROVIDER_IDEMPOTENT" if is_terminal else "UPSERT_REVISION"
        summary_text = f"Task {task_id} is {state_val}."
        card_json = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"OpenBot Task {task_id}: {state_val}",
                },
                "template": "green" if state_val == "SUCCEEDED" else "orange",
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {"tag": "plain_text", "content": summary_text},
                }
            ],
        }
        enqueue_outbox_tx(
            db,
            context,
            task_id=task_id,
            channel_account_id=None,
            target_key=target_key,
            target=target_doc,
            semantic_key=semantic_key,
            payload={
                "kind": kind,
                "task_id": task_id,
                "state": state_val,
                "terminal": is_terminal,
                "revision": rev,
                "summary": summary_text,
                "text": summary_text,
                "card_json": card_json,
            },
            delivery_class=delivery_class,
            revision=None,
            provider_idempotency_key=(
                f"feishu_res:{task_id}:{state_val}:r{rev}" if is_terminal else None
            ),
            now_ms=now,
        )
    except RequestConflict:
        return


def emit_state(
    db: sqlite3.Connection,
    context: InboundContext,
    receipt: dict[str, str | int],
    request_id: str,
    command_hash: str,
    event_type: str,
    now: int,
    operation_id: str | None = None,
    *,
    approval_nonce: str | None = None,
) -> int:
    task_id = receipt["task_id"]
    payload = canonicalize(
        {"request_id": request_id, "command_hash": command_hash, "receipt": receipt}
    ).decode()
    cursor = db.execute(
        "INSERT INTO events(event_id,aggregate_kind,aggregate_id,aggregate_version,task_id,"
        "actor_principal_id,event_type,schema_version,trace_id,payload_json,created_at,"
        "operation_id) "
        "VALUES(?,'Task',?,?,?,?,?,1,?,?,?,?)",
        (
            "evt_" + secrets.token_hex(16),
            task_id,
            receipt["version"],
            task_id,
            context.principal_id,
            event_type,
            "trc_" + hashlib.sha256(request_id.encode()).hexdigest()[:32],
            payload,
            now,
            operation_id,
        ),
    )
    db.execute(
        "INSERT INTO outbox(outbox_id,task_id,target_key,target_json,semantic_key,revision,"
        "payload_json,delivery_class,not_before,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,'UPSERT_REVISION',?,?,?)",
        (
            "out_" + secrets.token_hex(16),
            task_id,
            "local:" + context.principal_id,
            canonicalize({"principal_id": context.principal_id}).decode(),
            "task:" + str(task_id),
            int(receipt["version"]) + 1,
            canonicalize(receipt).decode(),
            now,
            now,
            now,
        ),
    )
    _emit_feishu_projection_if_applicable(
        db,
        context,
        receipt,
        now,
        operation_id=operation_id,
        approval_nonce=approval_nonce,
    )
    assert cursor.lastrowid is not None
    return cursor.lastrowid


class Inbox:
    def __init__(self, writer: Writer, registry: SchemaRegistry):
        self._writer = writer
        self._registry = registry

    def submit(
        self,
        context: InboundContext,
        event_id: str,
        raw: str | bytes,
        deadline_monotonic_ms: int,
        *,
        admission: Callable[[sqlite3.Connection], None] | None = None,
    ) -> Future[bytes]:
        doc = self._registry.validate("create-task.schema.json", raw)
        value = doc.value()
        if (
            not event_id
            or len(event_id) > 200
            or not value["goal"].strip()
            or value["workspace_id"] != context.workspace_id
            or value.get("session_id", context.session_id) != context.session_id
        ):
            raise ValueError("Inbound scope or task fields mismatch")
        if value.get("artifact_ids"):
            raise ValueError("CAPABILITY_UNAVAILABLE: artifact ingress gate OB-036 is incomplete")
        payload_hash = hashlib.sha256(doc.canonical).hexdigest()
        scope = context.source_scope
        request_id = "inbox:" + hashlib.sha256(canonicalize([scope, event_id])).hexdigest()
        fingerprint = hashlib.sha256(canonicalize([payload_hash, context.principal_id])).hexdigest()

        def lookup(db: sqlite3.Connection) -> LookupResult | None:
            authorize(db, context)
            if admission is not None:
                admission(db)
            old = db.execute(
                "SELECT i.payload_hash,t.task_id,t.owner_id,t.state,t.version FROM inbox i "
                "JOIN tasks t ON t.task_id=i.task_id "
                "WHERE i.source_scope=? AND i.external_event_id=?",
                (scope, event_id),
            ).fetchone()
            if not old:
                return None
            if old[0] != payload_hash:
                raise RequestConflict("Same inbound event with changed payload")
            if old[2] != context.principal_id:
                raise PermissionError("Inbound task belongs to another owner")
            return LookupResult(
                fingerprint, canonicalize({"task_id": old[1], "state": old[3], "version": old[4]})
            )

        def apply(db: sqlite3.Connection) -> bytes:
            mode = authorize(db, context)
            if admission is not None:
                admission(db)
            task_input = strict_json(doc.canonical)
            if mode == "OFFLINE" and task_input["network_mode"] != "OFFLINE":
                raise PermissionError("Task cannot expand profile network mode")
            if mode == "LOCAL_MODEL" and task_input["network_mode"] == "CONNECTED":
                raise PermissionError("Task cannot expand model egress")
            now = time.time_ns() // 1_000_000
            task_id, budget_id = "tsk_" + secrets.token_hex(16), "bdg_" + secrets.token_hex(16)
            db.execute(
                "INSERT INTO budgets(budget_id,owner_id,currency,amount_limit_micros,"
                "token_limit,created_at,updated_at) "
                "VALUES(?,?,'USD',0,?,?,?)",
                (budget_id, context.principal_id, DEFAULT_TASK_TOKEN_LIMIT, now, now),
            )
            db.execute(
                "INSERT INTO tasks(task_id,session_id,owner_id,budget_id,goal,"
                "checkpoint_json,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    context.session_id,
                    context.principal_id,
                    budget_id,
                    task_input["goal"],
                    canonicalize(
                        {
                            "network_mode": task_input["network_mode"],
                            "workspace_id": context.workspace_id,
                        }
                    ).decode(),
                    now,
                    now,
                ),
            )
            db.execute(
                "INSERT INTO inbox(inbox_id,source_scope,external_event_id,payload_hash,"
                "normalized_payload_json,task_id,status,received_at,processed_at) "
                "VALUES(?,?,?,?,?,?,'PROCESSED',?,?)",
                (
                    "inb_" + secrets.token_hex(16),
                    scope,
                    event_id,
                    payload_hash,
                    doc.canonical.decode(),
                    task_id,
                    now,
                    now,
                ),
            )
            receipt: dict[str, str | int] = {"task_id": task_id, "state": "QUEUED", "version": 0}
            emit_state(db, context, receipt, request_id, fingerprint, "TASK_QUEUED", now)
            return canonicalize(receipt)

        return self._writer.submit(
            WriterCommand(request_id, fingerprint, "inbound", deadline_monotonic_ms, apply, lookup)
        )
