"""Count-only store models (manifest ``count`` block) and the installer's
draft-id weights lookup.

A counting model must never raise a violation, and its block must change
nothing for any other model: the legacy golden test in test_store_plugin.py
pins the latter for detection output; the tests here pin the rest.
"""

import importlib.util
import io
import json
import pickle
import sys
import types
import zipfile
from pathlib import Path

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
PLUGIN_SRC = HERE.parent / "inference.py"
MANIFESTS = HERE.parent / "manifests"
FRAME = np.zeros((720, 1280, 3), dtype=np.uint8)
PERSON, CHAIR = 0, 56  # COCO class ids


def manifest(name="people_count"):
    return json.loads((MANIFESTS / f"{name}.json").read_text())


def shipped():
    return sorted(p.stem for p in MANIFESTS.glob("*.json"))


# --------------------------------------------------------------------------
# Fake ultralytics (honours conf and the class filter, like predict does)
# --------------------------------------------------------------------------


class _Arr:
    def __init__(self, a):
        self.a = np.asarray(a, dtype=float)

    def cpu(self):
        return self

    def numpy(self):
        return self.a


class _Boxes:
    def __init__(self, rows):
        self.xyxy = _Arr([r[:4] for r in rows] or np.zeros((0, 4)))
        self.conf = _Arr([r[4] for r in rows])
        self.cls = _Arr([r[5] for r in rows])


