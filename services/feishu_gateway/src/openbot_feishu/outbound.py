"""Feishu outbound Outbox adapter and task event projector (F1, F2, F3, F5)."""

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from openbot.application.outbox import GatewaySendResult, OutboxEnvelope, OutboxService
from openbot.contracts import strict_json
from openbot.observability.redaction import RedactionPipeline
from openbot.policy.approvals import MAX_PREVIEW_DIFF_BYTES
from openbot.storage.inbox import InboundContext
from openbot.storage.writer import RequestConflict, Writer

from openbot_feishu.cards import FeishuPlainCardBuilder
from openbot_feishu.progress import FeishuProgressCardCoordinator


@dataclass(frozen=True, slots=True)
class FeishuTransportRequest:
    receive_id_type: str
    receive_id: str
    msg_type: str
    content_json: str
    uuid: str | None
    semantic_key: str
    revision: int


@dataclass(frozen=True, slots=True)
class FeishuTransportResponse:
    code: int
    message_id: str | None = None
    retry_after_ms: int | None = None
    error_code: str | None = None
    disconnected_after_send: bool = False


class FeishuOutboundGatewayAdapter:
    """OutboxGatewayPort adapter with sdk_max_retries=0, redaction, and stable idempotency keys."""

    sdk_max_retries: int = 0

    def __init__(
        self,
        *,
        transport: Callable[[FeishuTransportRequest], FeishuTransportResponse],
        redactor: RedactionPipeline | None = None,
    ) -> None:
        self._transport = transport
        self._redactor = redactor or RedactionPipeline()
        self._semantic_idempotency_keys: dict[tuple[str, str, int], str] = {}

    def capabilities(self) -> frozenset[str]:
        return frozenset({"PROVIDER_IDEMPOTENT", "UPSERT_REVISION", "RECONCILE_ONLY"})

    def _sanitize_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._redactor.sanitize_sink(
                sink="channel_message", text=value, data_class="WORKSPACE"
            ).sanitized_text
        if isinstance(value, dict):
            return {str(k): self._sanitize_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._sanitize_value(v) for v in value]
        return value

    @staticmethod
    def _normalize_card_for_v1(card_obj: Any) -> Any:
        if not isinstance(card_obj, dict) or card_obj.get("schema") == "2.0":
            return card_obj
        elements = card_obj.get("elements")
        if not isinstance(elements, list):
            return card_obj
        normalized_elements: list[Any] = []
        for elem in elements:
            if isinstance(elem, dict) and elem.get("tag") == "collapsible_panel":
                inner_texts = [
                    str(sub.get("content", ""))
                    for sub in elem.get("elements", [])
                    if isinstance(sub, dict)
                ]
                normalized_elements.append(
                    {
                        "tag": "div",
                        "text": {"tag": "lark_md", "content": "\n".join(inner_texts)},
                    }
                )
            else:
                normalized_elements.append(elem)
        return {**card_obj, "elements": normalized_elements}

    def send(self, envelope: OutboxEnvelope) -> GatewaySendResult:
        if envelope.delivery_class == "PROVIDER_IDEMPOTENT":
            if not envelope.provider_idempotency_key:
                return GatewaySendResult(
                    status="PERMANENT_ERROR",
                    error_code="MISSING_PROVIDER_IDEMPOTENCY_KEY",
                    exact_once_supported=False,
                )
            slot_key = (envelope.target_key, envelope.semantic_key, envelope.revision)
            prev_key = self._semantic_idempotency_keys.get(slot_key)
            if prev_key is not None and prev_key != envelope.provider_idempotency_key:
                return GatewaySendResult(
                    status="PERMANENT_ERROR",
                    error_code="IDEMPOTENCY_KEY_ROTATION_FORBIDDEN",
                    exact_once_supported=False,
                )
            self._semantic_idempotency_keys[slot_key] = envelope.provider_idempotency_key

        sanitized_payload = self._sanitize_value(envelope.payload)
        receive_id = str(
            envelope.target.get("chat_id") or envelope.target.get("open_id") or envelope.target_key
        )
        receive_id_type = "chat_id" if "chat_id" in envelope.target else "open_id"
        msg_type = "interactive" if "card_json" in sanitized_payload else "text"
        content_obj = (
            self._normalize_card_for_v1(sanitized_payload["card_json"])
            if "card_json" in sanitized_payload
            else {"text": str(sanitized_payload.get("text", ""))}
        )
        req = FeishuTransportRequest(
            receive_id_type=receive_id_type,
            receive_id=receive_id,
            msg_type=msg_type,
            content_json=json.dumps(content_obj, ensure_ascii=False, sort_keys=True),
            uuid=envelope.provider_idempotency_key,
            semantic_key=envelope.semantic_key,
            revision=envelope.revision,
        )
        resp = self._transport(req)
        if resp.disconnected_after_send:
            return GatewaySendResult(
                status="UNKNOWN",
                error_code=resp.error_code or "TRANSPORT_DISCONNECTED_AFTER_SEND",
                exact_once_supported=False,
            )
        if resp.code == 0:
            return GatewaySendResult(
                status="SENT",
                provider_message_id=resp.message_id or f"om_{envelope.outbox_id}",
                remote_revision=envelope.revision,
                exact_once_supported=(envelope.delivery_class == "PROVIDER_IDEMPOTENT"),
            )
        if resp.code in {429, 502, 503, 504}:
            return GatewaySendResult(
                status="RETRYABLE_ERROR",
                retry_after_ms=500 if resp.retry_after_ms is None else resp.retry_after_ms,
                error_code=resp.error_code or f"HTTP_{resp.code}",
                exact_once_supported=False,
            )
        return GatewaySendResult(
            status="PERMANENT_ERROR",
            error_code=resp.error_code or f"FEISHU_ERR_{resp.code}",
            exact_once_supported=False,
        )


