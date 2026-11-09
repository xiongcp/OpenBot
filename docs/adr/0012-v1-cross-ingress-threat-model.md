# ADR 0012: Cross-Ingress Threat Model and Trust Boundaries for v1.0.0

## Status
Accepted (2026-11-05)

## Context
With `agent_runtime.py`, `client_routes.py`, `apps/desktop` (Tauri 2), and `openbot_feishu/live_gateway.py` merged into `main@20282291`, OpenBot accepts requests and data across multiple surfaces: local owner CLI, Tauri Rust IPC, Feishu gateway, cloud/local model streams, MCP stdio/containers, browser DOM/ARIA snapshots, macOS AX trees, and workspace memory.

## Decision
1. **Untrusted Data Surfaces (`TAINTED_EXTERNAL`)**: Model outputs, skill files, workspace files, web DOM/ARIA trees, macOS `AXUIElement` labels, MCP tool metadata/results, and workspace memory entries are strictly untrusted data (`authoritative_grants=False`). None may mint approvals, alter policy, or execute tools directly.
2. **Server-Derived Principal and Recovery Proof**: Identity, owner role, policy revision, and `runtime_epoch` are derived exclusively by the daemon control plane. `/v1/runtime/recover-epoch` never trusts client-supplied `old_epoch_isolated` booleans; isolation proof comes solely from `ProcessSupervisorService` and container inspection.
3. **Scoped Token & IPC Boundaries**: `owner_cli` tokens, `desktop_ui` tokens, and `gateway` tokens are strictly scoped. Tauri IPC exposes a fixed command allowlist and forbids arbitrary URL forwarding or raw secret retrieval into WebView DOM.
4. **Zero-Argv Secret Handling**: Secrets never enter process `argv`, ambient child `env`, logs, artifacts, or diagnostics bundles.
5. **GA Dual-Mode Browser & External Runtime Boundaries (`K3`)**:
   - Both `managed_chromium` (pinned Playwright Chromium) and `system_chrome` (`/Applications/Google Chrome.app`, macOS `>= 130`) run with dedicated `user_data_dir`, `--remote-debugging-pipe` (no open TCP debugging port), native Seatbelt sandbox (`--no-sandbox` forbidden), and `BrowserLoopbackBoundaryProxy` enforcing domain allowlists and blocking localhost/RFC1918/metadata/file/ws schemes. Neither mode reads personal Chrome profiles or cookies.
   - Python runtime (`python3.12`, `venv`, locked wheels, daemon/gateway entrypoints) is installed outside `OpenBot.app` under `~/Library/Application Support/OpenBot/runtime/<runtime_id>` with SHA-256 verification and atomic current-pointer switching; `.app` never embeds Python or user data.
   - External independent security review (`K4`, `V1-066`) covers the six GA trust boundaries (Desktop UI/Tauri IPC, daemon control plane, dual-mode browser, external runtime installer, macOS Keychain compartments, and Feishu gateway) and remains a required release gate before GA sign-off.
