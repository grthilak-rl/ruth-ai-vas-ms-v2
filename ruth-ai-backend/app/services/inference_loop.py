"""
Inference Loop Service

Runs continuous AI inference on active stream sessions.
This is the missing component that connects:
- VAS (frame source)
- AI Runtime (inference engine)
- Violations (result storage)

Architecture:
- Main loop runs in a background asyncio task
- For each active session, fetch a frame and run inference
- If violation detected, create a violation record
- Respects inference_fps setting per session

Usage:
    loop = InferenceLoopService(
        runtime_router=router,
        violation_service=violation_service,
        db_session_factory=get_db,
    )

    # Start the loop (background task)
    await loop.start()

    # Stop gracefully
    await loop.stop()
"""

import asyncio
import base64
import os
import random
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Callable, Dict, Optional
from uuid import UUID

from sqlalchemy import select, and_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.services.model_store.enabled import enabled_store_models
from pathlib import Path

from app.core.config import get_settings
from app.models import (
    Device,
    Evidence,
    EvidenceStatus,
    EvidenceType,
    StreamSession,
    StreamState,
    Violation,
    ViolationStatus,
)
from app.models.enums import is_known_violation_type, resolve_violation_type
from app.services.violation_severity import resolve_severity
from app.integrations.unified_runtime.router import RuntimeRouter
from app.integrations.vas import VASClient

from app.services.camera_model_status import tracker as model_status_tracker
from app.services.people_count import collector as people_count_collector
logger = get_logger(__name__)


def _normalize_bbox(bbox: Any) -> Optional[Dict[str, int]]:
    """Normalize a model bbox into the documented {x, y, width, height} shape.

    Models report corner coordinates as ``[x1, y1, x2, y2]`` in the pixel
    space of the inferenced frame. The API contract (and the review overlay)
    expect top-left plus extent, so convert once here at persistence time
    rather than teaching every consumer both shapes.

    Args:
        bbox: Raw bbox from the model. Accepts ``[x1, y1, x2, y2]`` or an
            already-normalized dict.

    Returns:
        Dict with int x/y/width/height, or None if the input is unusable.
    """
    if isinstance(bbox, dict):
        if {"x", "y", "width", "height"} <= bbox.keys():
            return {
                "x": int(bbox["x"]),
                "y": int(bbox["y"]),
                "width": int(bbox["width"]),
                "height": int(bbox["height"]),
            }
        return None

    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None

    try:
        x1, y1, x2, y2 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return None

    # Corners may arrive in either order; normalize so extents stay positive.
    left, right = sorted((x1, x2))
    top, bottom = sorted((y1, y2))

    return {
        "x": int(round(left)),
        "y": int(round(top)),
        "width": int(round(right - left)),
        "height": int(round(bottom - top)),
    }


# ---------------------------------------------------------------------------
# GPU budget
# ---------------------------------------------------------------------------
# Inference is GPU-bound and the GPU is shared by every active camera, so a
# fixed per-camera fps is not something we can promise: measured fall_detection
# runs ~94ms and ppe_detection ~295ms, meaning one 3090 sustains roughly 10
# fall inferences/sec in total. Ask 7 cameras for 2fps each and demand (14/sec)
# exceeds supply; the loop would fall further behind on every camera and the
# frames it did inference would be increasingly stale.
#
# So per-camera fps is derived, not configured: cameras get the target rate
# when the GPU has room, and an equal share of capacity when it doesn't. Adding
# a camera slows every camera a little instead of overcommitting the GPU.
TARGET_FPS = float(os.getenv("RUTH_INFERENCE_TARGET_FPS", "2.0"))
MIN_FPS = float(os.getenv("RUTH_INFERENCE_MIN_FPS", "0.2"))
# Kept at 2, but NOT because the GPU is saturated — that earlier conclusion
# was drawn against the built-in runtime and no longer holds.
#
# Measured on the HPCL store deployment (11 cameras x 3 models, 2026-10-17,
# 9670 paired spans over 10 minutes): 16.1 inferences/s aggregate at 43ms
# mean latency, with GPU utilisation 22-41% (median 26%) and 17% VRAM. Max
# concurrent in-flight requests at the store runtime: 1, with zero
# overlapping spans. The binding constraint is that the store runtime
# blocks its event loop — ai/server/routes/inference.py calls
# sandbox_manager.execute() synchronously inside an async handler, under a
# single uvicorn worker — so raising this semaphore alone changes nothing.
#
# Raise it only together with that hand-off, and re-measure both the
# aggregate rate and p95 latency afterwards.
#
# An earlier version of this comment also blamed the bump for a "session
# handling race" in the violation-write path. That was wrong. The
# "This Session's transaction has been rolled back" errors were not a race and
# had nothing to do with concurrency — each call already gets its own session.
# They were an invalid enum value failing the insert, with the real cause
# masked by the hand-driven session generator. Both are fixed (see _db() and
# VIOLATION_TYPE_MAP); the value stays at 2 purely on the throughput evidence.
INFERENCE_CONCURRENCY = int(os.getenv("RUTH_INFERENCE_CONCURRENCY", "2"))

# Store (uploaded) models get their own budget, because they are served by a
# different process with different limits. Keeping one shared semaphore
# meant the two runtimes throttled each other: raising the budget to let the
# store runtime work harder would also have let more built-in inference in
# flight, on a path whose concurrency has never been validated.
#
# Defaults to the same 2, so this split changes nothing until it is raised
# deliberately. Raise it only once the store runtime can actually use the
# extra slots — see RUTH_RUNTIME_OFFLOAD_INFERENCE in
# ai/server/routes/inference.py and BL-5. Raising this alone does nothing:
# the store runtime blocks its event loop and serves one request at a time
# regardless of how many the backend offers it.
STORE_INFERENCE_CONCURRENCY = int(
    os.getenv("RUTH_STORE_INFERENCE_CONCURRENCY", "2")
)

# BL-10 (a). Charge the GPU budget for inference time only, not for the
# frame fetch that precedes it.
#
# InferenceBudget exists to keep aggregate GPU demand under
# MAX_GPU_UTILIZATION. It is currently fed `fetch_seconds + inference`,
# so network I/O to VAS — which never touches the GPU — consumes the GPU
# budget. Measured on HPCL 2026-10-17: 145 ms recorded, of which only
# 65 ms was inference, so roughly half the "GPU" budget was spent on
# fetch and every camera was paced at half the rate the GPU could serve.
#
# Off by default: this changes pacing for every camera, so it ships dark
# and is enabled once the fetch figures below confirm the premise.
BUDGET_EXCLUDE_FETCH = os.getenv("RUTH_BUDGET_EXCLUDE_FETCH", "").lower() in (
    "1", "true", "yes", "on"
)

# Fraction of frame fetches to log, and the threshold above which one is
# logged regardless. `fetch_seconds` is measured on every tick and then
# thrown away into the budget, so its distribution has never been
# observed — the 80 ms figure in BL-10 is inferred from the achieved rate,
# not measured. Sampled because ticks run at ~16/s fleet-wide and logging
# all of them would bury everything else.
FETCH_LOG_SAMPLE = float(os.getenv("RUTH_FETCH_LOG_SAMPLE", "0.02"))
SLOW_FETCH_SECONDS = float(os.getenv("RUTH_SLOW_FETCH_SECONDS", "0.5"))

# Occupancy ceiling the scheduler aims for.
#
# This is deliberately > 1.0, which needs explaining. record_latency() times
# the whole submit_inference round trip — frame fetch, base64, HTTP to the
# runtime, and only then the GPU — so the "latency" the budget divides by is
# roughly 2.4x actual GPU time (measured: ~200ms round trip vs ~83ms
# fall_detection inference). Treating that as GPU occupancy made the loop pace
# to a real GPU utilisation of 0.42 when it believed it was at 0.85, costing
# about half the achievable throughput.
#
# Raising the ceiling compensates. Measured on this deployment: at 1.7 the
# 4-camera set reached 1.5fps (fall) with real GPU occupancy of only 0.66, so
# the round trip is ~283ms against ~83ms of GPU — a ratio of ~3.4x rather than
# the 2.4x first estimated. 2.3 buys the full 2fps target and lands real GPU
# occupancy near 0.88. It is safe for the value to exceed 1.0 precisely
# because the divisor is not GPU time — sessions waiting on HTTP overlap with
# sessions on the GPU.
#
# Overshooting is self-correcting rather than dangerous: saturating the GPU
# raises measured latency, which feeds the EWMA and pulls the allocated fps
# back down on the next iteration.
#
# This is the quick knob, not the correct fix. The correct fix is to time only
# the runtime call so this number means what its name says; then this drops
# back to ~0.85. Tracked as a follow-up.
MAX_GPU_UTILIZATION = float(os.getenv("RUTH_INFERENCE_MAX_GPU_UTIL", "2.3"))

# Until a model has been measured, assume the slower of the two known models
# so early iterations under-schedule rather than overcommit.
DEFAULT_LATENCY_S = 0.3

#: Assumed frame-fetch cost before any has been observed. Deliberately on
#: the high side: under-estimating it would let the scheduler ask for
#: intervals the loop cannot meet during the first few ticks.
DEFAULT_FETCH_S = 0.15
LATENCY_EWMA_ALPHA = 0.3


