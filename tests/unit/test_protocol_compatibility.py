"""R15: accept the documented health increment while retaining the frozen protocol."""

import copy
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def verifier(monkeypatch: Any) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "validation"))
    from verify_components import verify_protocol_files

    return verify_protocol_files


def test_health_increment_preserves_legacy_contract(monkeypatch: Any) -> None:
    baseline = json.loads((ROOT / "validation/baseline_compatibility.json").read_text())
    verifier(monkeypatch)(ROOT, baseline)
    api = json.loads((ROOT / "contracts/openapi.yaml").read_text())
    statuses = api["paths"]["/v1/health"]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]["properties"]["status"]["enum"]
    assert set(statuses) == {"READY", "NOT_READY", "DEGRADED", "RECOVERING", "STOPPING"}
    assert baseline["preserved_files"]["contracts/openapi.yaml"]["v1_2_sha256"] == (
        "28d39863a388009513712030a80ad69a2b288f1d89120c6c886d30bebf672a1d"
    )


@pytest.mark.parametrize("change", ["version", "remove_ready", "other_state_machine"])
def test_protocol_validator_still_rejects_unreviewed_changes(
    monkeypatch: Any, tmp_path: Path, change: str
) -> None:
    baseline = json.loads((ROOT / "validation/baseline_compatibility.json").read_text())
    for name in baseline["preserved_files"]:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / name).read_bytes())
    target = tmp_path / "contracts/openapi.yaml"
    api = json.loads(target.read_text())
    if change == "version":
        api["info"]["version"] = "9.9.9"
    elif change == "remove_ready":
        api["paths"]["/v1/health"]["get"]["responses"]["200"]["content"]["application/json"][
            "schema"
        ]["properties"]["status"]["enum"].remove("READY")
    else:
        (tmp_path / "contracts/state-machine.json").write_text("{}\n")
    if change != "other_state_machine":
        target.write_text(json.dumps(api, ensure_ascii=False, indent=2) + "\n")
        # Even changing the new digest cannot authorize an unrelated semantic change.
        baseline = copy.deepcopy(baseline)
        baseline["runtime_protocol_additions"]["contracts/openapi.yaml"]["sha256"] = hashlib.sha256(
            target.read_bytes()
        ).hexdigest()
    with pytest.raises(AssertionError):
        verifier(monkeypatch)(tmp_path, baseline)
