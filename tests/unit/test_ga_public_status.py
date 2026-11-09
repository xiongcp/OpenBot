import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_ga_status_has_no_unqualified_verified_claims() -> None:
    doc = json.loads((ROOT / "docs/project-status.json").read_text())
    assert doc["primary_platform"]["minimum_version"] == "15"
    assert doc["primary_platform"]["status"] == "TARGET_UNQUALIFIED"
    for cap in doc["capabilities"]:
        assert cap["implementation"] == "PRESENT"
        assert cap["status"] in {"NOT_WIRED", "WIRED_UNVERIFIED"}
        assert cap["qualification"] == "NOT_RUN"
        assert cap["evidence_tier"] is None


def test_public_status_generation_rejects_missing_files_and_forged_qualification(tmp_path) -> None:
    from scripts.generate_public_status import build_status

    audit = json.loads((ROOT / "docs/capability-audit.json").read_text())
    for changes in [
        {"qualification": "VERIFIED", "evidence_tier": "NATIVE"},
        {"wiring": "VERIFIED"},
        {"modules": ["missing.py"]},
        {"modules": ["../outside.py"]},
    ]:
        bad = copy.deepcopy(audit)
        bad["capabilities"][0].update(changes)
        with pytest.raises(ValueError):
            build_status(bad, ROOT)

    # A module merely existing must never upgrade wiring or qualification, nor be imported.
    module = tmp_path / "module.py"
    module.write_text("raise RuntimeError('must not be imported')")
    audit["capabilities"] = [audit["capabilities"][0]]
    audit["capabilities"][0].update(modules=["module.py"], wiring="NOT_WIRED")
    cap = build_status(audit, tmp_path)["capabilities"][0]
    assert cap["status"] == "NOT_WIRED"
    assert cap["qualification"] == "NOT_RUN"


def test_public_status_generated_files_are_current() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/generate_public_status.py"), "--check"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("field", ["method", "entry_points", "limitations", "tasks"])
@pytest.mark.parametrize("invalid", ["missing", "wrong_type", "empty"])
def test_public_status_requires_audit_basis(field: str, invalid: str) -> None:
    from scripts.generate_public_status import build_status

    audit = json.loads((ROOT / "docs/capability-audit.json").read_text())
    target = audit if field == "method" else audit["capabilities"][0]
    if invalid == "missing":
        del target[field]
    else:
        target[field] = (
            123 if invalid == "wrong_type" else ([] if field in {"entry_points", "tasks"} else "")
        )
    with pytest.raises(ValueError, match="PUBLIC_STATUS_AUDIT_BASIS_REQUIRED"):
        build_status(audit, ROOT)
