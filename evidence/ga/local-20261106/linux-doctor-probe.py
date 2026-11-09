"""Synthetic profile probe; run in the pinned, offline Linux container in batch.md."""

import json
import os
import runpy
import tempfile
from pathlib import Path

DoctorService = runpy.run_path("/doctor.py")["DoctorService"]
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    for name in ("components/locks/mcp-catalog.json", "packaging/runtime-assets.json"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")
    profile = root / "profile"
    profile.mkdir(mode=0o700)
    token = profile / "owner_cli.token"
    token.write_text("synthetic-doctor-token")
    token.chmod(0o644)
    stale = profile / "stale_daemon.pid"
    stale.write_text("999999")
    service = DoctorService(profile, repo_root=root)
    before = service.run_diagnostics()
    after = service.run_diagnostics(fix_safe=True)
    assert before["status"] == "ATTENTION_REQUIRED", before
    assert after["status"] == "PASS", after
    probe = next(p for p in after["probes"] if p["probe_id"] == "macos_keychain")
    assert probe["status"] == "NOT_APPLICABLE"
    assert token.stat().st_mode & 0o077 == 0
    assert not stale.exists()
    print(json.dumps({
        "platform": os.uname().sysname,
        "arch": os.uname().machine,
        "before": before["status"],
        "after": after["status"],
        "keychain": probe["status"],
        "network": "none",
        "scope": "synthetic profile only; catalog and runtime assets are placeholders",
    }))
