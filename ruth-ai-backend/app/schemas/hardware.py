"""Pydantic schemas for hardware monitoring API endpoint.

Provides structured hardware metrics reporting for:
- GPU (NVIDIA via pynvml)
- CPU (via psutil)
- RAM (via psutil)
- Loaded AI models
- System capacity estimates
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class GPUMetrics(BaseModel):
    """GPU hardware metrics."""

    available: bool = Field(..., description="Whether a GPU is available")
    name: str | None = Field(None, description="GPU model name")
    vram_total_gb: float | None = Field(None, description="Total VRAM in GB")
    vram_used_gb: float | None = Field(None, description="Used VRAM in GB")
    vram_percent: int | None = Field(None, description="VRAM usage percentage")
    utilization_percent: int | None = Field(None, description="GPU compute utilization percentage")
    temperature_c: int | None = Field(None, description="GPU temperature in Celsius")
    source: Literal["model_store_runtime", "unified_runtime", "local_nvml"] | None = Field(
        None, description="Where these figures came from"
    )
    vram_scope: Literal["device", "runtime_allocated"] | None = Field(
        None,
        description=(
            "'device': whole-GPU memory in use (NVML). 'runtime_allocated': memory the "
            "runtime's models have allocated (torch), which leaves out the CUDA context, "
            "the allocator cache and other processes"
        ),
    )


class CPUMetrics(BaseModel):
    """CPU hardware metrics."""

    model: str | None = Field(None, description="CPU model name")
    cores: int | None = Field(None, description="Number of CPU cores")
    usage_percent: float = Field(..., description="Current CPU usage percentage")


class RAMMetrics(BaseModel):
    """RAM memory metrics."""

    total_gb: float = Field(..., description="Total RAM in GB")
    used_gb: float = Field(..., description="Used RAM in GB")
    percent: float = Field(..., description="RAM usage percentage")


class ModelServiceStatus(BaseModel):
    """Status of an individual AI model service."""

    name: str = Field(..., description="Service name")
    models: int = Field(..., description="Number of models loaded")
    status: Literal["healthy", "unhealthy", "unknown"] = Field(
        ..., description="Service health status"
    )


class ModelsMetrics(BaseModel):
    """AI models metrics."""

    loaded_count: int = Field(..., description="Total number of loaded models")
    services: list[ModelServiceStatus] = Field(
        default_factory=list, description="Individual service statuses"
    )
    installed_count: int | None = Field(
        None, description="Models installed in the model store (None: store not configured)"
    )


class CapacityMetrics(BaseModel):
    """Camera capacity, estimated from the measured load of the live cameras."""

    current_cameras: int = Field(..., description="Cameras with models running now")
    estimated_max_cameras: int | None = Field(
        None,
        description=(
            "Cameras the limiting resource could carry at the target utilisation, at the "
            "current models per camera. None when there is no load to measure from"
        ),
    )
    headroom_percent: int | None = Field(
        None, description="Spare capacity, percent of estimated_max_cameras"
    )
    running_models: int | None = Field(
        None, description="Model sessions running across the live cameras"
    )
    models_per_camera: float | None = Field(None, description="Average models per live camera")
    limited_by: Literal["gpu", "cpu"] | None = Field(
        None, description="The resource that runs out first"
    )
    load_per_camera_percent: float | None = Field(
        None, description="Utilisation of the limiting resource per live camera"
    )
    target_percent: int | None = Field(
        None, description="Utilisation the estimate stops at (safety factor)"
    )
    note: str | None = Field(None, description="Why no estimate could be made, if none")


class HardwareResponse(BaseModel):
    """Hardware monitoring response schema.

    Returns real-time hardware utilization metrics for the Ruth AI dashboard.
    Includes GPU, CPU, RAM, loaded models, and capacity estimates.
    """

    timestamp: datetime = Field(..., description="Timestamp of metrics collection")
    gpu: GPUMetrics = Field(..., description="GPU metrics")
    cpu: CPUMetrics = Field(..., description="CPU metrics")
    ram: RAMMetrics = Field(..., description="RAM metrics")
    models: ModelsMetrics = Field(..., description="Loaded AI models metrics")
    capacity: CapacityMetrics = Field(..., description="System capacity estimates")
