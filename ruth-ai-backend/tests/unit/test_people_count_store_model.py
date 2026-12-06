"""people_count: a count-only store model, as the backend sees it.

Its manifest has a ``count`` block and no rules. The plugin never sets
``violation_detected`` for it; the backend must agree from its side too:
no violation types (nothing to recommend it for, no clash with another
model's types), no zones, and a violation gate nothing can clear.
"""

import json
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from app.services import inference_loop as mod
from app.services.model_store.enabled import read_enabled_models

MANIFESTS = Path(__file__).resolve().parents[3] / "ai" / "store_plugin" / "manifests"


@pytest.fixture
def store(tmp_path):
    d = tmp_path / "people_count" / "1.0.0"
    d.mkdir(parents=True)
    shutil.copy(MANIFESTS / "people_count.json", d / "store_manifest.json")
    return read_enabled_models(tmp_path)


def test_people_count_raises_nothing_and_needs_no_zone(store):
    info = store["people_count"]
    assert info.display_name == "People count"
    assert info.violation_types == ()
    assert info.rule_labels == () and info.rule_severities == ()
    assert info.zone_types == () and info.zone_required_rules == ()
    assert info.all_rules_need_zone is False  # addable to a camera without zones
    assert info.reports_ppe is False
    assert info.persistence_seconds == 0.0


def test_people_count_gate_is_unreachable(store):
    """No rule floors: the gate is 1.0, which no confidence can clear."""
    assert store["people_count"].min_confidence == 1.0


def test_no_shipped_model_shares_a_violation_type_with_people_count(tmp_path):
    """It raises none, so it cannot double-report anything another model reports."""
    for path in MANIFESTS.glob("*.json"):
        m = json.loads(path.read_text())
        d = tmp_path / m["model_id"] / "1.0.0"
        d.mkdir(parents=True)
        (d / "store_manifest.json").write_text(path.read_text())
    models = read_enabled_models(tmp_path)
    assert "people_count" in models
    assert models["people_count"].violation_types == ()


@pytest.mark.parametrize("result", [
    # What the plugin sends: a count, never a violation.
    {"violation_detected": False, "violation_type": None, "confidence": 0.0,
     "detections": [], "count": 7},
    # A hand-edited manifest or plugin bug claiming one: the 1.0 gate still holds.
    {"violation_detected": True, "violation_type": "crowding", "confidence": 0.99,
     "detections": [{"bbox": [0, 0, 1, 1], "confidence": 0.99}], "count": 7},
])
async def test_count_results_never_create_a_violation(store, monkeypatch, result):
    monkeypatch.setattr(mod, "enabled_store_models", lambda: store)
    loop = mod.InferenceLoopService.__new__(mod.InferenceLoopService)
    loop._model_violation_state = {}
    created = []

    async def fake_create(**kwargs):
        created.append(kwargs)

    loop._create_violation = fake_create
    session = uuid4()
    for _ in range(5):
        await loop._apply_violation_rules(session, uuid4(), "vas", "people_count", {"result": result}, 0.7)
    assert created == []