class InferenceBudget:
    """Shares finite GPU capacity across the active inference sessions.

    Tracks how long each model actually takes and hands out a per-iteration
    sleep interval that keeps aggregate GPU demand under MAX_GPU_UTILIZATION.
    Degradation is graceful and automatic: with few cameras everyone gets
    TARGET_FPS, and as cameras are added each one's rate falls until it reaches
    MIN_FPS — a floor, so a saturated system still makes progress on every
    camera rather than starving some completely.
    """

    def __init__(self) -> None:
        self._active: set = set()
        self._latency_s: Dict[str, float] = {}
        #: Fleet-wide frame-fetch EWMA; None until the first tick.
        self._fetch_s: Optional[float] = None

    def register(self, session_id: UUID) -> None:
        self._active.add(session_id)

    def unregister(self, session_id: UUID) -> None:
        self._active.discard(session_id)

    @property
    def active_count(self) -> int:
        return len(self._active)

    def record_latency(self, model_id: str, seconds: float) -> None:
        """Fold one observed inference duration into the model's EWMA."""
        previous = self._latency_s.get(model_id)
        if previous is None:
            self._latency_s[model_id] = seconds
        else:
            self._latency_s[model_id] = (
                LATENCY_EWMA_ALPHA * seconds
                + (1 - LATENCY_EWMA_ALPHA) * previous
            )

    def latency_for(self, model_id: str) -> float:
        return self._latency_s.get(model_id, DEFAULT_LATENCY_S)

    def record_fetch(self, seconds: float) -> None:
        """Fold one observed frame-fetch duration into the fleet-wide EWMA.

        Tracked separately from inference because it is a different
        resource: fetch is network I/O to VAS, inference is the GPU. Once
        BUDGET_EXCLUDE_FETCH drops fetch out of the GPU budget, the
        scheduler still needs it — a tick costs fetch + inference in wall
        time whatever the GPU is doing, and an interval shorter than that
        is one the loop cannot meet.

        Fleet-wide rather than per-camera: every camera reads its frame
        from the same VAS, and one EWMA is enough to floor an interval.
        """
        previous = self._fetch_s
        if previous is None:
            self._fetch_s = seconds
        else:
            self._fetch_s = (
                LATENCY_EWMA_ALPHA * seconds + (1 - LATENCY_EWMA_ALPHA) * previous
            )

    def fetch_estimate(self) -> float:
        """Current frame-fetch EWMA, or a conservative default."""
        return self._fetch_s if self._fetch_s is not None else DEFAULT_FETCH_S

    def min_tick_seconds(self, model_id: str) -> float:
        """The shortest interval a tick for this model can actually sustain.

        A tick costs one fetch plus one inference in wall time. Scheduling
        faster than that does not make it faster; it makes the loop
        permanently late, so every iteration fires immediately and the
        session spins without gaining throughput.
        """
        return self.fetch_estimate() + self.latency_for(model_id)

    def fps_for(self, model_id: str) -> float:
        """Per-camera fps this model can sustain given current contention."""
        n = max(1, self.active_count)
        latency = self.latency_for(model_id)
        if latency <= 0:
            return TARGET_FPS
        # Each inference occupies the GPU for `latency`, and n cameras share
        # it, so the fair share per camera is util / (n * latency).
        fair_share_fps = MAX_GPU_UTILIZATION / (n * latency)
        return max(MIN_FPS, min(TARGET_FPS, fair_share_fps))

    def interval_for(self, model_id: str) -> float:
        """Seconds to wait between inferences for one camera."""
        return 1.0 / self.fps_for(model_id)

    # Multi-model sessions register one consumer per (session, model) rather
    # than one per session, so active_count counts every model stream sharing
    # the GPU. With no multi-model session, consumers == sessions and the
    # single-model pacing above is exactly what it was.

    def fps_for_consumer(self, model_id: str, desired_fps: float) -> float:
        """fps for one model on a multi-model camera, capped at what it asks for.

        Same fair-share rule as fps_for, but the cap is the model's own desired
        rate (recommended_fps or a per-camera override) instead of TARGET_FPS.
        MIN_FPS is a floor on the *schedule*, not a guarantee: see the module
        notes on saturation.
        """
        n = max(1, self.active_count)
        latency = self.latency_for(model_id)
        if latency <= 0:
            return desired_fps
        fair_share_fps = MAX_GPU_UTILIZATION / (n * latency)
        return max(MIN_FPS, min(desired_fps, fair_share_fps))


