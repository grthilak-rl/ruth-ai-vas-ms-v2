"""Hardware Capacity card data (GET /api/v1/system/hardware).

Since UNIFIED_RUNTIME_IN_USE=false (19 Nov) every model runs in the model
store runtime, yet the card still read the retired runtime: GPU memory came
back as 0 %, "Models loaded" was a hardcoded 0 and camera capacity a fixed
"2 / 25". These pin the replacements: GPU from the store runtime, models
from the store probe, capacity from the measured load.
"""

from datetime import datetime, timezone

import httpx
import pytest

from app.integrations.unified_runtime import config as runtime_config
from app.schemas.hardware import CPUMetrics, GPUMetrics
from app.services import hardware_service
from app.services.hardware_service import (
    HardwareService,
    estimate_capacity,
    record_load_sample,
    reset_load_samples,
)
from app.services.model_store import enabled as store_enabled
from app.services.model_store import runtime_probe
from app.services.model_store.runtime_probe import StoreRuntimeProbe

STORE_URL = "http://model-store-runtime:8000"

STORE_HEALTH = {
    "status": "healthy",
    "gpu_available": True,
    "gpu_devices": [
        {
            "device_id": 0,
            "name": "NVIDIA GeForce RTX 3090",
            "total_memory_mb": 24115.25,
            "used_memory_mb": 1617.4,
            "utilization_percent": 26.0,
            "temperature_c": 72.0,
        }
    ],
}


@pytest.fixture(autouse=True)
def _clean_samples():
    reset_load_samples()
    yield
    reset_load_samples()


def _config(monkeypatch, *, store_url=STORE_URL, unified_in_use=False):
    cfg = runtime_config.UnifiedRuntimeConfig(
        MODEL_STORE_RUNTIME_URL=store_url,
        UNIFIED_RUNTIME_IN_USE=unified_in_use,
    )
    monkeypatch.setattr(runtime_config, "get_unified_runtime_config", lambda: cfg)


def _fake_http(monkeypatch, responses: dict[str, dict | Exception]):
    """httpx.AsyncClient whose GET answers by host; records the URLs asked."""
    asked: list[str] = []

    class FakeAsyncClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None):
            asked.append(url)
            for prefix, answer in responses.items():
                if url.startswith(prefix):
                    if isinstance(answer, Exception):
                        raise answer
                    return httpx.Response(200, json=answer, request=httpx.Request("GET", url))
            raise httpx.ConnectError("no route", request=httpx.Request("GET", url))

    monkeypatch.setattr(hardware_service.httpx, "AsyncClient", FakeAsyncClient)
    return asked


# --------------------------------------------------------------------------
# GPU
# --------------------------------------------------------------------------


async def test_gpu_comes_from_store_runtime_and_retired_runtime_is_not_asked(monkeypatch):
    _config(monkeypatch, unified_in_use=False)
    asked = _fake_http(monkeypatch, {STORE_URL: STORE_HEALTH})

    gpu = await HardwareService().get_gpu_metrics()

    assert gpu.available and gpu.source == "model_store_runtime"
    assert gpu.name == "NVIDIA GeForce RTX 3090"
    assert gpu.vram_total_gb == 23.6
    assert gpu.vram_used_gb == 1.6
    assert gpu.vram_percent == 7
    assert gpu.utilization_percent == 26
    assert gpu.temperature_c == 72
    assert gpu.vram_scope == "runtime_allocated"
    assert asked == [f"{STORE_URL}/health"]


async def test_runtime_reading_nvml_reports_device_memory(monkeypatch):
    _config(monkeypatch)
    device = {**STORE_HEALTH["gpu_devices"][0], "used_memory_mb": 4035.0, "memory_scope": "device"}
    _fake_http(monkeypatch, {STORE_URL: {**STORE_HEALTH, "gpu_devices": [device]}})

    gpu = await HardwareService().get_gpu_metrics()

    assert gpu.vram_scope == "device"
    assert gpu.vram_used_gb == 3.9
    assert gpu.vram_percent == 17


async def test_zero_used_memory_is_a_reading_not_missing(monkeypatch):
    _config(monkeypatch)
    health = {**STORE_HEALTH, "gpu_devices": [{**STORE_HEALTH["gpu_devices"][0], "used_memory_mb": 0}]}
    _fake_http(monkeypatch, {STORE_URL: health})

    gpu = await HardwareService().get_gpu_metrics()

    assert gpu.vram_used_gb == 0.0
    assert gpu.vram_percent == 0


async def test_unified_runtime_is_used_only_while_in_use(monkeypatch):
    _config(monkeypatch, store_url="", unified_in_use=True)
    service = HardwareService()
    unified = service._settings.unified_runtime_url
    asked = _fake_http(monkeypatch, {unified: STORE_HEALTH})

    gpu = await service.get_gpu_metrics()

    assert gpu.source == "unified_runtime"
    assert asked == [f"{unified.rstrip('/')}/health"]


async def test_unreachable_runtimes_fall_back_to_local_nvml(monkeypatch):
    _config(monkeypatch)
    _fake_http(monkeypatch, {})
    service = HardwareService()

    async def local():
        return GPUMetrics(available=False)

    monkeypatch.setattr(service, "_get_gpu_local", local)
    gpu = await service.get_gpu_metrics()

    assert gpu.available is False


