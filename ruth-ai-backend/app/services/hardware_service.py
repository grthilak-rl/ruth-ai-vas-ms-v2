"""Hardware monitoring service for Ruth AI Backend.

Provides real-time hardware metrics including:
- GPU (NVIDIA via pynvml)
- CPU (via psutil)
- RAM (via psutil)
- AI model service status
- System capacity estimates

All operations are async with proper error handling.
"""

import asyncio
import platform
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

import httpx
import psutil

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.schemas.hardware import (
    CapacityMetrics,
    CPUMetrics,
    GPUMetrics,
    HardwareResponse,
    ModelServiceStatus,
    ModelsMetrics,
    RAMMetrics,
)

logger = get_logger(__name__)

# Try to import pynvml for NVIDIA GPU monitoring
# This is optional - gracefully handle if not available
try:
    import pynvml

    PYNVML_AVAILABLE = True
except ImportError:
    PYNVML_AVAILABLE = False
    pynvml = None  # type: ignore[assignment]


class HardwareService:
    """Service for collecting hardware metrics.

    Provides async methods for collecting GPU, CPU, RAM, and model
    service information. All methods handle errors gracefully and
    return partial data when full metrics are unavailable.
    """

    def __init__(
        self,
        *,
        settings: Settings | None = None,
    ) -> None:
        """Initialize hardware service.

        Args:
            settings: Application settings (uses get_settings() if not provided)
        """
        self._settings = settings or get_settings()
        self._nvml_initialized = False

    def _init_nvml(self) -> bool:
        """Initialize NVML for GPU monitoring.

        Returns:
            True if NVML is initialized successfully, False otherwise
        """
        if not PYNVML_AVAILABLE:
            return False

        if self._nvml_initialized:
            return True

        try:
            pynvml.nvmlInit()
            self._nvml_initialized = True
            logger.debug("NVML initialized successfully")
            return True
        except Exception as e:
            logger.debug("Failed to initialize NVML", error=str(e))
            return False

    def _shutdown_nvml(self) -> None:
        """Shutdown NVML if initialized."""
        if self._nvml_initialized and PYNVML_AVAILABLE:
            try:
                pynvml.nvmlShutdown()
                self._nvml_initialized = False
            except Exception:
                pass

    async def get_gpu_metrics(self) -> GPUMetrics:
        """GPU metrics, from the runtime that is actually doing the work.

        Order: the model store runtime (all inference since the built-ins
        were retired), then the unified runtime only while
        ``UNIFIED_RUNTIME_IN_USE``, then local NVML. The backend container
        has no GPU of its own, and must not need one: a container with a GPU
        reservation does not start when the driver is gone, which would take
        the UI down in exactly the outage it has to show.
        """
        from app.integrations.unified_runtime.config import get_unified_runtime_config

        config = get_unified_runtime_config()
        sources: list[tuple[str, str]] = []
        if config.model_store_runtime_url:
            sources.append(("model_store_runtime", config.model_store_runtime_url))
        if config.unified_runtime_in_use:
            sources.append(("unified_runtime", self._settings.unified_runtime_url))

        for source, url in sources:
            gpu_metrics = await self._get_gpu_from_runtime(url, source)
            if gpu_metrics.available:
                return gpu_metrics

        return await self._get_gpu_local()

    async def _get_gpu_from_runtime(self, runtime_url: str, source: str) -> GPUMetrics:
        """Fetch GPU metrics from a runtime's /health?verbose=true.

        Utilisation and temperature are NVML readings in the runtime. Memory
        is the whole device when the runtime reports ``memory_scope:
        "device"`` (NVML), else what its models allocated (torch);
        ``vram_scope`` passes that on and the UI labels it.
        """
        try:
            async with asyncio.timeout(self._settings.hardware_model_service_timeout):
                async with httpx.AsyncClient() as client:
                    response = await client.get(
                        f"{runtime_url.rstrip('/')}/health",
                        params={"verbose": "true"},
                    )
                    response.raise_for_status()
                    data = response.json()

            if not data.get("gpu_available"):
                logger.debug("Runtime reports no GPU available", source=source)
                return GPUMetrics(available=False)

            gpu_devices = data.get("gpu_devices") or []
            if not gpu_devices:
                return GPUMetrics(available=True, source=source)

            device = gpu_devices[0]
            total_mb = device.get("total_memory_mb")
            used_mb = device.get("used_memory_mb")
            # 0 MB used is a real reading, not a missing one.
            vram_total_gb = round(total_mb / 1024, 1) if total_mb else None
            vram_used_gb = round(used_mb / 1024, 1) if used_mb is not None else None
            vram_percent = (
                int(round(used_mb / total_mb * 100)) if total_mb and used_mb is not None else None
            )
            util = device.get("utilization_percent")
            temp = device.get("temperature_c")

            return GPUMetrics(
                available=True,
                name=device.get("name"),
                vram_total_gb=vram_total_gb,
                vram_used_gb=vram_used_gb,
                vram_percent=vram_percent,
                utilization_percent=int(round(util)) if util is not None else None,
                temperature_c=int(round(temp)) if temp is not None else None,
                source=source,
                # Runtimes that read NVML say so; older ones report only
                # what their models allocated.
                vram_scope="device" if device.get("memory_scope") == "device" else "runtime_allocated",
            )

        except asyncio.TimeoutError:
            logger.warning("Runtime GPU query timed out", source=source)
            return GPUMetrics(available=False)

        except httpx.HTTPStatusError as e:
            logger.warning(
                "Runtime GPU query failed",
                source=source,
                status_code=e.response.status_code,
            )
            return GPUMetrics(available=False)

        except httpx.RequestError as e:
            logger.debug("Runtime unreachable for GPU query", source=source, error=str(e))
            return GPUMetrics(available=False)

        except Exception as e:
            logger.warning(
                "Unexpected error fetching GPU metrics from runtime",
                source=source,
                error=str(e),
            )
            return GPUMetrics(available=False)

    async def _get_gpu_local(self) -> GPUMetrics:
        """Fallback: Get GPU metrics using local NVIDIA pynvml.

        This is only used if AI Runtime is unavailable. Requires the
        backend container to have GPU access (usually not the case).

        Returns:
            GPUMetrics with GPU information, or available=False if no GPU
        """
        if not self._init_nvml():
            return GPUMetrics(available=False)

        try:
            # Get the first GPU (device 0)
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)

            # Get device name
            name = pynvml.nvmlDeviceGetName(handle)
            if isinstance(name, bytes):
                name = name.decode("utf-8")

            # Get memory info
            mem_info = pynvml.nvmlDeviceGetMemoryInfo(handle)
            vram_total_gb = round(mem_info.total / (1024**3), 1)
            vram_used_gb = round(mem_info.used / (1024**3), 1)
            vram_percent = int((mem_info.used / mem_info.total) * 100)

            # Get utilization
            utilization = pynvml.nvmlDeviceGetUtilizationRates(handle)
            utilization_percent = utilization.gpu

            # Get temperature
            try:
                temperature = pynvml.nvmlDeviceGetTemperature(
                    handle, pynvml.NVML_TEMPERATURE_GPU
                )
            except Exception:
                temperature = None

            return GPUMetrics(
                available=True,
                name=name,
                vram_total_gb=vram_total_gb,
                vram_used_gb=vram_used_gb,
                vram_percent=vram_percent,
                utilization_percent=utilization_percent,
                temperature_c=temperature,
                source="local_nvml",
                vram_scope="device",
            )

        except Exception as e:
            logger.warning("Failed to get local GPU metrics", error=str(e))
            return GPUMetrics(available=False)

    async def get_cpu_metrics(self) -> CPUMetrics:
        """Get CPU metrics using psutil.

        Returns:
            CPUMetrics with CPU information
        """
        try:
            # Get CPU model name
            try:
                # Try to get CPU brand string
                import subprocess

                result = subprocess.run(
                    ["cat", "/proc/cpuinfo"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                cpu_model = None
                for line in result.stdout.split("\n"):
                    if "model name" in line.lower():
                        cpu_model = line.split(":")[1].strip()
                        break
                if not cpu_model:
                    cpu_model = platform.processor() or "Unknown"
            except Exception:
                cpu_model = platform.processor() or "Unknown"

            # Get core count
            cores = psutil.cpu_count(logical=True)

            # Get CPU usage (non-blocking average over interval)
            # Use a short interval to avoid blocking
            usage_percent = psutil.cpu_percent(interval=0.1)

            return CPUMetrics(
                model=cpu_model,
                cores=cores,
                usage_percent=round(usage_percent, 1),
            )

        except Exception as e:
            logger.warning("Failed to get CPU metrics", error=str(e))
            return CPUMetrics(
                model=None,
                cores=None,
                usage_percent=0.0,
            )

    async def get_ram_metrics(self) -> RAMMetrics:
        """Get RAM metrics using psutil.

        Returns:
            RAMMetrics with memory information
        """
        try:
            mem = psutil.virtual_memory()

            return RAMMetrics(
                total_gb=round(mem.total / (1024**3), 1),
                used_gb=round(mem.used / (1024**3), 1),
                percent=round(mem.percent, 1),
            )

        except Exception as e:
            logger.warning("Failed to get RAM metrics", error=str(e))
            return RAMMetrics(
                total_gb=0.0,
                used_gb=0.0,
                percent=0.0,
            )

    async def _query_model_service(
        self,
        name: str,
        url: str,
        timeout_seconds: float = 5.0,
    ) -> ModelServiceStatus:
        """Query a model service for its status.

        Args:
            name: Service name for display
            url: Base URL of the model service
            timeout_seconds: Request timeout

        Returns:
            ModelServiceStatus with service health and model count
        """
        try:
            async with asyncio.timeout(timeout_seconds):
                async with httpx.AsyncClient() as client:
                    response = await client.get(f"{url}/info")
                    response.raise_for_status()
                    data = response.json()

            # Try to extract model count from response
            # Common patterns: "models", "model_count", "loaded_models"
            models_count = 1  # Default assumption
            if isinstance(data, dict):
                if "models" in data:
                    models_value = data["models"]
                    if isinstance(models_value, list):
                        models_count = len(models_value)
                    elif isinstance(models_value, int):
                        models_count = models_value
                elif "model_count" in data:
                    models_count = data.get("model_count", 1)
                elif "loaded_models" in data:
                    models_count = len(data.get("loaded_models", []))

            return ModelServiceStatus(
                name=name,
                models=models_count,
                status="healthy",
            )

        except asyncio.TimeoutError:
            logger.warning(
                f"Model service {name} timed out",
                url=url,
                timeout_seconds=timeout_seconds,
            )
            return ModelServiceStatus(name=name, models=0, status="unhealthy")

        except httpx.HTTPStatusError as e:
            logger.warning(
                f"Model service {name} returned error",
                url=url,
                status_code=e.response.status_code,
            )
            return ModelServiceStatus(name=name, models=0, status="unhealthy")

        except httpx.RequestError as e:
            logger.debug(
                f"Model service {name} unreachable",
                url=url,
                error=str(e),
            )
            return ModelServiceStatus(name=name, models=0, status="unknown")

        except Exception as e:
            logger.warning(
                f"Unexpected error querying model service {name}",
                url=url,
                error=str(e),
            )
            return ModelServiceStatus(name=name, models=0, status="unknown")

    async def get_models_metrics(self) -> ModelsMetrics:
        """Store models ready in the runtime, out of those installed.

        Reads the shared store runtime probe (cached, also behind System
        Health), so this costs no extra call to the runtime.
        """
        from app.services.model_store.enabled import enabled_store_models
        from app.services.model_store.runtime_probe import probe_store_runtime

        probe = await probe_store_runtime()
        if not probe.configured:
            return ModelsMetrics(loaded_count=0, services=[], installed_count=None)

        try:
            installed = len(enabled_store_models())
        except Exception:  # noqa: BLE001 - an unreadable store installs nothing
            installed = 0

        if not probe.reachable:
            status = "unknown"
        elif probe.partially_ready:
            status = "unhealthy"
        else:
            status = "healthy"
        return ModelsMetrics(
            loaded_count=probe.ready if probe.reachable else 0,
            installed_count=installed,
            services=[
                ModelServiceStatus(
                    name="Model store runtime",
                    models=probe.ready if probe.reachable else 0,
                    status=status,
                )
            ],
        )

    async def get_live_load(self) -> tuple[int, int] | None:
        """(live cameras, running model sessions), or None if unknown.

        Same source as the "camera_models" health check: every model in a
        live session. Unavailable (not installed) models run nothing and are
        left out; failing ones still run inference on every frame and count.
        """
        from app.core.database import get_session_factory
        from app.services.camera_model_status import STATUS_UNAVAILABLE, camera_model_statuses

        factory = get_session_factory()
        if factory is None:
            return None
        try:
            async with factory() as db:
                statuses = await asyncio.wait_for(camera_model_statuses(db), timeout=5.0)
        except Exception as e:  # noqa: BLE001 - capacity is best effort
            logger.warning("Could not read camera load for capacity", error=str(e))
            return None
        running = [s for s in statuses if s.in_session and s.status != STATUS_UNAVAILABLE]
        return len({s.device_id for s in running}), len(running)

    async def get_capacity_metrics(
        self,
        gpu_metrics: GPUMetrics,
        cpu_metrics: CPUMetrics,
    ) -> CapacityMetrics:
        """Camera capacity from the measured load (see ``estimate_capacity``)."""
        load = await self.get_live_load()
        if load is None:
            return CapacityMetrics(current_cameras=0, note="Camera load unavailable")
        cameras, running = load
        gpu_avg, cpu_avg = record_load_sample(
            gpu_metrics.utilization_percent if gpu_metrics.available else None,
            cpu_metrics.usage_percent,
        )
        return estimate_capacity(
            live_cameras=cameras,
            running_models=running,
            gpu_util_percent=gpu_avg,
            cpu_util_percent=cpu_avg,
            target_percent=int(round(self._settings.hardware_capacity_safety_factor * 100)),
        )

    async def get_hardware_status(self) -> HardwareResponse:
        """Get complete hardware status.

        Collects all hardware metrics concurrently for efficiency.

        Returns:
            HardwareResponse with all hardware metrics
        """
        try:
            gpu, cpu, ram, models = await asyncio.gather(
                self.get_gpu_metrics(),
                self.get_cpu_metrics(),
                self.get_ram_metrics(),
                self.get_models_metrics(),
            )
            capacity = await self.get_capacity_metrics(gpu, cpu)

            return HardwareResponse(
                timestamp=datetime.now(timezone.utc),
                gpu=gpu,
                cpu=cpu,
                ram=ram,
                models=models,
                capacity=capacity,
            )

        except Exception as e:
            logger.error("Failed to collect hardware metrics", error=str(e))
            # Return minimal response on error
            return HardwareResponse(
                timestamp=datetime.now(timezone.utc),
                gpu=GPUMetrics(available=False),
                cpu=CPUMetrics(model=None, cores=None, usage_percent=0.0),
                ram=RAMMetrics(total_gb=0.0, used_gb=0.0, percent=0.0),
                models=ModelsMetrics(loaded_count=0, services=[]),
                capacity=CapacityMetrics(current_cameras=0, note="Hardware metrics unavailable"),
            )


# ============================================================================
# Capacity from measured load
# ============================================================================

#: Utilisation samples are averaged over this window: one NVML or psutil
#: reading is an instant, and swings by tens of percent between polls.
LOAD_WINDOW_SECONDS = 120.0

_load_samples: deque[tuple[float, float | None, float | None]] = deque()


def record_load_sample(
    gpu_util: float | None,
    cpu_util: float | None,
    now: float | None = None,
) -> tuple[float | None, float | None]:
    """Add a (GPU, CPU) utilisation sample; return the window averages."""
    now = time.monotonic() if now is None else now
    _load_samples.append((now, gpu_util, cpu_util))
    while _load_samples and now - _load_samples[0][0] > LOAD_WINDOW_SECONDS:
        _load_samples.popleft()

    def avg(values: list[float]) -> float | None:
        return sum(values) / len(values) if values else None

    return (
        avg([g for _, g, _ in _load_samples if g is not None]),
        avg([c for _, _, c in _load_samples if c is not None]),
    )


def reset_load_samples() -> None:
    """For tests."""
    _load_samples.clear()


def estimate_capacity(
    *,
    live_cameras: int,
    running_models: int,
    gpu_util_percent: float | None,
    cpu_util_percent: float | None,
    target_percent: int,
) -> CapacityMetrics:
    """How many cameras the hardware could carry, from what it carries now.

    Each resource's utilisation is divided by the live cameras to get the
    load of one camera at today's models per camera; the estimate is how
    many such cameras fit under ``target_percent`` on the resource that runs
    out first. GPU memory is not a limit here: store models are loaded once
    and shared, so another camera on the same models adds compute, not
    weights. Host CPU includes everything on the host (VAS, decoding, the
    databases), so the CPU figure errs on the safe side.
    """
    models_per_camera = round(running_models / live_cameras, 1) if live_cameras else None
    base = dict(
        current_cameras=live_cameras,
        running_models=running_models,
        models_per_camera=models_per_camera,
        target_percent=target_percent,
    )
    if live_cameras == 0:
        return CapacityMetrics(**base, note="No live cameras to measure the load from")

    per_camera: dict[str, float] = {}
    if gpu_util_percent is not None and gpu_util_percent > 0:
        per_camera["gpu"] = gpu_util_percent / live_cameras
    if cpu_util_percent is not None and cpu_util_percent > 0:
        per_camera["cpu"] = cpu_util_percent / live_cameras
    if not per_camera:
        return CapacityMetrics(**base, note="No utilisation reading to measure the load from")

    fits = {r: int(target_percent // load) for r, load in per_camera.items()}
    limited_by = min(fits, key=lambda r: fits[r])
    max_cameras = fits[limited_by]
    headroom = (
        max(0, int(round((max_cameras - live_cameras) / max_cameras * 100))) if max_cameras else 0
    )
    return CapacityMetrics(
        **base,
        estimated_max_cameras=max_cameras,
        headroom_percent=headroom,
        limited_by=limited_by,  # type: ignore[arg-type]
        load_per_camera_percent=round(per_camera[limited_by], 1),
    )