class InferenceLoopService:
    """
    Background service that runs inference on active streams.

    This service:
    1. Monitors all active stream sessions
    2. For each session, periodically fetches frames and runs inference
    3. Creates violations when detections occur
    4. Handles errors gracefully without stopping the loop
    """

    def __init__(
        self,
        runtime_router: RuntimeRouter,
        vas_client: VASClient,
        db_session_factory: Callable[[], AsyncSession],
        loop_interval: float = 0.5,  # Check for new sessions every 500ms
    ):
        """
        Initialize inference loop service.

        Args:
            runtime_router: Router for AI inference
            vas_client: VAS client for frame fetching
            db_session_factory: Factory to create DB sessions
            loop_interval: How often to check for active sessions
        """
        self._runtime_router = runtime_router
        self._vas_client = vas_client
        self._db_session_factory = db_session_factory
        self._loop_interval = loop_interval
        self._settings = get_settings()

        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._session_tasks: Dict[UUID, asyncio.Task] = {}  # session_id -> task

        # Violation debouncing state per session
        # Tracks: last violation state, last violation time, active zones with violations
        self._violation_state: Dict[UUID, Dict[str, Any]] = {}  # session_id -> state
        self._violation_cooldown_seconds = 30  # Minimum seconds between violations for same zone

        # GPU budget shared by every session task. The semaphore bounds how many
        # inferences are in flight so a burst of sessions can't queue work
        # faster than the GPU drains it; the budget derives each session's pace.
        self._budget = InferenceBudget()
        self._gpu_slots = asyncio.Semaphore(INFERENCE_CONCURRENCY)
        # Separate budget for uploaded models (see STORE_INFERENCE_CONCURRENCY).
        self._store_gpu_slots = asyncio.Semaphore(STORE_INFERENCE_CONCURRENCY)

        # session_id -> device_id, so a cancelled session can drop its
        # device's detections (the cancel path has no device_id otherwise).
        self._session_devices: Dict[UUID, UUID] = {}

        # Newest detection result per device, for browser overlays to read.
        # Bounded by definition: one entry per device, overwritten in place,
        # and dropped when the device's session stops.
        self._latest_detections: Dict[UUID, Dict[str, Any]] = {}

        # --- Multi-model sessions (stream_sessions.models) -------------------
        # Sessions whose `models` is NULL never touch any of this: they run
        # _inference_task exactly as before.
        #
        # Per-session task bookkeeping:
        #   {"kind": "legacy"|"multi", "revision": int|None, "model_id": str}
        self._task_meta: Dict[UUID, Dict[str, Any]] = {}
        # Sessions whose task is being swapped right now; _main_loop skips them
        # so it can't start a second task in the middle of the handover.
        self._handovers: set = set()
        # Violation writes in progress per session. A handover cancels the old
        # task only when this is 0, i.e. never between a violation's commit and
        # the duplicate-suppression state update that follows it.
        self._violation_writes: Dict[UUID, int] = {}
        # Last clip request per camera, for the cooldown in _clip_allowed.
        self._last_clip_at: Dict[str, datetime] = {}
        # Camera name per device, refreshed by _main_loop. Only used to
        # label store-model inference requests; see _request_config.
        self._device_names: Dict[UUID, str] = {}
        # Duplicate-suppression state per (session_id, model_id).
        self._model_violation_state: Dict[tuple, Dict[str, Any]] = {}
        # Newest result per (device_id, model_id). The session's first model is
        # also published to _latest_detections, so /detections/latest keeps
        # working for every camera.
        self._latest_model_detections: Dict[tuple, Dict[str, Any]] = {}
        # Cooperative stop for multi-model tasks: a handover sets the event
        # and the task exits after finishing its current tick, so no DB write
        # or inference is ever cancelled half-way.
        self._task_stop: Dict[UUID, asyncio.Event] = {}

        # VAS stream-state cache populated by VASEventConsumer.
        # Maps stream_id/room_id (string) -> "active" | "paused".
        self._vas_stream_state: Dict[str, str] = {}

    async def activate(self, stream_id: str) -> None:
        """Mark a VAS stream as active (called by VASEventConsumer).

        Today this is a notification-only entry point: it records that VAS
        has started producing frames for `stream_id`. The inference loop
        still picks up work from StreamSession DB rows; this method does
        NOT auto-create sessions.
        """
        self._vas_stream_state[stream_id] = "active"
        logger.info("VAS stream marked active", stream_id=stream_id)

    async def pause(self, stream_id: str) -> None:
        """Mark a VAS stream as paused/stopped (called by VASEventConsumer)."""
        self._vas_stream_state[stream_id] = "paused"
        logger.info("VAS stream marked paused", stream_id=stream_id)

    def vas_stream_is_paused(self, stream_id: str) -> bool:
        """True only when VAS has explicitly reported this stream as paused.

        Returns False when the cache has no entry for the stream (unknown
        state). This is deliberate: VAS does not publish events on the
        start-stream reconnect path, so an absent cache entry should not
        gate inference. If VAS isn't actually producing, the snapshot
        fetch will fail loudly — more useful than a silent skip.
        """
        return self._vas_stream_state.get(stream_id) == "paused"

    async def start(self) -> None:
        """Start the inference loop as a background task."""
        if self._running:
            logger.warning("Inference loop already running")
            return

        self._running = True
        self._task = asyncio.create_task(self._main_loop())
        logger.info("Inference loop started")

    async def stop(self) -> None:
        """Stop the inference loop gracefully."""
        self._running = False

        # Cancel all session tasks
        # Iterate a snapshot: each cancelled task's own exit cleanup removes
        # its entry from _session_tasks, which would otherwise raise
        # "dictionary changed size during iteration" and skip cancelling the
        # main loop below.
        for session_id, task in list(self._session_tasks.items()):
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            logger.debug(f"Cancelled inference task for session {session_id}")

        self._session_tasks.clear()

        # Cancel main loop task
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

        logger.info("Inference loop stopped")

    async def _main_loop(self) -> None:
        """Main loop that monitors active sessions."""
        while self._running:
            try:
                async with self._db() as db:
                    # Get all LIVE sessions
                    stmt = select(StreamSession).where(
                        StreamSession.state == StreamState.LIVE
                    )
                    result = await db.execute(stmt)
                    active_sessions = list(result.scalars().all())

                    # Camera names for the store plugin's trial summaries.
                    # Refreshed every pass rather than cached once, so a
                    # rename follows without a restart. One small query over
                    # the live devices; negligible beside the session read.
                    device_ids = {s.device_id for s in active_sessions}
                    if device_ids:
                        names = await db.execute(
                            select(Device.id, Device.name).where(Device.id.in_(device_ids))
                        )
                        self._device_names = {did: name for did, name in names.all()}

                    # Start tasks for new sessions
                    active_session_ids = {s.id for s in active_sessions}
                    for session in active_sessions:
                        if session.id in self._handovers:
                            continue
                        if session.id not in self._session_tasks:
                            if session.models is None:
                                self._start_session_task(session)
                                self._task_meta[session.id] = {
                                    "kind": "legacy",
                                    "revision": None,
                                    "model_id": session.model_id,
                                }
                            else:
                                self._start_multi_task(session)
                        elif session.models is not None and self._needs_handover(session):
                            self._handovers.add(session.id)
                            asyncio.create_task(self._handover(session))

                    # Stop tasks for sessions that are no longer active
                    for session_id in list(self._session_tasks.keys()):
                        if session_id not in active_session_ids:
                            self._stop_session_task(session_id)

            except Exception as e:
                logger.error(f"Error in inference main loop: {e}", exc_info=True)

            await asyncio.sleep(self._loop_interval)

    def _start_session_task(self, session: StreamSession) -> None:
        """Start inference task for a session."""
        task = asyncio.create_task(
            self._inference_task(
                session_id=session.id,
                device_id=session.device_id,
                vas_stream_id=session.vas_stream_id,
                model_id=session.model_id,
                model_version=session.model_version,
                model_config=session.model_config,
                inference_fps=session.inference_fps or 5,
                confidence_threshold=session.confidence_threshold or 0.7,
            )
        )
        self._session_tasks[session.id] = task
        self._session_devices[session.id] = session.device_id
        logger.info(
            "Started inference task",
            session_id=str(session.id),
            model_id=session.model_id,
            fps=session.inference_fps,
        )

    def _stop_session_task(self, session_id: UUID) -> None:
        """Stop inference task for a session."""
        if session_id in self._session_tasks:
            task = self._session_tasks.pop(session_id)
            task.cancel()
            # Free this session's share of the GPU budget so the remaining
            # cameras immediately re-pace to the larger slice available.
            self._budget.unregister(session_id)
            # Drop the device's last detection. Without this, turning a model
            # off would leave its final result readable forever and browsers
            # would keep drawing ghost boxes over a camera with no active
            # model. Cancellation skips the task's own exit path, so this is
            # the only place the toggle-off case gets cleaned up.
            device_id = self._session_devices.pop(session_id, None)
            if device_id is not None:
                self._latest_detections.pop(device_id, None)
                self._clear_model_detections(device_id)
            self._task_meta.pop(session_id, None)
            self._task_stop.pop(session_id, None)
            self._clear_model_violation_state(session_id)
            logger.info("Stopped inference task", session_id=str(session_id))

    async def _inference_task(
        self,
        session_id: UUID,
        device_id: UUID,
        vas_stream_id: Optional[str],
        model_id: str,
        model_version: Optional[str],
        model_config: Optional[Dict[str, Any]],
        inference_fps: int,
        confidence_threshold: float,
    ) -> None:
        """
        Run continuous inference for a single session.

        Args:
            session_id: Stream session UUID
            device_id: Device UUID
            vas_stream_id: VAS stream ID for frame fetching
            model_id: AI model to run
            model_version: Model version
            model_config: Model-specific config (zones, thresholds, etc.)
            inference_fps: Target FPS for inference
            confidence_threshold: Minimum confidence for detections
        """
        consecutive_errors = 0
        max_consecutive_errors = 10

        # The session's configured inference_fps is now an upper bound, not a
        # promise: the budget hands out the achievable rate given how many
        # cameras are sharing the GPU. Interval is recomputed every iteration
        # so sessions starting or stopping re-pace the survivors immediately.
        self._budget.register(session_id)
        interval = self._budget.interval_for(model_id)

        logger.info(
            "Starting inference task",
            session_id=str(session_id),
            model_id=model_id,
            config=model_config,
            requested_fps=inference_fps,
            scheduled_fps=round(self._budget.fps_for(model_id), 2),
            active_sessions=self._budget.active_count,
        )

        while self._running and session_id in self._session_tasks:
            try:
                start_time = asyncio.get_event_loop().time()

                # Skip inference only when VAS has explicitly reported this
                # stream as paused/stopped/crashed. Unknown state proceeds —
                # snapshot fetch will fail loudly if VAS isn't producing.
                # We use device_id as the key because the VAS supervisor publishes
                # stream_id == room_id == device_id (the same UUID).
                if self.vas_stream_is_paused(str(device_id)):
                    logger.debug(
                        "Skipping inference — VAS stream paused",
                        stream_id=str(device_id),
                    )
                    await asyncio.sleep(interval)
                    continue

                # Skip if no VAS stream ID
                if not vas_stream_id:
                    logger.warning(
                        "No VAS stream ID for session",
                        session_id=str(session_id),
                    )
                    await asyncio.sleep(interval)
                    continue

                # Submit inference via runtime router. The semaphore caps how
                # many inferences are in flight across all sessions; the timing
                # around it feeds the budget so pacing tracks what the GPU is
                # actually delivering rather than a number we guessed.
                async with self._slots_for(model_id):
                    inference_started = asyncio.get_event_loop().time()
                    try:
                        result = await self._runtime_router.submit_inference(
                            model_id=model_id,
                            stream_id=UUID(vas_stream_id) if vas_stream_id else session_id,
                            device_id=device_id,
                            model_version=model_version,
                            timestamp=datetime.now(timezone.utc),
                            priority=5,
                            metadata={"session_id": str(session_id)},
                            config=self._request_config(model_id, device_id, model_config),
                        )
                    except Exception as e:
                        model_status_tracker.record_failure(device_id, model_id, str(e) or type(e).__name__)
                        raise
                    self._budget.record_latency(
                        model_id,
                        asyncio.get_event_loop().time() - inference_started,
                    )

                if result.get("status") == "success" and result.get("result"):
                    model_status_tracker.record_success(device_id, model_id)
                else:
                    model_status_tracker.record_failure(
                        device_id, model_id, str(result.get("error") or "no usable result")
                    )

                # Check for violations with debouncing
                if result.get("status") == "success" and result.get("result"):
                    # Frame was actually inferenced and we got a usable result —
                    # count it. (Failed/empty results don't count.)
                    await self._increment_session_counter(session_id, "frames_processed")

                    inference_result = result["result"]
                    violation_detected = inference_result.get("violation_detected", False)
                    confidence = inference_result.get("confidence", 0.0)

                    # Publish for browser overlays. Freshest-wins, one entry per
                    # device, so this is a fixed-size dict rather than a stream:
                    # nobody wants a detection from 10 seconds ago, and writing
                    # ~2/sec/camera to Postgres would be pure write
                    # amplification for data that is stale within 500ms.
                    self._latest_detections[device_id] = {
                        "device_id": str(device_id),
                        "model_id": model_id,
                        "model_version": result.get("model_version"),
                        "result": inference_result,
                        # Coordinate reference. Bounding boxes are only
                        # meaningful against the frame they were computed on,
                        # so the frame geometry travels with them.
                        "frame_width": result.get("frame_width"),
                        "frame_height": result.get("frame_height"),
                        "captured_at": asyncio.get_event_loop().time(),
                    }
                    # Count-only models: fold into the minute (no DB write here).
                    people_count_collector.observe(device_id, model_id, inference_result)

                    # Get or initialize session violation state
                    if session_id not in self._violation_state:
                        self._violation_state[session_id] = {
                            "was_in_violation": False,
                            "last_violation_time": None,
                            "active_zones": set(),
                        }
                    state = self._violation_state[session_id]

                    # Same per-model gate (and persistence) as the
                    # multi-model path, so a single-model session does not
                    # behave differently.
                    if self._qualifies_held(
                        state,
                        model_id,
                        violation_detected
                        and confidence >= self._violation_threshold(model_id, confidence_threshold),
                    ):
                        # Get the zone ID from detections
                        detections = inference_result.get("detections", [])
                        current_zones = {d.get("zone_id") for d in detections if d.get("in_zone")}

                        # Check if this is a NEW violation (wasn't in violation before, or new zone)
                        new_zones = current_zones - state["active_zones"]
                        now = datetime.now(timezone.utc)

                        should_create = False
                        if not state["was_in_violation"]:
                            # First time entering violation state
                            should_create = True
                            logger.info("New violation: person entered restricted zone",
                                       session_id=str(session_id), zones=list(current_zones))
                        elif new_zones:
                            # Person entered a new zone they weren't in before
                            should_create = True
                            logger.info("New violation: person entered additional zone",
                                       session_id=str(session_id), new_zones=list(new_zones))
                        elif state["last_violation_time"]:
                            # Check cooldown - only create new violation after cooldown period
                            elapsed = (now - state["last_violation_time"]).total_seconds()
                            if elapsed >= self._violation_cooldown_seconds:
                                # Cooldown expired, but person still in zone - don't create new violation
                                # This prevents flooding. Only create when they RE-ENTER after leaving.
                                pass

                        if should_create:
                            await self._create_violation(
                                session_id=session_id,
                                device_id=device_id,
                                model_id=model_id,
                                model_version=result.get("model_version", "1.0.0"),
                                inference_result=inference_result,
                                vas_stream_id=vas_stream_id,
                                frame_width=result.get("frame_width"),
                                frame_height=result.get("frame_height"),
                            )
                            state["last_violation_time"] = now

                        # Update state
                        state["was_in_violation"] = True
                        state["active_zones"] = current_zones
                    else:
                        # No violation - person left the zone
                        if state["was_in_violation"]:
                            logger.info("Violation cleared: person left restricted zone",
                                       session_id=str(session_id))
                        state["was_in_violation"] = False
                        state["active_zones"] = set()

                # Reset error counter on success
                consecutive_errors = 0

                # Re-derive the pace from the budget every iteration, so a
                # camera starting or stopping (or a model turning out slower
                # than assumed) immediately re-paces this session too.
                interval = self._budget.interval_for(model_id)

                # Sleep the remainder of the interval. When the GPU is
                # saturated, elapsed already exceeds interval and this is 0 —
                # the loop simply runs as fast as the GPU allows instead of
                # queueing work it cannot keep up with.
                elapsed = asyncio.get_event_loop().time() - start_time
                sleep_time = max(0, interval - elapsed)
                await asyncio.sleep(sleep_time)

            except asyncio.CancelledError:
                logger.info(
                    "Inference task cancelled",
                    session_id=str(session_id),
                )
                break

            except Exception as e:
                consecutive_errors += 1
                logger.error(
                    f"Inference error (attempt {consecutive_errors}): {e}",
                    session_id=str(session_id),
                    exc_info=True,
                )

                if consecutive_errors >= max_consecutive_errors:
                    logger.error(
                        "Max consecutive errors reached, stopping task",
                        session_id=str(session_id),
                    )
                    break

                # Exponential backoff on errors.
                #
                # This used to need a 5s floor: fetching a frame meant asking
                # VAS to create a snapshot, which opened a fresh RTSP
                # connection to the camera, and retrying quickly stacked
                # concurrent connections on a camera that was already
                # struggling — a self-sustaining cascade.
                #
                # Reading the frame tap has no such coupling. A miss means the
                # file isn't there or is stale, which costs one cheap HTTP GET
                # and touches neither the camera nor the live pipeline, so the
                # long floor is no longer warranted. A modest floor remains so
                # a genuinely dead stream isn't polled in a tight loop.
                backoff = min(max(1.0, interval * (2 ** consecutive_errors)), 15)
                await asyncio.sleep(backoff)

        # Natural exit (loop condition false, or the error threshold tripped).
        # Cancellation is handled in _stop_session_task, which unregisters
        # there because a cancelled task never reaches this line.
        self._budget.unregister(session_id)

        # Drop our own entry so _main_loop can revive this session.
        #
        # Without this, a task that tripped max_consecutive_errors was dead
        # permanently: the coroutine returned but its entry stayed in
        # _session_tasks, and _main_loop only starts tasks for sessions NOT in
        # that dict. A transient burst — VAS restarting, a camera blipping,
        # the frame tap not yet warm after a stream restart — therefore ended
        # inference for that camera until the whole service was restarted,
        # even though the session stayed LIVE and healthy.
        #
        # Removing the entry lets the next _main_loop pass (every 500ms) spawn
        # a fresh task, matching the auto-recovery the stream and producer
        # paths already have. This does not spin on a genuinely dead camera:
        # reaching the ceiling costs 10 attempts with 1s-doubling backoff
        # capped at 15s, so each retry cycle is ~100s rather than a hot loop.
        #
        # pop(..., None) because _stop_session_task may have removed it first.
        self._session_tasks.pop(session_id, None)
        self._session_devices.pop(session_id, None)
        self._latest_detections.pop(device_id, None)

    def _db(self):
        """A DB session whose rollback path actually runs on failure.

        The factory is an async generator with the right semantics already:

            try:     yield session; await session.commit()
            except:  await session.rollback(); raise
            finally: await session.close()

        but driving it by hand — ``db = await gen.__anext__()`` then advancing
        it again in a ``finally`` — never throws the exception INTO the
        generator, so that ``except`` branch was unreachable. A failed flush
        left the session needing rollback, the ``finally`` resumed the
        generator at ``await session.commit()``, and SQLAlchemy raised
        PendingRollbackError — which is what got logged, MASKING the real
        error behind "This Session's transaction has been rolled back".

        asynccontextmanager's __aexit__ calls athrow(), so the generator sees
        the exception, rolls back, and the original error propagates intact.
        """
        return asynccontextmanager(self._db_session_factory)()

    def get_latest_detection(self, device_id: UUID) -> Optional[Dict[str, Any]]:
        """Newest detection result for a device, or None if there isn't one.

        Returns a copy with ``age_ms`` filled in, so callers can decide for
        themselves whether a result is too old to draw rather than having that
        policy baked in here.
        """
        entry = self._latest_detections.get(device_id)
        if entry is None:
            return None

        age_ms = int(
            (asyncio.get_event_loop().time() - entry["captured_at"]) * 1000
        )
        payload = {k: v for k, v in entry.items() if k != "captured_at"}
        payload["age_ms"] = age_ms
        return payload

    def get_latest_detections(self, device_id: UUID) -> list[Dict[str, Any]]:
        """Newest result per model for a device (multi-model aware).

        A multi-model session returns one entry per model that has produced a
        result; a legacy session returns its single entry; none -> [].
        """
        now = asyncio.get_event_loop().time()
        entries = [
            entry
            for (dev, _model), entry in self._latest_model_detections.items()
            if dev == device_id
        ]
        if not entries and device_id in self._latest_detections:
            entries = [self._latest_detections[device_id]]
        out = []
        for entry in entries:
            payload = {k: v for k, v in entry.items() if k != "captured_at"}
            payload["age_ms"] = int((now - entry["captured_at"]) * 1000)
            out.append(payload)
        return sorted(out, key=lambda p: p["model_id"])

    # =========================================================================
    # Multi-model sessions
    # =========================================================================
    #
    # A session whose `models` column is set (even with one entry) runs
    # _multi_inference_task: per tick it reads the frame tap ONCE and runs only
    # the models that are due, each on its own interval (fps_override, else the
    # model's recommended_fps capped at TARGET_FPS, then the GPU budget).
    #
    # Sessions with models = NULL run _inference_task, unchanged. The only path
    # between the two is legacy -> multi, when a model is added to a legacy
    # session; a multi session stays multi (also at 1 model), and every change
    # to its list or entries bumps models_revision, which restarts its task
    # with the new configuration through the same handover.

    _MAX_TICK_ERRORS = 10
    _STOP_TIMEOUT = 10.0

    @staticmethod
    async def _sleep_unless_stopped(stop: asyncio.Event, seconds: float) -> None:
        if seconds <= 0 or stop.is_set():
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    @staticmethod
    def _entries(session: StreamSession) -> list[Dict[str, Any]]:
        return [dict(e) for e in (session.models or []) if e.get("model_id")]

    def _needs_handover(self, session: StreamSession) -> bool:
        meta = self._task_meta.get(session.id)
        if meta is None or meta["kind"] == "legacy":
            return True
        return meta["revision"] != session.models_revision

    def _log_fetch(self, device_id: UUID, seconds: float, models_due: int) -> None:
        """Log frame-fetch duration: a sample, plus every slow one.

        `fetch_seconds` has been measured on every tick since multi-model
        sessions shipped and then discarded straight into the budget, so
        its distribution has never been looked at. The 80 ms used to size
        BL-10 (a) is inferred from the achieved rate, not observed, and
        the change is not worth making on an inferred premise.

        Sampled at FETCH_LOG_SAMPLE because ticks run at ~16/s fleet-wide;
        slow fetches are always logged, because the tail is what would
        make fetch, rather than inference, the thing to fix.
        """
        slow = seconds >= SLOW_FETCH_SECONDS
        if not slow and random.random() >= FETCH_LOG_SAMPLE:
            return
        logger.info(
            "Frame fetch",
            device_id=str(device_id),
            fetch_ms=round(seconds * 1000, 1),
            models_due=models_due,
            slow=slow,
        )

    def _multi_interval(self, entry: Dict[str, Any]) -> float:
        """Seconds between ticks for one model on a multi-model camera.

        Floored at what a tick actually costs in wall time (one fetch plus
        one inference). Without the floor, excluding fetch from the GPU
        budget could hand back an interval shorter than the work it
        schedules: the loop would then be permanently late, fire every
        iteration immediately and spin without gaining throughput.

        The floor is applied unconditionally rather than only under the
        flag, because it is a property that should always have held. In
        practice it does not bind today — `desired_fps` caps at
        TARGET_FPS (2.0, a 0.5 s interval) and a tick costs ~0.145 s — so
        it changes nothing until something makes the budget generous.
        """
        from app.services.model_rates import desired_fps

        model_id = entry["model_id"]
        fps = self._budget.fps_for_consumer(model_id, desired_fps(entry, TARGET_FPS))
        return max(1.0 / fps, self._budget.min_tick_seconds(model_id))

    def _clear_model_detections(self, device_id: UUID, keep: Optional[set] = None) -> None:
        for key in [k for k in self._latest_model_detections if k[0] == device_id]:
            if keep is None or key[1] not in keep:
                del self._latest_model_detections[key]

    def _clear_model_violation_state(self, session_id: UUID, keep: Optional[set] = None) -> None:
        for key in [k for k in self._model_violation_state if k[0] == session_id]:
            if keep is None or key[1] not in keep:
                del self._model_violation_state[key]

    def _start_multi_task(self, session: StreamSession) -> None:
        entries = self._entries(session)
        stop = asyncio.Event()
        self._task_stop[session.id] = stop
        task = asyncio.create_task(
            self._multi_inference_task(
                session_id=session.id,
                device_id=session.device_id,
                vas_stream_id=session.vas_stream_id,
                entries=entries,
                confidence_threshold=session.confidence_threshold or 0.7,
                stop=stop,
            )
        )
        self._session_tasks[session.id] = task
        self._session_devices[session.id] = session.device_id
        self._task_meta[session.id] = {
            "kind": "multi",
            "revision": session.models_revision,
            "model_id": entries[0]["model_id"] if entries else session.model_id,
        }
        logger.info(
            "Started multi-model inference task",
            session_id=str(session.id),
            models=[e["model_id"] for e in entries],
            revision=session.models_revision,
        )

    async def _handover(self, session: StreamSession) -> None:
        """Swap a session's task for one matching its current models.

        Ordering guarantees:
          - no double run: the old task has fully exited (cleanup included)
            before the new one is created, and _main_loop skips the session
            meanwhile;
          - no duplicate violation: the old task is cancelled only when no
            violation write is in flight, and duplicate-suppression state is
            carried over per model;
          - no gap: the new task runs its first tick immediately, and the last
            detections are restored so overlays don't blink.
        """
        session_id = session.id
        device_id = session.device_id
        try:
            old_task = self._session_tasks.get(session_id)
            old_meta = self._task_meta.get(session_id) or {}
            saved_device = self._latest_detections.get(device_id)
            saved_models = {
                k: v for k, v in self._latest_model_detections.items() if k[0] == device_id
            }

            if old_task is not None and not old_task.done():
                stop = self._task_stop.get(session_id)
                if old_meta.get("kind") == "multi" and stop is not None:
                    # Cooperative: the old task finishes its current tick
                    # (inference, detections, violation writes) and exits.
                    stop.set()
                    finished, _ = await asyncio.wait({old_task}, timeout=self._STOP_TIMEOUT)
                    if not finished:  # safety net only; logged
                        logger.warning("Multi-model task did not stop in time; cancelling",
                                       session_id=str(session_id))
                        old_task.cancel()
                        await asyncio.wait({old_task})
                else:
                    # Legacy task (unmodified code, no stop hook): cancel at a
                    # safe point, never between a violation's commit and the
                    # duplicate-suppression update that follows it. No await
                    # between the check and cancel().
                    while self._violation_writes.get(session_id, 0) > 0:
                        await asyncio.sleep(0.005)
                    old_task.cancel()
                    await asyncio.wait({old_task})

            entries = self._entries(session)
            model_ids = {e["model_id"] for e in entries}

            # Carry duplicate-suppression state across the swap.
            if old_meta.get("kind") == "legacy":
                legacy_state = self._violation_state.get(session_id)
                legacy_model = old_meta.get("model_id")
                if legacy_state is not None and legacy_model in model_ids:
                    self._model_violation_state[(session_id, legacy_model)] = {
                        "was_in_violation": legacy_state["was_in_violation"],
                        "last_violation_time": legacy_state["last_violation_time"],
                        "active_zones": set(legacy_state["active_zones"]),
                    }
            self._clear_model_violation_state(session_id, keep=model_ids)

            if not self._running or not entries:
                return

            # Install the new task (synchronously: nothing can interleave).
            self._start_multi_task(session)

            # Restore detections the old task's cleanup dropped, for models
            # that are still running, so overlays carry on seamlessly.
            for key, value in saved_models.items():
                if key[1] in model_ids:
                    self._latest_model_detections.setdefault(key, value)
            if saved_device is not None and saved_device.get("model_id") in model_ids:
                if (device_id, saved_device["model_id"]) not in self._latest_model_detections:
                    self._latest_model_detections[(device_id, saved_device["model_id"])] = saved_device
            primary = entries[0]["model_id"]
            primary_entry = self._latest_model_detections.get((device_id, primary))
            if primary_entry is not None:
                self._latest_detections.setdefault(device_id, primary_entry)

            logger.info(
                "Handed over inference task",
                session_id=str(session_id),
                from_kind=old_meta.get("kind"),
                from_revision=old_meta.get("revision"),
                to_revision=session.models_revision,
                models=sorted(model_ids),
            )
        except Exception as e:  # pragma: no cover - logged, _main_loop retries
            logger.error(f"Inference task handover failed: {e}", session_id=str(session_id), exc_info=True)
        finally:
            self._handovers.discard(session_id)

    async def _run_model(
        self,
        session_id: UUID,
        device_id: UUID,
        vas_stream_id: str,
        entry: Dict[str, Any],
        frame: Any,
        fetch_seconds: float,
    ) -> Dict[str, Any]:
        """One model on the shared frame, under its runtime's concurrency budget."""
        clock = asyncio.get_event_loop().time
        async with self._slots_for(entry["model_id"]):
            started = clock()
            result = await self._runtime_router.submit_inference_with_frame(
                model_id=entry["model_id"],
                frame_data=frame,
                stream_id=UUID(vas_stream_id),
                device_id=device_id,
                model_version=entry.get("model_version"),
                timestamp=datetime.now(timezone.utc),
                priority=5,
                metadata={"session_id": str(session_id)},
                config=self._request_config(
                    entry["model_id"], device_id, entry.get("config")
                ),
            )
            # Same accounting as single-model sessions: the budget's latency
            # includes the frame fetch (see MAX_GPU_UTILIZATION).
            # BL-10 (a): the GPU budget should be charged for GPU time.
            # `fetch_seconds` is network I/O to VAS and occupies no GPU, so
            # including it made the budget throttle on a cost it was not
            # modelling. Behind a flag because it repaces every camera.
            #
            # Either way the fetch is recorded separately, so the scheduler
            # can still floor the interval at what a tick really costs.
            inference_seconds = clock() - started
            self._budget.record_latency(
                entry["model_id"],
                inference_seconds if BUDGET_EXCLUDE_FETCH
                else fetch_seconds + inference_seconds,
            )
        return result

    def _publish_model_result(
        self,
        device_id: UUID,
        model_id: str,
        is_primary: bool,
        result: Dict[str, Any],
    ) -> bool:
        """Make one model's result visible to /detections, immediately.

        Synchronous on purpose: no DB write or other await sits between a
        model's inference returning and its result being readable. Returns
        True for a usable result (it then counts towards frames_processed).
        """
        if not (result.get("status") == "success" and result.get("result")):
            return False
        entry = {
            "device_id": str(device_id),
            "model_id": model_id,
            "model_version": result.get("model_version"),
            "result": result["result"],
            "frame_width": result.get("frame_width"),
            "frame_height": result.get("frame_height"),
            "captured_at": asyncio.get_event_loop().time(),
        }
        self._latest_model_detections[(device_id, model_id)] = entry
        if is_primary:
            self._latest_detections[device_id] = entry
        # Count-only models: fold into the minute (no DB write here).
        people_count_collector.observe(device_id, model_id, result["result"])
        return True

    def _request_config(
        self, model_id: str, device_id: UUID, entry_config: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """The config sent to the runtime, with the camera name merged in.

        The store plugin is handed only ``(frame, config)`` — no request id,
        no stream id — so ``config`` is the only channel that can tell it
        which camera a frame came from, which its trial summaries need.

        Derived here rather than stored on the model entry. The picker
        writes ``config: null`` on every add, so a persisted label has to
        be re-applied by hand each time and goes stale when a camera is
        renamed; and ``models[0].config`` is mirrored into
        ``session.model_config``, which ``GET /devices`` returns, so
        persisting would change an API payload too.

        Store models only. Built-in models also receive ``config`` and
        ignore it, and there is no reason to change what they are sent.
        """
        if model_id not in enabled_store_models():
            return entry_config
        name = self._device_names.get(device_id)
        if not name:
            return entry_config  # unknown device: exactly today's behaviour
        merged = dict(entry_config or {})
        merged.setdefault("camera_name", name)  # an explicit value wins
        return merged

    def _violation_threshold(self, model_id: str, session_threshold: float) -> float:
        """The confidence a violation must reach before it is written.

        Store models carry their own threshold in the manifest rule that
        produced the violation, and the plugin has already applied it. The
        session-wide value (0.7 by default) was then applied on top, so the
        effective gate was max(manifest, session) and the manifest number
        did nothing unless it was higher — a model tuned to 0.4 could never
        record anything. Store models are therefore gated on their own
        manifest floor instead.

        Built-in models have no manifest and keep the session threshold, as
        does any store model whose manifest could not be read: falling back
        to the stricter of the two is the safe direction.
        """
        info = enabled_store_models().get(model_id)
        return info.min_confidence if info is not None else session_threshold

    def _persistence_seconds(self, model_id: str) -> float:
        """How long a result must keep qualifying before a violation opens.

        From the store manifest's ``persistence.min_seconds``; 0 for
        built-in models and for any store model without the block, which is
        the behaviour before persistence existed.
        """
        try:
            info = enabled_store_models().get(model_id)
        except Exception:  # noqa: BLE001 - never fail a violation over this lookup
            return 0.0
        return info.persistence_seconds if info is not None else 0.0

    def _qualifies_held(
        self, state: Dict[str, Any], model_id: str, qualifies: bool, now: Optional[float] = None
    ) -> bool:
        """Persistence gate, shared by both violation paths.

        ``qualifies`` is this result's own verdict (violation above the
        threshold). The gate passes once it has been true continuously for
        the model's persistence time; any non-qualifying result resets the
        clock. With a persistence time of 0 it returns ``qualifies``
        unchanged, so the rule logic around it is exactly as before.

        Time is the loop's monotonic clock when the result is processed:
        frames carry no capture time, and results are processed in order
        shortly after the frame is fetched.
        """
        if not qualifies:
            state["qualifying_since"] = None
            return False
        need = self._persistence_seconds(model_id)
        if need <= 0:
            return True
        now = time.monotonic() if now is None else now
        since = state.get("qualifying_since")
        if since is None:
            state["qualifying_since"] = since = now
        return now - since >= need

    async def _apply_violation_rules(
        self,
        session_id: UUID,
        device_id: UUID,
        vas_stream_id: str,
        model_id: str,
        result: Dict[str, Any],
        confidence_threshold: float,
        frame: Optional[Any] = None,
    ) -> None:
        """The single-model loop's violation rules, verbatim, with the state
        keyed by (session, model) instead of session.

        `frame` is the FrameData the models were just run on. It travels this
        far so the violation can be stored with the picture it was actually
        computed from, rather than a VAS snapshot taken afterwards — by which
        time the subject has usually moved and the box lands on empty scenery.
        """
        inference_result = result["result"]
        key = (session_id, model_id)
        state = self._model_violation_state.setdefault(
            key,
            {"was_in_violation": False, "last_violation_time": None, "active_zones": set()},
        )
        violation_detected = inference_result.get("violation_detected", False)
        confidence = inference_result.get("confidence", 0.0)
        threshold = self._violation_threshold(model_id, confidence_threshold)

        if self._qualifies_held(state, model_id, violation_detected and confidence >= threshold):
            detections = inference_result.get("detections", [])
            current_zones = {d.get("zone_id") for d in detections if d.get("in_zone")}
            new_zones = current_zones - state["active_zones"]
            if not state["was_in_violation"] or new_zones:
                await self._create_violation(
                    session_id=session_id,
                    device_id=device_id,
                    model_id=model_id,
                    model_version=result.get("model_version", "1.0.0"),
                    inference_result=inference_result,
                    vas_stream_id=vas_stream_id,
                    frame_width=result.get("frame_width"),
                    frame_height=result.get("frame_height"),
                    frame=frame,
                )
                state["last_violation_time"] = datetime.now(timezone.utc)
            state["was_in_violation"] = True
            state["active_zones"] = current_zones
        else:
            state["was_in_violation"] = False
            state["active_zones"] = set()

    async def _run_tick_models(
        self,
        session_id: UUID,
        device_id: UUID,
        vas_stream_id: str,
        due: list[Dict[str, Any]],
        primary: Optional[str],
        frame: Any,
        fetch_seconds: float,
        confidence_threshold: float,
    ) -> list[Any]:
        """Run the tick's due models on the shared frame, fastest first.

        Inferences run one after another in order of measured latency, so a
        fast model's GPU work never shares the device with a slow model's.
        Sent together, they finish together: live, fall took 87 ms alone but
        ~350 ms when sent alongside PPE. Each result is published the moment
        its own inference returns; its violation rules then run in the
        background while the next model infers.

        Returns one outcome per entry of ``due`` (same order): True/False for
        published / not usable, or the exception the inference raised.
        """
        order = sorted(range(len(due)), key=lambda i: self._budget.latency_for(due[i]["model_id"]))
        outcomes: list[Any] = [None] * len(due)
        rule_tasks: list[tuple[str, asyncio.Task]] = []
        for i in order:
            entry = due[i]
            model_id = entry["model_id"]
            try:
                result = await self._run_model(
                    session_id, device_id, vas_stream_id, entry, frame, fetch_seconds
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                outcomes[i] = e
                model_status_tracker.record_failure(device_id, model_id, str(e) or type(e).__name__)
                continue
            published = self._publish_model_result(device_id, model_id, model_id == primary, result)
            outcomes[i] = published
            if published:
                model_status_tracker.record_success(device_id, model_id)
            else:
                model_status_tracker.record_failure(device_id, model_id, str(result.get("error") or "no usable result"))
            if published:
                rule_tasks.append((
                    model_id,
                    asyncio.create_task(
                        self._apply_violation_rules(
                            session_id, device_id, vas_stream_id, model_id, result,
                            confidence_threshold, frame
                        )
                    ),
                ))
        # The tick ends only when every model's rules are done, so the next
        # tick never overlaps a violation write of this one.
        for model_id, task in rule_tasks:
            try:
                await task
            except asyncio.CancelledError:
                raise
            except Exception as e:  # the result is already published; log, don't back off
                logger.error(f"Result processing failed: {e}", session_id=str(session_id), model_id=model_id)
        return outcomes


    def _slots_for(self, model_id: str) -> asyncio.Semaphore:
        """The concurrency budget that governs this model.

        Uploaded (store) models run in the model-store runtime, built-in
        ones in the unified runtime. They are separate processes with
        separate capacity, so one must not be able to starve the other.

        Membership comes from the store's own installed manifests
        (`enabled_store_models`, cached for 30s), which is the same source
        /models/status uses to mark entries `source: "store"` — rather than
        a naming convention, which would silently misroute the first
        uploaded model whose id happened to look built-in.

        A store that is unreadable yields {}, so every model falls back to
        the built-in budget: the conservative direction.
        """
        try:
            if model_id in enabled_store_models():
                return self._store_gpu_slots
        except Exception:  # noqa: BLE001 - never fail an inference over routing
            logger.debug("Store model lookup failed; using built-in budget",
                         model_id=model_id)
        return self._gpu_slots

    async def _add_session_counter(self, session_id: UUID, column_name: str, amount: int) -> None:
        """Atomic +amount on a stream_sessions counter.

        One WRITE per tick, but the amount added is the number of models
        that published on that tick — so on a 3-model session
        frames_processed advances by up to 3 per tick, and the column
        counts model publications, not ticks. Dividing it by uptime gives
        inferences/second, directly comparable with
        inference_fps x len(models); divide again by the model count for
        ticks/second.

        (An earlier version of this docstring claimed the column counted
        ticks. It does not, and reading it that way overstates the tick
        rate by the number of models.)

        Failures are swallowed, like _increment_session_counter.
        """
        if amount <= 0:
            return
        column = getattr(StreamSession, column_name)
        try:
            async with self._db() as db:
                await db.execute(
                    update(StreamSession)
                    .where(StreamSession.id == session_id)
                    .values({column_name: column + amount})
                )
                await db.commit()
        except Exception as e:
            logger.debug(
                "Failed to add to stream_session counter",
                session_id=str(session_id),
                column_name=column_name,
                error=str(e),
            )

    async def _multi_inference_task(
        self,
        session_id: UUID,
        device_id: UUID,
        vas_stream_id: Optional[str],
        entries: list[Dict[str, Any]],
        confidence_threshold: float,
        stop: Optional[asyncio.Event] = None,
    ) -> None:
        """Run several models on one camera, one frame-tap read per tick.

        Tick grid: the tick period is the fastest model's interval. A model
        runs on a tick when it is due within half a tick, then its next due
        time advances by its own interval (an accumulator, so its average rate
        stays exact). Every run therefore lands on the fastest model's tick:
        while the fastest model is running there are no solo frame reads for
        slower models. Within a tick, models infer fastest-first, one at a
        time (see _run_tick_models).
        """
        stop = stop or asyncio.Event()
        me = asyncio.current_task()
        clock = asyncio.get_event_loop().time
        model_ids = [e["model_id"] for e in entries]
        primary = model_ids[0] if model_ids else None
        consumers = [(session_id, m) for m in model_ids]
        for consumer in consumers:
            self._budget.register(consumer)
        logger.info(
            "Multi-model task registered with GPU budget",
            session_id=str(session_id),
            models=model_ids,
            budget_consumers=self._budget.active_count,
        )
        next_due = {m: clock() for m in model_ids}
        next_tick = clock()
        model_errors = {m: 0 for m in model_ids}
        tick_errors = 0

        try:
            while (
                entries
                and self._running
                and not stop.is_set()
                and self._session_tasks.get(session_id) is me
            ):
                now = clock()
                if now < next_tick:
                    await self._sleep_unless_stopped(stop, next_tick - now)
                    continue

                intervals = {e["model_id"]: self._multi_interval(e) for e in entries}
                base = min(intervals.values())
                next_tick = now + base
                due = [e for e in entries if next_due[e["model_id"]] - now <= base / 2]
                if not due:
                    continue

                if self.vas_stream_is_paused(str(device_id)) or not vas_stream_id:
                    if not vas_stream_id:
                        logger.warning("No VAS stream ID for session", session_id=str(session_id))
                    for e in due:
                        next_due[e["model_id"]] = now + intervals[e["model_id"]]
                    continue

                # One frame-tap read for every model due on this tick.
                try:
                    fetch_started = clock()
                    frame = await self._runtime_router.fetch_frame(
                        stream_id=UUID(vas_stream_id), device_id=device_id
                    )
                    fetch_seconds = clock() - fetch_started
                    # The scheduler needs this even when the GPU budget
                    # does not (see BUDGET_EXCLUDE_FETCH): a tick costs a
                    # fetch in wall time regardless of what the GPU does.
                    self._budget.record_fetch(fetch_seconds)
                    self._log_fetch(device_id, fetch_seconds, len(due))
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    tick_errors += 1
                    logger.error(
                        f"Frame fetch failed (attempt {tick_errors}): {e}",
                        session_id=str(session_id),
                    )
                    if tick_errors >= self._MAX_TICK_ERRORS:
                        logger.error("Max consecutive errors reached, stopping task", session_id=str(session_id))
                        break
                    backoff = min(max(1.0, base * (2 ** tick_errors)), 15)
                    next_tick = now + backoff
                    for e in due:
                        next_due[e["model_id"]] = now + backoff
                    continue
                tick_errors = 0

                outcomes = await self._run_tick_models(
                    session_id, device_id, vas_stream_id, due, primary,
                    frame, fetch_seconds, confidence_threshold,
                )
                published = 0
                for e, outcome in zip(due, outcomes, strict=True):
                    m = e["model_id"]
                    if isinstance(outcome, BaseException):
                        if isinstance(outcome, asyncio.CancelledError):
                            raise outcome
                        model_errors[m] += 1
                        logger.error(
                            f"Inference error (attempt {model_errors[m]}): {outcome}",
                            session_id=str(session_id),
                            model_id=m,
                        )
                        # Back off this model only; the others keep running.
                        next_due[m] = now + min(max(1.0, intervals[m] * (2 ** model_errors[m])), 15)
                        continue
                    model_errors[m] = 0
                    advanced = next_due[m] + intervals[m]
                    # Accumulate (exact average rate), but never queue catch-up
                    # runs after a pause or a backoff.
                    next_due[m] = advanced if advanced > now else now + intervals[m]
                    published += int(bool(outcome))

                # One counter write per tick, after every result is published.
                await self._add_session_counter(session_id, "frames_processed", published)
        finally:
            for consumer in consumers:
                self._budget.unregister(consumer)
            # Only clean up if this task is still the session's task; a
            # handover installs the replacement only after this has run.
            if self._task_stop.get(session_id) is stop:
                self._task_stop.pop(session_id, None)
            if self._session_tasks.get(session_id) is me:
                self._session_tasks.pop(session_id, None)
                self._task_meta.pop(session_id, None)
                self._session_devices.pop(session_id, None)
                self._latest_detections.pop(device_id, None)
                self._clear_model_detections(device_id)

    async def _increment_session_counter(
        self,
        session_id: UUID,
        column_name: str,
    ) -> None:
        """Atomic +1 on a stream_sessions counter column.

        Uses ``UPDATE ... SET col = col + 1`` so concurrent ticks on the
        same session can't lose updates. Failures are logged at debug
        level and swallowed — counters are a monitoring signal, never a
        reason to break the inference loop.

        Args:
            session_id: stream_sessions.id to increment.
            column_name: one of "frames_processed" / "events_count" /
                "violations_count". The column attribute is resolved on
                StreamSession so a typo fails fast in tests.
        """
        try:
            column = getattr(StreamSession, column_name)
        except AttributeError:
            logger.warning(
                "Unknown stream_session counter column",
                column_name=column_name,
            )
            return

        try:
            async with self._db() as db:
                await db.execute(
                    update(StreamSession)
                    .where(StreamSession.id == session_id)
                    .values({column_name: column + 1})
                )
                await db.commit()
        except Exception as e:
            # Counter is observational; never break the inference loop for it.
            logger.debug(
                "Failed to increment stream_session counter",
                session_id=str(session_id),
                column_name=column_name,
                error=str(e),
            )

    async def _create_violation(
        self,
        session_id: UUID,
        device_id: UUID,
        model_id: str,
        model_version: str,
        inference_result: Dict[str, Any],
        vas_stream_id: Optional[str] = None,
        frame_width: Optional[int] = None,
        frame_height: Optional[int] = None,
        frame: Optional[Any] = None,
    ) -> None:
        """
        Create a violation record from inference result with evidence capture.

        Args:
            session_id: Stream session UUID
            device_id: Device UUID
            model_id: AI model that detected violation
            model_version: Model version
            inference_result: Full inference result
            vas_stream_id: VAS stream ID for snapshot capture
            frame_width: Width of the inferenced frame (for overlay mapping)
            frame_height: Height of the inferenced frame (for overlay mapping)
        """
        # Marks "a violation write is in progress" for this session; a
        # multi-model handover waits for it to drop to 0 before cancelling the
        # old task (see _handover). No effect on what gets written.
        self._violation_writes[session_id] = self._violation_writes.get(session_id, 0) + 1
        try:
            await self._create_violation_unguarded(
                session_id=session_id,
                device_id=device_id,
                model_id=model_id,
                model_version=model_version,
                inference_result=inference_result,
                vas_stream_id=vas_stream_id,
                frame=frame,
                frame_width=frame_width,
                frame_height=frame_height,
            )
        finally:
            remaining = self._violation_writes.get(session_id, 1) - 1
            if remaining > 0:
                self._violation_writes[session_id] = remaining
            else:
                self._violation_writes.pop(session_id, None)

    async def _create_violation_unguarded(
        self,
        session_id: UUID,
        device_id: UUID,
        model_id: str,
        model_version: str,
        inference_result: Dict[str, Any],
        vas_stream_id: Optional[str] = None,
        frame_width: Optional[int] = None,
        frame_height: Optional[int] = None,
        frame: Optional[Any] = None,
    ) -> None:
        """Body of _create_violation (unchanged); call _create_violation instead."""
        try:
            async with self._db() as db:
                # Get device name
                stmt = select(Device).where(Device.id == device_id)
                result = await db.execute(stmt)
                device = result.scalar_one_or_none()
                camera_name = device.name if device else "Unknown"

                # Extract detection details.
                #
                # `or model_id` rather than a dict default: models emit an
                # explicit "violation_type": None (fall_detection does), which
                # .get(key, default) would pass straight through as None.
                raw_violation_type = inference_result.get("violation_type") or model_id
                violation_enum, violation_detail = resolve_violation_type(raw_violation_type)

                if not is_known_violation_type(raw_violation_type):
                    # Loud, because this is how the next unmapped model value
                    # announces itself. It no longer costs us the row — the
                    # violation is stored under a generic type with the raw
                    # string in type_detail — but it does need a human to add
                    # it to VIOLATION_TYPE_MAP.
                    logger.warning(
                        "Unmapped violation_type from model — stored under fallback type. "
                        "Add it to VIOLATION_TYPE_MAP.",
                        raw_violation_type=raw_violation_type,
                        model_id=model_id,
                        fallback_type=violation_enum.value,
                        device_id=str(device_id),
                    )

                # Keep the model's own string for labelling and evidence, so
                # the specific value survives in bounding_boxes[].label too.
                violation_type = raw_violation_type
                confidence = inference_result.get("confidence", 0.0)
                detections = inference_result.get("detections", [])

                # Extract bounding boxes from detections.
                #
                # Stored as {x, y, width, height, label, confidence} plus the
                # dimensions of the frame they were computed against — the
                # shape the violation detail overlay renders. The snapshot
                # image is left untouched (clean raw frame for training).
                bounding_boxes = []
                for det in detections:
                    if det.get("in_zone", False) or det.get("bbox"):
                        box = _normalize_bbox(det.get("bbox"))
                        if box is None:
                            continue
                        box.update({
                            "confidence": det.get("confidence", 0.0),
                            "label": det.get("zone_id") or violation_type,
                        })
                        if frame_width and frame_height:
                            box["frame_width"] = frame_width
                            box["frame_height"] = frame_height
                        bounding_boxes.append(box)

                # Create violation
                violation = Violation(
                    device_id=device_id,
                    stream_session_id=session_id,
                    type=violation_enum,
                    type_detail=violation_detail,
                    severity=resolve_severity(
                        reported=inference_result.get("severity"),
                        type_=violation_enum,
                        type_detail=violation_detail,
                        model_id=model_id,
                        store_models=enabled_store_models(),
                    ),
                    status=ViolationStatus.OPEN,  # New violations start as OPEN
                    confidence=confidence,
                    timestamp=datetime.now(timezone.utc),
                    camera_name=camera_name,
                    model_id=model_id,
                    model_version=model_version,
                    bounding_boxes=bounding_boxes,
                )
                # Where the camera is now (VAS placement), stored so the
                # violation stays with this manway if the camera moves.
                from app.services.violation_location import stamp_location
                await stamp_location(violation, device, violation.timestamp)

                db.add(violation)
                await db.commit()
                await db.refresh(violation)

                logger.info(
                    "Created violation",
                    violation_id=str(violation.id),
                    type=violation_type,
                    confidence=confidence,
                    device_id=str(device_id),
                    model_id=model_id,
                )

                # Bump the session's running total. Best-effort —
                # see _increment_session_counter for failure semantics.
                await self._increment_session_counter(session_id, "violations_count")

                # The frame the model actually saw. Written after the
                # commit and off the event loop: a failure here must cost a
                # picture, never the violation.
                if frame is not None:
                    await self._save_inferred_frame(db, violation.id, frame)

                # Capture snapshot evidence asynchronously
                if vas_stream_id:
                    asyncio.create_task(
                        self._capture_violation_evidence(
                            violation_id=violation.id,
                            vas_stream_id=vas_stream_id,
                            violation_type=violation_type,
                            camera_name=camera_name,
                        )
                    )

        except Exception as e:
            logger.error(
                f"Failed to create violation: {e}",
                session_id=str(session_id),
                exc_info=True,
            )

    async def _save_inferred_frame(self, db, violation_id: UUID, frame: Any) -> None:
        """Store the exact JPEG the model was given, as FRAME evidence.

        A SNAPSHOT is a second capture taken after the violation is written,
        so the subject has usually moved and the stored boxes land on empty
        scenery. These are the bytes the boxes were computed from, and
        `bounding_boxes` already carries their geometry, so an overlay is
        exact rather than approximate.

        `base64_data` decodes to byte-identical JPEG — no re-encode, no
        second fetch. The write goes to a worker thread so a slow disk cannot
        stall the inference loop, and every failure is swallowed: the
        violation is already committed and must not be undone by a picture.
        """
        if not self._settings.evidence_frame_enabled:
            return
        try:
            payload = await asyncio.to_thread(base64.b64decode, frame.base64_data)
            now = datetime.now(timezone.utc)
            rel = f"{now:%Y/%m/%d}/{violation_id}.jpg"
            target = Path(self._settings.evidence_frame_dir) / rel

            def _write() -> int:
                target.parent.mkdir(parents=True, exist_ok=True)
                # Write-then-rename: a reader never sees a half-written file.
                tmp = target.with_suffix(".jpg.part")
                tmp.write_bytes(payload)
                tmp.replace(target)
                return len(payload)

            size = await asyncio.to_thread(_write)
            db.add(
                Evidence(
                    violation_id=violation_id,
                    evidence_type=EvidenceType.FRAME,
                    status=EvidenceStatus.READY,
                    file_path=rel,
                    requested_at=now,
                    ready_at=now,
                )
            )
            await db.commit()
            logger.info(
                "Saved inferred frame",
                violation_id=str(violation_id), path=rel, bytes=size,
            )
        except Exception as e:
            logger.warning(
                f"Could not save inferred frame: {e}",
                violation_id=str(violation_id),
            )

    def _clip_allowed(self, camera_name: str) -> bool:
        """Per-camera cooldown on clip requests.

        A busy camera can fire violations seconds apart and every clip costs
        VAS real encoding work. Within the cooldown the violation is still
        written and still links to that camera's most recent clip; only the
        duplicate request is skipped.
        """
        cooldown = self._settings.evidence_bookmark_cooldown_seconds
        if cooldown <= 0:
            return True
        now = datetime.now(timezone.utc)
        last = self._last_clip_at.get(camera_name)
        if last and (now - last).total_seconds() < cooldown:
            return False
        self._last_clip_at[camera_name] = now
        return True

    async def _capture_violation_evidence(
        self,
        violation_id: UUID,
        vas_stream_id: str,
        violation_type: str,
        camera_name: str = "",
    ) -> None:
        """
        Capture snapshot evidence for a violation asynchronously.

        Args:
            violation_id: Violation UUID to attach evidence to
            vas_stream_id: VAS stream ID to capture from
            violation_type: Type of violation for labeling
            camera_name: Camera, for the per-camera clip cooldown
        """
        from app.integrations.vas.models import SnapshotCreateRequest

        try:
            # Create snapshot via VAS
            snapshot_request = SnapshotCreateRequest(
                created_by=f"ruth-ai-{violation_type}",
                metadata={"violation_type": violation_type},
            )
            snapshot = await self._vas_client.create_snapshot(
                stream_id=vas_stream_id,
                request=snapshot_request,
            )

            if not snapshot:
                logger.warning(
                    "Failed to create snapshot for violation evidence",
                    violation_id=str(violation_id),
                )
                return

            async with self._db() as db:
                evidence = Evidence(
                    violation_id=violation_id,
                    evidence_type=EvidenceType.SNAPSHOT,
                    status=EvidenceStatus.READY,
                    vas_snapshot_id=snapshot.id,
                    requested_at=datetime.now(timezone.utc),
                    ready_at=datetime.now(timezone.utc),
                )

                db.add(evidence)
                await db.commit()

                logger.info(
                    "Captured violation evidence",
                    violation_id=str(violation_id),
                    snapshot_id=snapshot.id,
                )

            await self._capture_violation_clip(
                violation_id=violation_id,
                vas_stream_id=vas_stream_id,
                violation_type=violation_type,
                camera_name=camera_name,
            )

        except Exception as e:
            logger.error(
                f"Failed to capture violation evidence: {e}",
                violation_id=str(violation_id),
                exc_info=True,
            )

    async def _capture_violation_clip(
        self,
        violation_id: UUID,
        vas_stream_id: str,
        violation_type: str,
        camera_name: str,
    ) -> None:
        """Ask VAS for a short clip centred on the violation.

        5 s either side: the clip has to start *before* the detection or the
        subject has already left frame, which is the whole point of having
        video rather than a still. VAS builds the window itself from
        `center_timestamp` and `before_seconds`.

        Rate-limited per camera. Never raises: a missing clip is a missing
        clip, not a lost violation.
        """
        from app.integrations.vas.models import BookmarkCreateRequest

        if not self._clip_allowed(camera_name or vas_stream_id):
            logger.debug(
                "Clip skipped, camera within cooldown",
                violation_id=str(violation_id), camera_name=camera_name,
            )
            return
        try:
            async with self._db() as db:
                violation = await db.get(Violation, violation_id)
                if violation is None:
                    return
                now = datetime.now(timezone.utc)
                evidence = Evidence(
                    violation_id=violation_id,
                    evidence_type=EvidenceType.BOOKMARK,
                    status=EvidenceStatus.PENDING,
                    bookmark_duration_seconds=10,
                    requested_at=now,
                )
                db.add(evidence)
                await db.commit()
                await db.refresh(evidence)

                try:
                    bookmark = await self._vas_client.create_bookmark(
                        vas_stream_id,
                        BookmarkCreateRequest(
                            # historical, not live. For source="live" VAS
                            # overwrites center_timestamp with utcnow() and
                            # then picks the most recent segments by mtime —
                            # it never reads the timestamps at all. The clip
                            # landed near the violation only because the
                            # request follows it by a second or so, and the
                            # stored 5s-either-side window described a cut
                            # that had not happened. historical honours the
                            # timestamps, so the clip is actually centred on
                            # the violation.
                            source="historical",
                            label=f"Violation: {violation_type}",
                            event_type=violation.type.value,
                            confidence=violation.confidence,
                            before_seconds=5,
                            after_seconds=5,
                            center_timestamp=violation.timestamp,
                            created_by=f"ruth-ai-{violation_type}",
                            metadata={
                                "violation_id": str(violation_id),
                                "device_id": str(violation.device_id),
                            },
                        ),
                    )
                except Exception as e:
                    # The row is already committed as PENDING, and PENDING is
                    # what the UI renders as "Preparing video..." — so a
                    # failure here must be recorded, or the spinner runs for
                    # ever on a clip that is never coming.
                    evidence.status = EvidenceStatus.FAILED
                    evidence.error_message = str(e)[:1000]
                    await db.commit()
                    raise

                if bookmark is None:
                    evidence.status = EvidenceStatus.FAILED
                    evidence.error_message = "VAS returned no bookmark"
                else:
                    evidence.vas_bookmark_id = bookmark.id
                    evidence.status = EvidenceStatus.PROCESSING
                await db.commit()
                logger.info(
                    "Requested violation clip",
                    violation_id=str(violation_id),
                    vas_bookmark_id=getattr(bookmark, "id", None),
                )
        except Exception as e:
            logger.warning(
                f"Could not request violation clip: {e}",
                violation_id=str(violation_id),
            )


# Global instance (initialized in main.py startup)
_inference_loop: Optional[InferenceLoopService] = None


def get_inference_loop() -> Optional[InferenceLoopService]:
    """Get the global inference loop instance."""
    return _inference_loop


def set_inference_loop(loop: InferenceLoopService) -> None:
    """Set the global inference loop instance."""
    global _inference_loop
    _inference_loop = loop
