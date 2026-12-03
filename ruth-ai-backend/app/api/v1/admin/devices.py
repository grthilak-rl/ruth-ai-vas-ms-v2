"""Admin camera removal: delete, or retire when VAS refuses (protected).

VAS owns cameras and their footage. Ruth only writes through:

  DELETE /api/v1/admin/devices/{id}         -> VAS DELETE. 409 has_footage
                                               is passed on (with
                                               can_retire) so the UI can
                                               offer "Retire instead".
  POST   /api/v1/admin/devices/{id}/retire  -> VAS retire, then mirror.

Ruth never deletes its own device row: violations, events and stream
sessions reference it. After a VAS delete the row is marked retired too, so
it drops out of every list exactly like a retired camera.
"""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, HTTPException, status

from app.core.admin_auth import AdminUser
from app.core.cache import DEVICES_LIST_CACHE_KEYS, cache_delete
from app.core.logging import get_logger
from app.deps import DBSession, DeviceServiceDep, VASClientDep
from app.integrations.vas import (
    VASConflictError,
    VASError,
    VASNotFoundError,
    VASValidationError,
)
from app.models import Device
from app.services.exceptions import DeviceNotFoundError

logger = get_logger(__name__)

router = APIRouter(prefix="/devices", tags=["Admin"])


async def _device_or_404(device_service, device_id: UUID) -> Device:
    try:
        return await device_service.get_device_by_id(device_id)
    except DeviceNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "device_not_found", "message": str(e)},
        ) from e


def _vas_unavailable(e: VASError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail={"error": "vas_error", "message": f"VAS refused the request: {e.message}"},
    )


async def _mark_retired(db, device: Device, retired_at: datetime | None) -> None:
    from app.services.project_lifecycle import close_device_memberships

    at = retired_at or datetime.now(timezone.utc)
    if device.retired_at is None:
        # Leaves its projects now; analytics keep the time it was in.
        await close_device_memberships(db, device.id, at)
    device.retired_at = at
    device.enabled = False
    device.is_active = False


@router.delete(
    "/{device_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a camera",
    description=(
        "Deletes the camera in VAS. Refused with 409 has_footage (can_retire: "
        "true) while it still has recordings, bookmarks or snapshots; retire "
        "it instead. 409 stream_active while it is streaming."
    ),
)
async def delete_device(
    device_id: UUID,
    admin: AdminUser,
    db: DBSession,
    device_service: DeviceServiceDep,
    vas_client: VASClientDep,
) -> None:
    device = await _device_or_404(device_service, device_id)
    try:
        await vas_client.delete_device(device.vas_device_id)
    except VASNotFoundError:
        pass  # already gone from VAS: just hide Ruth's mirror below
    except VASConflictError as e:
        detail = {"error": e.error_code or "conflict", "message": e.message}
        if e.error_code == "has_footage":
            detail["can_retire"] = True
            detail["footage"] = e.details.get("footage")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from e
    except VASValidationError as e:
        # VAS answers 400 while the stream is running.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": "stream_active", "message": e.message},
        ) from e
    except VASError as e:
        raise _vas_unavailable(e) from e

    await _mark_retired(db, device, None)
    await cache_delete(*DEVICES_LIST_CACHE_KEYS)
    logger.info(
        "Camera deleted in VAS",
        device_id=str(device_id),
        vas_device_id=device.vas_device_id,
        admin=admin.username,
    )


@router.post(
    "/{device_id}/retire",
    summary="Retire a camera",
    description=(
        "Retires the camera in VAS: it stops, is disabled and hidden from "
        "camera lists; its footage and history are kept and its name and RTSP "
        "URL become free for a new camera. Idempotent."
    ),
)
async def retire_device(
    device_id: UUID,
    admin: AdminUser,
    db: DBSession,
    device_service: DeviceServiceDep,
    vas_client: VASClientDep,
) -> dict:
    device = await _device_or_404(device_service, device_id)
    try:
        vas_device = await vas_client.retire_device(device.vas_device_id)
    except VASNotFoundError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "device_not_found", "message": "Camera not found in VAS"},
        ) from e
    except VASError as e:
        raise _vas_unavailable(e) from e

    await _mark_retired(db, device, vas_device.retired_at)
    await cache_delete(*DEVICES_LIST_CACHE_KEYS)
    logger.info(
        "Camera retired in VAS",
        device_id=str(device_id),
        vas_device_id=device.vas_device_id,
        admin=admin.username,
    )
    return {"id": str(device.id), "retired_at": device.retired_at.isoformat()}