# --------------------------------------------------------------------------
# Models loaded
# --------------------------------------------------------------------------


def _probe(monkeypatch, probe: StoreRuntimeProbe, installed: int):
    async def fake_probe(*, force=False):
        return probe

    monkeypatch.setattr(runtime_probe, "probe_store_runtime", fake_probe)
    monkeypatch.setattr(store_enabled, "enabled_store_models", lambda: {f"m{i}": {} for i in range(installed)})


def _models(states: list[str]):
    return tuple({"model_id": f"m{i}", "state": s} for i, s in enumerate(states))


async def test_models_loaded_is_store_ready_out_of_installed(monkeypatch):
    now = datetime.now(timezone.utc)
    _probe(
        monkeypatch,
        StoreRuntimeProbe(configured=True, reachable=True, checked_at=now, models=_models(["ready"] * 13 + ["failed"])),
        installed=14,
    )

    models = await HardwareService().get_models_metrics()

    assert models.loaded_count == 13
    assert models.installed_count == 14
    assert [(s.name, s.models, s.status) for s in models.services] == [("Model store runtime", 13, "unhealthy")]


async def test_unreachable_store_loads_nothing(monkeypatch):
    now = datetime.now(timezone.utc)
    _probe(monkeypatch, StoreRuntimeProbe(configured=True, reachable=False, checked_at=now), installed=14)

    models = await HardwareService().get_models_metrics()

    assert models.loaded_count == 0
    assert models.installed_count == 14
    assert models.services[0].status == "unknown"


async def test_store_not_configured_has_no_installed_count(monkeypatch):
    now = datetime.now(timezone.utc)
    _probe(monkeypatch, StoreRuntimeProbe(configured=False, reachable=False, checked_at=now), installed=0)

    models = await HardwareService().get_models_metrics()

    assert models.loaded_count == 0 and models.installed_count is None and models.services == []


# --------------------------------------------------------------------------
# Capacity
# --------------------------------------------------------------------------


def test_capacity_from_measured_load_limited_by_gpu():
    # The live system on 12 Dec: 6 cameras, 23 models, GPU 26 %, CPU 16.7 %.
    cap = estimate_capacity(
        live_cameras=6, running_models=23, gpu_util_percent=26.0, cpu_util_percent=16.7, target_percent=80
    )

    assert cap.current_cameras == 6
    assert cap.models_per_camera == 3.8
    assert cap.limited_by == "gpu"
    assert cap.load_per_camera_percent == 4.3
    assert cap.estimated_max_cameras == 18  # 80 // (26 / 6)
    assert cap.headroom_percent == 67
    assert cap.note is None


def test_capacity_limited_by_cpu_when_cpu_is_busier():
    cap = estimate_capacity(
        live_cameras=4, running_models=4, gpu_util_percent=10.0, cpu_util_percent=40.0, target_percent=80
    )

    assert cap.limited_by == "cpu"
    assert cap.estimated_max_cameras == 8
    assert cap.headroom_percent == 50


def test_overloaded_system_reports_fewer_than_current_and_no_headroom():
    cap = estimate_capacity(
        live_cameras=10, running_models=30, gpu_util_percent=95.0, cpu_util_percent=20.0, target_percent=80
    )

    assert cap.estimated_max_cameras == 8
    assert cap.headroom_percent == 0


def test_no_live_cameras_gives_no_estimate():
    cap = estimate_capacity(
        live_cameras=0, running_models=0, gpu_util_percent=3.0, cpu_util_percent=5.0, target_percent=80
    )

    assert cap.estimated_max_cameras is None and cap.headroom_percent is None
    assert cap.note == "No live cameras to measure the load from"


def test_no_utilisation_reading_gives_no_estimate():
    cap = estimate_capacity(
        live_cameras=3, running_models=6, gpu_util_percent=None, cpu_util_percent=None, target_percent=80
    )

    assert cap.estimated_max_cameras is None
    assert cap.current_cameras == 3 and cap.models_per_camera == 2.0


def test_load_samples_are_averaged_over_the_window_and_old_ones_dropped():
    assert record_load_sample(20.0, 10.0, now=0.0) == (20.0, 10.0)
    assert record_load_sample(40.0, None, now=60.0) == (30.0, 10.0)
    # 200 s later the first two are outside the 120 s window.
    assert record_load_sample(None, 30.0, now=200.0) == (None, 30.0)


async def test_capacity_counts_failing_but_not_unavailable_models(monkeypatch):
    from types import SimpleNamespace

    from app.core import database
    from app.services import camera_model_status

    rows = [
        SimpleNamespace(device_id="a", in_session=True, status="running"),
        SimpleNamespace(device_id="a", in_session=True, status="failing"),
        SimpleNamespace(device_id="b", in_session=True, status="unavailable"),
        SimpleNamespace(device_id="c", in_session=False, status="unavailable"),
    ]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def statuses(db):
        return rows

    monkeypatch.setattr(database, "get_session_factory", lambda: Session)
    monkeypatch.setattr(camera_model_status, "camera_model_statuses", statuses)

    assert await HardwareService().get_live_load() == (1, 2)

    cap = await HardwareService().get_capacity_metrics(
        GPUMetrics(available=True, utilization_percent=10), CPUMetrics(usage_percent=5.0)
    )
    assert cap.current_cameras == 1 and cap.running_models == 2
    assert cap.estimated_max_cameras == 8