class FeishuTaskEventProjector:
    """Project authoritative task/operation/approval facts from SQLite into Feishu Outbox."""

    def __init__(
        self,
        *,
        writer: Writer,
        outbox: OutboxService,
        redactor: RedactionPipeline | None = None,
        card_builder: FeishuPlainCardBuilder | None = None,
        progress_coordinator: FeishuProgressCardCoordinator | None = None,
    ) -> None:
        self._writer = writer
        self._outbox = outbox
        self._redactor = redactor or RedactionPipeline()
        self._cards = card_builder or FeishuPlainCardBuilder()
        self._progress = progress_coordinator or FeishuProgressCardCoordinator(min_interval_ms=0)
        self._projected_keys: set[tuple[str, str, int]] = set()

    def _sanitize(self, text: str) -> str:
        return self._redactor.sanitize_sink(
            sink="channel_message", text=text, data_class="WORKSPACE"
        ).sanitized_text

    def project_approval_card(
        self,
        context: InboundContext,
        *,
        approval_id: str,
        target_chat_id: str,
        target_open_id: str,
        nonce: str,
        deadline_monotonic_ms: int,
    ) -> dict[str, Any]:
        def query(db: sqlite3.Connection) -> dict[str, Any]:
            row = db.execute(
                "SELECT a.operation_id,a.version,a.binding_hash,a.expires_at,"
                "o.task_id,o.tool_id,o.data_class,o.canonical_args_json "
                "FROM approvals a JOIN operations o ON o.operation_id=a.operation_id "
                "WHERE a.approval_id=?",
                (approval_id,),
            ).fetchone()
            if not row:
                raise KeyError(f"Approval not found: {approval_id}")
            return {
                "operation_id": str(row[0]),
                "version": int(row[1]),
                "binding_hash": "sha256:" + str(row[2]).removeprefix("sha256:"),
                "expires_at": int(row[3]),
                "task_id": str(row[4]),
                "tool_name": str(row[5]),
                "data_class": str(row[6]),
                "raw_args": str(row[7] or ""),
            }

        info = self._writer.read(query)
        truncated = len(info["raw_args"].encode("utf-8")) > MAX_PREVIEW_DIFF_BYTES
        safe_summary = self._sanitize(
            f"Task {info['task_id']} proposes {info['tool_name']}: {info['raw_args'][:256]}"
        )
        rendered = self._cards.build_approval_card_v2(
            approval_id=approval_id,
            task_id=info["task_id"],
            tool_name=info["tool_name"],
            data_class=info["data_class"],
            impact_summary=safe_summary,
            truncated=truncated,
            expected_version=info["version"] + 1,
            binding_hash=info["binding_hash"],
            nonce=nonce,
        )
        target_key = f"feishu:{target_chat_id}"
        semantic_key = f"approval:{approval_id}"
        dedup_slot = (target_key, semantic_key, 1)
        if dedup_slot in self._projected_keys:
            return {
                "status": "ALREADY_PROJECTED",
                "approval_id": approval_id,
                "mode": rendered.mode,
            }
        raw = self._writer.submit(
            self._outbox.enqueue(
                context,
                task_id=info["task_id"],
                target_key=target_key,
                target={"channel": "feishu", "chat_id": target_chat_id, "open_id": target_open_id},
                semantic_key=semantic_key,
                revision=1,
                payload={
                    "kind": "APPROVAL_CARD",
                    "approval_id": approval_id,
                    "mode": rendered.mode,
                    "remote_approve_enabled": rendered.remote_approve_enabled,
                    "card_json": rendered.card_json,
                },
                delivery_class="PROVIDER_IDEMPOTENT",
                provider_idempotency_key=f"feishu_apr:{approval_id}:v1",
                request_id=f"proj-apr:{approval_id}:v1",
                deadline_monotonic_ms=deadline_monotonic_ms,
            )
        ).result(timeout=5)
        self._projected_keys.add(dedup_slot)
        res = dict(strict_json(raw))
        res["mode"] = rendered.mode
        res["remote_approve_enabled"] = rendered.remote_approve_enabled
        return res

    def project_task_state(
        self,
        context: InboundContext,
        *,
        task_id: str,
        target_chat_id: str,
        target_open_id: str,
        summary: str | None = None,
        now_ms: int | None = None,
        deadline_monotonic_ms: int,
    ) -> dict[str, Any] | None:
        def query(db: sqlite3.Connection) -> dict[str, Any]:
            t_row = db.execute(
                "SELECT state,version,goal,cancel_revision FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if not t_row:
                raise KeyError(f"Task not found: {task_id}")
            op_rows = db.execute(
                "SELECT operation_id,state,tool_id FROM operations "
                "WHERE task_id=? ORDER BY created_at DESC,operation_id DESC",
                (task_id,),
            ).fetchall()
            latest_op_id = str(op_rows[0][0]) if op_rows else "op_none"
            has_unknown_op = any(str(r[1]) == "UNKNOWN" for r in op_rows)
            has_executed_op = any(str(r[1]) in {"SUCCEEDED", "UNKNOWN"} for r in op_rows)
            return {
                "state": str(t_row[0]),
                "version": int(t_row[1]),
                "goal": str(t_row[2]),
                "cancel_revision": int(t_row[3]),
                "latest_operation_id": latest_op_id,
                "has_unknown_op": has_unknown_op,
                "has_executed_op": has_executed_op,
            }

        snap = self._writer.read(query)
        effective_state = "UNKNOWN" if snap["has_unknown_op"] else snap["state"]
        ts_ms = int(time.time() * 1000) if now_ms is None else now_ms
        raw_summary = summary or f"Goal: {snap['goal']} -> {effective_state}"
        if effective_state == "CANCELLED":
            raw_summary = (
                f"{raw_summary} | 已停止后续新派发 (0 new dispatches); "
                "已发生的外部动作不会自动回滚。"
            )
        safe_summary = self._sanitize(raw_summary)

        self._progress.record_update(
            task_id=task_id,
            state=effective_state,
            summary=safe_summary,
            now_ms=ts_ms,
        )
        due = self._progress.drain_due(now_ms=ts_ms)
        if not due:
            return None
        upd = due[-1]
        target_key = f"feishu:{target_chat_id}"
        is_terminal = upd.state in {"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED", "UNKNOWN"}
        semantic_key = f"task_result:{task_id}" if is_terminal else f"task_progress:{task_id}"
        dedup_slot = (target_key, semantic_key, upd.card_revision)
        if dedup_slot in self._projected_keys:
            return None

        rendered_card = self._cards.build_result_card(
            task_id=task_id,
            operation_id=snap["latest_operation_id"],
            state=upd.state,
            summary=upd.summary,
        )
        payload: dict[str, Any] = {
            "kind": "RESULT_CARD" if is_terminal else "PROGRESS_CARD",
            "task_id": task_id,
            "state": upd.state,
            "terminal": is_terminal,
            "reconciliation_required": rendered_card.reconciliation_required,
            "cancelled_new_dispatches": upd.state == "CANCELLED",
            "claims_external_effects_rolled_back": False,
            "card_json": rendered_card.card_json,
            "text": upd.summary,
        }
        delivery_class = "PROVIDER_IDEMPOTENT" if is_terminal else "UPSERT_REVISION"
        idem_key = f"feishu_res:{task_id}:{upd.state}:r{upd.card_revision}" if is_terminal else None
        try:
            raw = self._writer.submit(
                self._outbox.enqueue(
                    context,
                    task_id=task_id,
                    target_key=target_key,
                    target={
                        "channel": "feishu",
                        "chat_id": target_chat_id,
                        "open_id": target_open_id,
                    },
                    semantic_key=semantic_key,
                    revision=upd.card_revision,
                    payload=payload,
                    delivery_class=delivery_class,
                    provider_idempotency_key=idem_key,
                    request_id=f"proj-task:{task_id}:{semantic_key}:r{upd.card_revision}",
                    deadline_monotonic_ms=deadline_monotonic_ms,
                )
            ).result(timeout=5)
        except RequestConflict:
            return None
        self._projected_keys.add(dedup_slot)
        return dict(strict_json(raw))