class FakeYOLO:
    rows = []
    calls = []

    def __init__(self, weights):
        self.weights = weights

    def predict(self, frame, **kwargs):
        FakeYOLO.calls.append(kwargs)
        keep = kwargs.get("classes")
        rows = [r for r in FakeYOLO.rows if r[4] >= kwargs["conf"] and (keep is None or r[5] in keep)]
        return [types.SimpleNamespace(boxes=_Boxes(rows))]


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    def make(name="people_count", mutate=None, tag="x"):
        m = manifest(name)
        if mutate:
            mutate(m)
        d = tmp_path / f"{name}_{tag}" / "1.0.0"
        (d / "weights").mkdir(parents=True)
        (d / "weights" / m["weights"]).write_bytes(b"not a real model")
        (d / "store_manifest.json").write_text(json.dumps(m))
        (d / "inference.py").write_text(PLUGIN_SRC.read_text())
        monkeypatch.setitem(sys.modules, "ultralytics", types.SimpleNamespace(YOLO=FakeYOLO))
        spec = importlib.util.spec_from_file_location(f"store_{name}_{tag}_count", d / "inference.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    FakeYOLO.rows, FakeYOLO.calls = [], []
    return make


def person(conf, x=100):
    return [x, 100, x + 50, 300, conf, PERSON]


# --------------------------------------------------------------------------
# Plugin
# --------------------------------------------------------------------------


def test_counts_people_at_or_above_the_floor(plugin):
    mod = plugin()
    FakeYOLO.rows = [person(0.9), person(0.5, 300), person(0.49, 500)]
    out = mod.infer(FRAME)
    assert out["count"] == 2
    assert out["detection_count"] == 2
    assert [o["confidence"] for o in out["objects"]] == [0.9, 0.5]  # the overlay shows what is counted


def test_empty_scene_counts_zero(plugin):
    out = plugin().infer(FRAME)
    assert out["count"] == 0 and out["objects"] == []
    assert out["violation_detected"] is False


def test_never_a_violation(plugin):
    mod = plugin()
    FakeYOLO.rows = [person(0.99, x) for x in range(0, 1000, 100)]
    out = mod.infer(FRAME)
    assert out["count"] == 10
    assert out["violation_detected"] is False
    assert out["violation_type"] is None and out["detections"] == []
    assert out["confidence"] == 0.0 and out["severity"] == "low"
    assert not any(o["violation"] for o in out["objects"])
    assert out["metadata"]["rules_active"] == [] and out["metadata"]["rules_inactive"] == []


def test_hand_edited_rule_still_cannot_raise_a_violation(plugin):
    """The installer refuses rules beside count; the plugin holds the line anyway."""

    def add_rule(m):
        m["rules"] = [{"id": "x", "classes": ["person"], "min_confidence": 0.5,
                       "violation_type": "crowding", "severity": "critical"}]

    mod = plugin(mutate=add_rule)
    FakeYOLO.rows = [person(0.9)]
    out = mod.infer(FRAME)
    assert out["violation_detected"] is False and out["detections"] == []
    assert out["count"] == 1


def test_predict_uses_count_floor_imgsz_and_person_filter(plugin):
    mod = plugin()
    mod.infer(FRAME)
    call = FakeYOLO.calls[-1]
    assert call["conf"] == 0.5 and call["imgsz"] == 640
    assert call["classes"] == [PERSON]
    assert "iou" not in call  # Ultralytics default


def test_only_counted_classes_are_counted(plugin):
    """Without predict.classes other classes reach the overlay but not the count."""
    mod = plugin(mutate=lambda m: m.pop("predict"))
    FakeYOLO.rows = [person(0.8), [600, 100, 700, 200, 0.9, CHAIR]]
    out = mod.infer(FRAME)
    assert out["count"] == 1
    assert sorted(o["class_name"] for o in out["objects"]) == ["chair", "person"]


def test_count_floor_is_the_manifest_value(plugin):
    def floor(m):
        m["count"]["min_confidence"] = 0.7

    mod = plugin(mutate=floor)
    FakeYOLO.rows = [person(0.69), person(0.7, 300)]
    assert mod.infer(FRAME)["count"] == 1
    assert FakeYOLO.calls[-1]["conf"] == 0.7


@pytest.mark.parametrize("name", [n for n in shipped() if n != "people_count"])
def test_other_models_carry_no_count(plugin, name):
    """The count block is opt-in: no other shipped model gains a count field."""
    assert "count" not in manifest(name)
    mod = plugin(name)
    out = mod.infer(FRAME)
    assert "count" not in out


# --------------------------------------------------------------------------
# Installer: the count block
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ie():
    spec = importlib.util.spec_from_file_location("install_enabled_count", HERE.parent / "install_enabled.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_people_count_manifest_is_valid(ie):
    assert ie.manifest_problems(manifest()) == []


def test_people_count_is_what_was_approved():
    m = manifest()
    assert m["model_id"] == "people_count" and m["display_name"] == "People count"
    assert m["task"] == "detect" and m["imgsz"] == 640
    assert m["count"] == {"classes": ["person"], "min_confidence": 0.5}
    assert m["rules"] == []  # raises no violation type, so it cannot clash with any model
    assert m["predict"] == {"classes": ["person"]}


def problems(ie, mutate):
    m = manifest()
    mutate(m)
    return " | ".join(ie.manifest_problems(m))


@pytest.mark.parametrize("mutate, expected", [
    (lambda m: m.update(rules=[{"id": "r", "classes": ["person"], "min_confidence": 0.5,
                                "violation_type": "crowd", "severity": "low"}]), "rules must be an empty list"),
    (lambda m: m.pop("rules"), "rules must be an empty list"),
    (lambda m: m["count"].update(classes=["worker"]), "not in the model's classes"),
    (lambda m: m["count"].update(classes=[]), "non-empty list"),
    (lambda m: m["count"].update(min_confidence=0), "count.min_confidence"),
    (lambda m: m["count"].update(min_confidence=1.5), "count.min_confidence"),
    (lambda m: m["count"].update(extra=1), "count must be an object"),
    (lambda m: m.update(count=["person"]), "count must be an object"),
    (lambda m: m.update(task="pose"), "count is for detect models"),
    (lambda m: m["predict"].update(classes=["chair"]), "which count needs"),
])
def test_count_problems_caught(ie, mutate, expected):
    assert expected in problems(ie, mutate)


def test_rules_still_required_without_count(ie):
    m = manifest("hard_hat")
    m["rules"] = []
    assert "rules must be a non-empty list" in " | ".join(ie.manifest_problems(m))


def test_contract_says_count_only(ie):
    contract = json.loads(ie.model_yaml(manifest()).split("\n", 1)[1])
    assert contract["description"].endswith("count only")
    other = json.loads(ie.model_yaml(manifest("hard_hat")).split("\n", 1)[1])
    assert other["description"] == "Uploaded model (model store), generic detection plugin"


# --------------------------------------------------------------------------
# Installer: weights by draft id
# --------------------------------------------------------------------------


def _fake_checkpoint(path, names, task="detect"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ckpt/data.pkl", pickle.dumps({"model": {"names": names, "task": task}, "train_args": {"imgsz": 640}}))
    path.write_bytes(buf.getvalue())


def test_every_shipped_manifest_names_its_draft(ie):
    seen = {}
    for name in shipped():
        m = manifest(name)
        assert ie.DRAFT_ID_RE.match(m.get("draft_id", "")), name
        seen.setdefault(m["draft_id"], set()).add(m["weights"])
    assert all(len(files) == 1 for files in seen.values())


@pytest.mark.parametrize("value", [None, "", "pk", "831F152E-384B-47E5-B12B-9DEB8056C384", "../x"])
def test_bad_draft_id_is_a_problem(ie, value):
    m = manifest()
    if value is None:
        m.pop("draft_id")
    else:
        m["draft_id"] = value
    assert "draft_id" in " | ".join(ie.manifest_problems(m))


def test_same_filename_in_two_drafts_is_resolved_by_id(ie, tmp_path):
    """The case that broke filename lookup: two drafts both uploaded best.pt."""
    a, b = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
    for d in (a, b):
        (tmp_path / "drafts" / d / "weights").mkdir(parents=True)
        (tmp_path / "drafts" / d / "weights" / "best.pt").write_bytes(d.encode())
    assert ie.find_draft_weights(tmp_path, a, "best.pt").read_bytes() == a.encode()
    assert ie.find_draft_weights(tmp_path, b, "best.pt").read_bytes() == b.encode()


@pytest.mark.parametrize("draft, filename", [
    ("33333333-3333-4333-8333-333333333333", "best.pt"),   # no such draft
    ("11111111-1111-4111-8111-111111111111", "other.pt"),  # draft without that file
    ("11111111-1111-4111-8111-111111111111", "../best.pt"),
    ("../drafts", "best.pt"),
])
def test_missing_or_unsafe_weights_refused(ie, tmp_path, draft, filename):
    (tmp_path / "drafts" / "11111111-1111-4111-8111-111111111111" / "weights").mkdir(parents=True)
    (tmp_path / "drafts" / "11111111-1111-4111-8111-111111111111" / "weights" / "best.pt").write_bytes(b"x")
    with pytest.raises(SystemExit):
        ie.find_draft_weights(tmp_path, draft, filename)


def test_check_reads_the_named_drafts_weights(ie, tmp_path, capsys):
    """--check compares classes with the weights of the manifest's own draft,
    even when another draft holds a file of the same name."""
    m = manifest()
    coco = m["classes"]
    mine = tmp_path / "drafts" / m["draft_id"] / "weights"
    other = tmp_path / "drafts" / "44444444-4444-4444-8444-444444444444" / "weights"
    mine.mkdir(parents=True), other.mkdir(parents=True)
    _fake_checkpoint(mine / m["weights"], {int(k): v for k, v in coco.items()})
    _fake_checkpoint(other / m["weights"], {0: "person"})
    path = tmp_path / "people_count.json"
    path.write_text(json.dumps(m))
    assert ie.main(["--check", "--store-root", str(tmp_path), str(path)]) == 0, capsys.readouterr().out
    assert "count ['person'] at 0.5" in capsys.readouterr().out


def test_build_tree_for_count_model(ie, tmp_path):
    m = manifest()
    w = tmp_path / "drafts" / m["draft_id"] / "weights"
    w.mkdir(parents=True)
    (w / m["weights"]).write_bytes(b"x")
    ie.build(tmp_path, [m], tmp_path / "out")
    d = tmp_path / "out" / "people_count" / "1.0.0"
    assert (d / "weights" / m["weights"]).stat().st_ino == (w / m["weights"]).stat().st_ino
    assert json.loads((d / "store_manifest.json").read_text()) == m
