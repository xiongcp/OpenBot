"""Daemon remote approval callback use case enforcing paired operator and CAS (OB-050)."""

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from openbot.application.state_machine import TaskStateService
from openbot.contracts import ContractError, strict_json
from openbot.policy.approvals import MAX_PREVIEW_DIFF_BYTES, ApprovalService
from openbot.policy.pairing import PairingService
from openbot.storage.inbox import InboundContext
from openbot.storage.writer import RequestConflict, Writer


@dataclass(frozen=True, slots=True)
class RemoteApprovalResult:
    approved: bool
    status_code: str
    operation_state: str | None
    waited_on_model_or_worker: Literal[False] = False
    decision: str | None = None
    resolved_card_json: dict[str, Any] | None = None
    callback_response: dict[str, Any] | None = None


class RemoteApprovalUseCase:
    """Verify real operator via PairingService, reject cancelled tasks, and execute CAS."""

    def __init__(
        self,
        *,
        default_context: InboundContext,
        writer: Writer,
        pairing: PairingService,
        approvals: ApprovalService,
        tasks: TaskStateService,
        preview_provider: Callable[[str], dict[str, Any]] | None = None,
    ) -> None:
        self._ctx = default_context
        self._writer = writer
        self._pairing = pairing
        self._approvals = approvals
        self._tasks = tasks
        self._preview_provider = preview_provider

    def _is_task_cancelled(self, approval_id: str) -> bool:
        def query(db: sqlite3.Connection) -> bool:
            row = db.execute(
                "SELECT t.state, t.cancel_revision FROM approvals a "
                "JOIN operations o ON o.operation_id = a.operation_id "
                "JOIN tasks t ON t.task_id = o.task_id "
                "WHERE a.approval_id=?",
                (approval_id,),
            ).fetchone()
            if not row:
                return True
            return str(row[0]) in {"CANCELLED", "FAILED", "SUCCEEDED"} or int(row[1]) > 0

        return bool(self._writer.read(query))

    def _check_remote_approvable(self, approval_id: str, decision: str) -> str | None:
        if decision != "APPROVE":
            return None

        def query(db: sqlite3.Connection) -> str | None:
            row = db.execute(
                "SELECT o.data_class, o.canonical_args_json, o.workspace_generation, "
                "w.generation FROM approvals a "
                "JOIN operations o ON o.operation_id = a.operation_id "
                "LEFT JOIN workspaces w ON w.workspace_id = o.workspace_id "
                "WHERE a.approval_id=?",
                (approval_id,),
            ).fetchone()
            if not row:
                return "APPROVAL_REJECTED_OR_STALE"
            data_class = str(row[0])
            raw_args = str(row[1] or "")
            op_gen = int(row[2])
            ws_gen = int(row[3]) if row[3] is not None else op_gen
            if (
                data_class in {"SENSITIVE", "SECRET"}
                or len(raw_args.encode("utf-8")) > MAX_PREVIEW_DIFF_BYTES
            ):
                return "REQUIRE_LOCAL_APPROVAL"
            if ws_gen != op_gen:
                return "APPROVAL_REJECTED_PRECONDITION_DRIFT"
            return None

        db_check = self._writer.read(query)
        if db_check is not None:
            return db_check
        if self._preview_provider is not None:
            try:
                prev = self._preview_provider(approval_id)
            except Exception:
                return "APPROVAL_REJECTED_OR_STALE"
            if prev.get("data_class") in {"SENSITIVE", "SECRET"} or prev.get("truncated") is True:
                return "REQUIRE_LOCAL_APPROVAL"
            reason = prev.get("unapprovable_reason")
            if reason in {"DIFF_TRUNCATED", "BINARY_FILE"}:
                return "REQUIRE_LOCAL_APPROVAL"
            if prev.get("precondition_drift") is True or reason == "PRECONDITION_DRIFT":
                return "APPROVAL_REJECTED_PRECONDITION_DRIFT"
            if not prev.get("approvable", True):
                return "APPROVAL_REJECTED_OR_STALE"
        return None

    def execute_remote_callback(
        self,
        *,
        operator_open_id: str,
        approval_id: str,
        expected_version: int,
        expected_binding_hash: str,
        decision: str,
        nonce: str,
        request_id: str,
        simulate_db_timeout: bool = False,
    ) -> RemoteApprovalResult:
        if simulate_db_timeout:
            return RemoteApprovalResult(
                approved=False,
                status_code="COMMIT_UNCONFIRMED",
                operation_state=None,
            )
        if not operator_open_id or not self._pairing.is_active_owner(operator_open_id):
            return RemoteApprovalResult(
                approved=False,
                status_code="FORBIDDEN_OPERATOR",
                operation_state=None,
            )
        if self._is_task_cancelled(approval_id):
            return RemoteApprovalResult(
                approved=False,
                status_code="APPROVAL_REJECTED_OR_STALE",
                operation_state=None,
            )
        remote_block = self._check_remote_approvable(approval_id, decision)
        if remote_block is not None:
            return RemoteApprovalResult(
                approved=False,
                status_code=remote_block,
                operation_state=None,
            )

        deadline = int(time.monotonic() * 1000) + 3000
        body = json.dumps(
            {
                "expected_version": expected_version,
                "expected_binding_hash": expected_binding_hash,
                "decision": decision,
                "nonce": nonce,
            }
        )
        try:
            raw = self._approvals.decide(self._ctx, approval_id, body, request_id, deadline)
            doc = dict(strict_json(raw))
            return RemoteApprovalResult(
                approved=(decision == "APPROVE" and doc.get("operation_state") == "READY"),
                status_code="DECISION_RECORDED",
                operation_state=str(doc.get("operation_state", "")),
            )
        except (ContractError, PermissionError, RequestConflict):
            return RemoteApprovalResult(
                approved=False,
                status_code="APPROVAL_REJECTED_OR_STALE",
                operation_state=None,
            )
