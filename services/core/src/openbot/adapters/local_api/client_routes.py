"""Additive, scoped client DTOs; all effects stay in the existing core services."""

import difflib
import hashlib
import re
import sqlite3
from typing import Any, cast

from openbot.application.agent_runtime import AgentRuntime
from openbot.application.client_state import ClientState
from openbot.application.feishu_ingress import FeishuIngress
from openbot.application.operations import task_record
from openbot.contracts import ContractError, strict_json
from openbot.policy.approvals import MAX_PREVIEW_DIFF_BYTES
from openbot.policy.secrets.broker import SecretBroker
from openbot.tools.filesystem_guard import WorkspaceFileGuard


class ClientRoutes:
    def __init__(
        self,
        state: ClientState,
        runtime: AgentRuntime,
        feishu: FeishuIngress | None = None,
        secret_broker: SecretBroker | None = None,
    ):
        self.state, self.runtime = state, runtime
        self.feishu = feishu
        self.secret_broker = secret_broker

    def _safe(self, text: str) -> str:
        return self.state.redactor.sanitize_sink(
            sink="ui_event", text=text, data_class="WORKSPACE"
        ).sanitized_text[:4096]

    def _safe_preview(self, value: Any) -> Any:
        """Scrub every textual leaf, including structured arguments and file paths."""
        if isinstance(value, str):
            return self.state.redactor.sanitize_sink(
                sink="ui_event", text=value, data_class="WORKSPACE"
            ).sanitized_text
        if isinstance(value, dict):
            return {self._safe_preview(k): self._safe_preview(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._safe_preview(item) for item in value]
        return value

    def runs(self) -> dict[str, Any]:
        ctx = self.state.context

        def query(
            db: sqlite3.Connection,
        ) -> tuple[list[tuple[Any, ...]], dict[str, list[dict[str, Any]]]]:
            t_rows = db.execute(
                "SELECT task_id,goal,state,version,checkpoint_json,updated_at FROM tasks "
                "WHERE owner_id=? AND session_id=? "
                "ORDER BY updated_at DESC,task_id DESC LIMIT 100",
                (ctx.principal_id, ctx.session_id),
            ).fetchall()
            unk_by_task: dict[str, list[dict[str, Any]]] = {}
            for t_row in t_rows:
                tid = str(t_row[0])
                op_rows = db.execute(
                    "SELECT operation_id,tool_id,version,unknown_reason,canonical_args_json "
                    "FROM operations WHERE task_id=? AND state='UNKNOWN' ORDER BY created_at",
                    (tid,),
                ).fetchall()
                if op_rows:
                    unk_by_task[tid] = [
                        {
                            "operation_id": str(op_id),
                            "task_id": tid,
                            "tool_name": str(tool_id),
                            "version": int(op_ver),
                            "unknown_reason": str(reason or "unknown_outcome"),
                            "args_summary": self._safe(str(args_json or ""))[:256],
                        }
                        for op_id, tool_id, op_ver, reason, args_json in op_rows
                    ]
            return t_rows, unk_by_task

        rows, unk_by_task = self.state.writer.read(query)
        runs = []
        active = self.runtime.health()["active_task_id"]
        for task, goal, status, version, checkpoint, updated in rows:
            stored = strict_json(checkpoint)
            # A retired marker still names the run; only a live one can need reconciliation.
            live = stored.get("agent_run")
            run = live or stored.get("last_agent_run") or {}
            unk_ops = unk_by_task.get(str(task), [])
            runs.append(
                {
                    "task_id": task,
                    "goal": self._safe(goal),
                    "state": status,
                    "version": version,
                    "run_id": run.get("run_id"),
                    "config_revision": run.get("config_revision"),
                    "updated_at": updated,
                    "requires_reconciliation": bool(
                        unk_ops
                        or status == "RECONCILING"
                        or (
                            live
                            and task != active
                            and status
                            not in {
                                "SUCCEEDED",
                                "FAILED",
                                "CANCELLED",
                                "PARTIAL",
                                "WAITING_APPROVAL",
                            }
                        )
                    ),
                    "unknown_operations": unk_ops,
                }
            )
        return {"runs": runs}

    def preview(self, approval_id: str) -> dict[str, Any]:
        def query(db: sqlite3.Connection) -> dict[str, Any]:
            row = db.execute(
                "SELECT a.operation_id,a.status,a.version,a.binding_hash,a.expires_at,"
                "o.task_id,o.workspace_id,o.tool_id,o.data_class,o.destination_json,"
                "o.canonical_args_json,t.manifest_json,o.resource_snapshot_json,"
                "o.workspace_generation FROM approvals a "
                "JOIN operations o ON o.operation_id=a.operation_id "
                "JOIN tool_registry t ON t.tool_id=o.tool_id AND t.tool_version=o.tool_version "
                "AND t.manifest_digest=o.tool_manifest_digest WHERE a.approval_id=?",
                (approval_id,),
            ).fetchone()
            if not row:
                raise PermissionError("APPROVAL_UNAVAILABLE")
            task_record(db, self.state.context, row[5])
            manifest = strict_json(row[11])
            raw_args = strict_json(row[10]) if row[10] else {}
            res_snap = strict_json(row[12]) if row[12] else {}
            ws_gen_row = db.execute(
                "SELECT generation FROM workspaces WHERE workspace_id=?", (row[6],)
            ).fetchone()
            current_gen = int(ws_gen_row[0]) if ws_gen_row else int(row[13])
            ws_gen_drift = current_gen != int(row[13])
            diff_lines: list[str] = []
            old_sha: str | None = None
            new_sha: str | None = None
            target_path = ""
            files_list: list[dict[str, Any]] = []
            guard = WorkspaceFileGuard(self.runtime.workspace)
            if row[8] != "SECRET" and isinstance(raw_args, dict):
                files_snap = res_snap.get("files", []) if isinstance(res_snap, dict) else []
                snap_by_path: dict[str, str] = {}
                snap_exists_by_path: dict[str, bool] = {}
                for f_item in files_snap:
                    if (
                        isinstance(f_item, dict)
                        and "relative_path" in f_item
                        and "sha256" in f_item
                    ):
                        rel_p = str(f_item["relative_path"])
                        snap_by_path[rel_p] = str(f_item["sha256"]).removeprefix("sha256:")
                        if "exists" in f_item:
                            snap_exists_by_path[rel_p] = bool(f_item["exists"])
                raw_edits: list[dict[str, Any]] = []
                if isinstance(raw_args.get("edits"), list):
                    raw_edits = [e for e in raw_args["edits"] if isinstance(e, dict)]
                elif "old_snippet" in raw_args and "new_snippet" in raw_args:
                    raw_edits = [raw_args]

                for edit in raw_edits:
                    f_path = str(edit.get("path", edit.get("relative_path", "")))
                    old_s = str(edit.get("old_snippet", ""))
                    new_s = str(edit.get("new_snippet", ""))
                    f_old_sha = snap_by_path.get(f_path) or (
                        str(edit["old_sha256"]).removeprefix("sha256:")
                        if "old_sha256" in edit and edit["old_sha256"]
                        else None
                    )
                    is_binary = ("\x00" in old_s) or ("\x00" in new_s)
                    file_drift = False
                    old_source_text = old_s
                    new_source_text = new_s
                    if f_path:
                        try:
                            obs = guard.observe(f_path)
                            if not obs.exists:
                                file_drift = bool(snap_exists_by_path.get(f_path))
                            else:
                                cur_bytes = guard.read_bytes(f_path)
                                if b"\x00" in cur_bytes:
                                    is_binary = True
                                if f_old_sha is not None and obs.sha256 != f_old_sha:
                                    file_drift = True
                        except Exception:
                            file_drift = True
                    if f_old_sha is None and not is_binary:
                        f_old_sha = hashlib.sha256(old_source_text.encode("utf-8")).hexdigest()
                    f_new_sha = (
                        str(edit["new_sha256"]).removeprefix("sha256:")
                        if "new_sha256" in edit and edit["new_sha256"]
                        else hashlib.sha256(new_source_text.encode("utf-8")).hexdigest()
                    )
                    if is_binary:
                        f_diff_lines = ["[BINARY_FILE_UNSUPPORTED]"]
                        f_truncated = False
                    else:
                        diff_seq = list(
                            difflib.unified_diff(
                                old_source_text.splitlines(),
                                new_source_text.splitlines(),
                                fromfile=f"a/{f_path or 'file'}",
                                tofile=f"b/{f_path or 'file'}",
                                lineterm="",
                            )
                        )
                        raw_diff = "\n".join(diff_seq)
                        raw_diff_bytes = raw_diff.encode("utf-8")
                        f_truncated = len(raw_diff_bytes) > MAX_PREVIEW_DIFF_BYTES
                        if f_truncated:
                            raw_diff = raw_diff_bytes[:MAX_PREVIEW_DIFF_BYTES].decode(
                                "utf-8", "ignore"
                            )
                        f_diff_lines = [
                            self._safe(ln.rstrip("\r\n")) for ln in raw_diff.splitlines()
                        ]
                    files_list.append(
                        {
                            "path": f_path,
                            "old_sha256": f_old_sha,
                            "new_sha256": f_new_sha,
                            "diff": "\n".join(f_diff_lines),
                            "diff_lines": f_diff_lines,
                            "truncated": f_truncated,
                            "binary": is_binary,
                            "precondition_drift": file_drift or ws_gen_drift,
                        }
                    )

                if files_list:
                    target_path = files_list[0]["path"]
                    old_sha = files_list[0]["old_sha256"]
                    new_sha = files_list[0]["new_sha256"]
                    diff_lines = [ln for f in files_list for ln in f["diff_lines"]]
                elif row[7] == "exec.run":
                    argv_list = raw_args.get("argv", [])
                    target_path = " ".join(str(x) for x in argv_list)
                    diff_lines = [
                        self._safe(f"image: {raw_args.get('image', '')}"),
                        self._safe(f"argv: {argv_list}"),
                        self._safe(f"network_mode: {raw_args.get('network_mode', 'none')}"),
                        self._safe(f"mounts: {raw_args.get('mounts', [])}"),
                        self._safe(f"limits: {raw_args.get('limits', {})}"),
                    ]
                elif row[7] == "browser.act":
                    target_path = (
                        f"{raw_args.get('action_kind', 'ACT')} "
                        f"{raw_args.get('tag', 'el')}#{raw_args.get('element_index', 0)} "
                        f"@ {raw_args.get('final_origin', '')}"
                    )
                    diff_lines = [
                        self._safe(f"origin: {raw_args.get('final_origin', '')}"),
                        self._safe(f"action_kind: {raw_args.get('action_kind', '')}"),
                        self._safe(f"expected_label: {raw_args.get('expected_label', '')}"),
                        self._safe(f"expected_amount: {raw_args.get('expected_amount', 'N/A')}"),
                        self._safe(f"snapshot_revision: {raw_args.get('snapshot_revision', 0)}"),
                    ]
                else:
                    target_path = str(raw_args.get("path", raw_args.get("subpath", "")))
                    if files_snap and isinstance(files_snap[0], dict):
                        old_sha = str(files_snap[0].get("sha256", "")).removeprefix("sha256:")
                        if target_path:
                            try:
                                obs = guard.observe(target_path)
                                if not obs.exists or obs.sha256 != old_sha:
                                    ws_gen_drift = True
                            except Exception:
                                ws_gen_drift = True

            any_drift = ws_gen_drift or any(f["precondition_drift"] for f in files_list)
            any_binary = any(f["binary"] for f in files_list)
            any_diff_truncated = (
                any(f["truncated"] for f in files_list) or len(row[10]) > MAX_PREVIEW_DIFF_BYTES
            )
            approvable = (
                row[1] == "PENDING" and not any_drift and not any_binary and not any_diff_truncated
            )
            unapprovable_reason: str | None = None
            if any_binary:
                unapprovable_reason = "BINARY_FILE"
            elif any_diff_truncated:
                unapprovable_reason = "DIFF_TRUNCATED"
            elif any_drift:
                unapprovable_reason = "PRECONDITION_DRIFT"
            elif row[1] != "PENDING":
                unapprovable_reason = "NOT_PENDING"

            redacted_args = self.state.redactor.sanitize_sink(
                sink="ui_event", text=row[10], data_class="WORKSPACE"
            )
            effective_data_class = (
                "SENSITIVE"
                if row[8] in {"SECRET", "SENSITIVE"} or redacted_args.redaction_count > 0
                else row[8]
            )
            binding_hash = "sha256:" + row[3]
            return cast(
                dict[str, Any],
                self._safe_preview(
                    {
                        "schema_version": "1.1",
                        "approval_id": approval_id,
                        "operation_id": row[0],
                        "task_id": row[5],
                        "workspace_id": row[6],
                        "status": row[1],
                        "version": row[2] + 1,
                        "binding_hash": binding_hash,
                        "preview_hash": binding_hash,
                        "expires_at_ms": row[4],
                        "tool_name": row[7],
                        "effect": manifest["effect"],
                        "data_class": effective_data_class,
                        "destination_summary": self._safe(row[9]),
                        "resource_summary": row[6],
                        "args_preview": (
                            "[REDACTED_SECRET]"
                            if row[8] == "SECRET"
                            else redacted_args.sanitized_text[:4096]
                        ),
                        "truncated": len(row[10]) > 4096 or any_diff_truncated,
                        "target_path": target_path,
                        "old_sha256": old_sha,
                        "new_sha256": new_sha,
                        "diff_lines": diff_lines,
                        "files": files_list,
                        "exec_preview": raw_args
                        if row[8] != "SECRET"
                        and row[7] == "exec.run"
                        and isinstance(raw_args, dict)
                        else None,
                        "browser_act_preview": raw_args
                        if row[8] != "SECRET"
                        and row[7] == "browser.act"
                        and isinstance(raw_args, dict)
                        else None,
                        "precondition_drift": any_drift,
                        "approvable": approvable,
                        "unapprovable_reason": unapprovable_reason,
                    }
                ),
            )

        return self.state.writer.read(query)

    def handle(
        self,
        *,
        method: str,
        path: str,
        body: str | bytes,
        query: dict[str, str],
        scope: str,
        principal_id: str,
        request_id: str,
        min_retained_seq: int,
    ) -> tuple[int, dict[str, Any]] | None:
        if self.feishu and (path.startswith("/v1/feishu/") or path.startswith("/v1/client/feishu")):
            self.state.settings()
            if principal_id != self.state.context.principal_id:
                raise PermissionError("CLIENT_OWNER_MISMATCH")
            if path.startswith("/v1/feishu/"):
                if scope != "feishu_gateway":
                    raise PermissionError("FEISHU_GATEWAY_SCOPE_REQUIRED")
                if method == "GET" and path == "/v1/feishu/config":
                    return 200, self.feishu.config()
                if method == "POST" and path == "/v1/feishu/events":
                    return 201, self.feishu.receive(body)
                if method == "POST" and path == "/v1/feishu/health":
                    return 200, self.feishu.heartbeat(body)
                if method == "POST" and path == "/v1/feishu/callbacks":
                    return 200, self.feishu.callback(body, preview_fn=self.preview)
                if method == "POST" and path == "/v1/feishu/outbox/claim":
                    return 200, self.feishu.claim_outbox()
                if method == "POST" and path == "/v1/feishu/outbox/complete":
                    return 200, self.feishu.complete_outbox(body)
            else:
                if scope != "owner_cli":
                    raise PermissionError("FEISHU_LOCAL_OWNER_REQUIRED")
                if method == "GET" and path == "/v1/client/feishu":
                    return 200, self.feishu.snapshot()
                doc = strict_json(body)
                if (
                    method == "POST"
                    and path == "/v1/client/feishu/configure"
                    and set(doc) == {"app_id"}
                ):
                    return 200, self.feishu.configure(doc["app_id"], request_id)
                if (
                    method == "POST"
                    and path == "/v1/client/feishu/confirm"
                    and set(doc) == {"candidate_id", "confirm"}
                    and doc["confirm"] is True
                ):
                    return 200, self.feishu.confirm(doc["candidate_id"], request_id)
            raise ContractError("FEISHU_ROUTE_OR_BODY_INVALID")
        if not path.startswith("/v1/client/"):
            return None
        if principal_id != self.state.context.principal_id:
            raise PermissionError("CLIENT_OWNER_MISMATCH")
        self.state.settings()  # Recheck the trusted owner/session even for reads.
        if method != "GET" and scope != "owner_cli":
            raise PermissionError("CLIENT_OWNER_SCOPE_REQUIRED")
        if method == "GET" and path == "/v1/client/settings":
            return 200, self.state.settings()
        if method == "POST" and path == "/v1/client/settings/preview":
            return 200, self.state.preview(body)
        if method == "POST" and path == "/v1/client/settings/apply":
            return 200, self.state.apply(body, request_id)
        if path.startswith("/v1/client/secrets/"):
            if scope != "owner_cli":
                raise PermissionError("CLIENT_OWNER_SCOPE_REQUIRED")
            if self.secret_broker is None:
                raise PermissionError("SECRET_BROKER_UNAVAILABLE")
            if method == "GET" and path == "/v1/client/secrets/status":
                secret_ref = query.get("secret_ref", "")
                if set(query) != {"secret_ref"} or not secret_ref:
                    raise ContractError("SECRET_REF_QUERY_INVALID")
                return 200, self.secret_broker.status(secret_ref)
            if method == "POST" and path == "/v1/client/secrets/set":
                doc = strict_json(body)
                if (
                    not isinstance(doc, dict)
                    or set(doc) != {"secret_ref", "secret_value"}
                    or type(doc.get("secret_ref")) is not str
                    or type(doc.get("secret_value")) is not str
                ):
                    raise ContractError("SECRET_SET_BODY_INVALID")
                s_val = doc["secret_value"]
                self.state.redactor.register_secret(s_val)
                return 200, self.secret_broker.set_secret(doc["secret_ref"], s_val.encode("utf-8"))
            if method == "POST" and path == "/v1/client/secrets/delete":
                doc = strict_json(body)
                if (
                    not isinstance(doc, dict)
                    or set(doc) != {"secret_ref"}
                    or type(doc.get("secret_ref")) is not str
                ):
                    raise ContractError("SECRET_DELETE_BODY_INVALID")
                return 200, self.secret_broker.delete_secret(doc["secret_ref"])
            raise ContractError("SECRET_ROUTE_INVALID")
        if method == "GET" and path == "/v1/client/health":
            health = self.runtime.health()
            if self.feishu:
                health["gateway"] = self.feishu.snapshot()["stage"]
            return 200, health
        if method == "GET" and path == "/v1/client/runs":
            return 200, self.runs()
        if method == "GET" and path == "/v1/client/approvals":
            ctx = self.state.context
            ids = self.state.writer.read(
                lambda db: db.execute(
                    "SELECT a.approval_id FROM approvals a JOIN operations o "
                    "ON o.operation_id=a.operation_id JOIN tasks t ON t.task_id=o.task_id "
                    "WHERE a.status='PENDING' AND a.allowed_actor_id=? AND t.session_id=? "
                    "ORDER BY a.requested_at LIMIT 100",
                    (ctx.principal_id, ctx.session_id),
                ).fetchall()
            )
            return 200, {"approvals": [self.preview(row[0]) for row in ids]}
        match = re.fullmatch(
            r"/v1/client/tasks/(tsk_[A-Za-z0-9_-]{1,80})/(start|resume|trace)", path
        )
        if match:
            task, action = match.groups()
            if method == "POST" and action == "start":
                if strict_json(body) != {}:
                    raise ContractError("CLIENT_START_BODY_MUST_BE_EMPTY_OBJECT")
                return 202, self.runtime.start(task)
            if method == "POST" and action == "resume":
                if strict_json(body) != {}:
                    raise ContractError("CLIENT_RESUME_BODY_MUST_BE_EMPTY_OBJECT")
                return 202, self.runtime.resume_paused(task)
            if method == "GET" and action == "trace":
                cursor = query.get("after_seq", "0")
                if set(query) - {"after_seq"} or not re.fullmatch(r"[0-9]{1,18}", cursor):
                    raise ContractError("CLIENT_TRACE_CURSOR_INVALID")
                after = int(cursor)
                self.state.run(task)
                if after and after < min_retained_seq:
                    return 410, {"code": "EVENT_CURSOR_EXPIRED", "recover": "reload_trace"}
                return 200, self.state.trace(task, after_seq=after)
        return 404, {"code": "CLIENT_ROUTE_NOT_FOUND"}
