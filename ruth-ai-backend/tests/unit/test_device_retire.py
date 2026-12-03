"""Retired cameras: admin delete/retire write-through, sync mirror, list filters."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api.v1.admin import devices as admin_devices
from app.integrations.vas import VASConflictError, VASNotFoundError, VASValidationError
from app.integrations.vas.client import VASClient

ADMIN = SimpleNamespace(username="admin", role="admin", expires_at=None)
RETIRED_AT = datetime(2026, 12, 3, 16, 50, tzinfo=timezone.utc)
DB = SimpleNamespace(execute=AsyncMock())  # receives the membership-close UPDATE


def _deps():
    dev = SimpleNamespace(
        id=uuid4(), vas_device_id="vas-1", enabled=True, is_active=True, retired_at=None
    )
    service = SimpleNamespace(get_device_by_id=AsyncMock(return_value=dev))
    vas = SimpleNamespace(delete_device=AsyncMock(), retire_device=AsyncMock())
    return dev, service, vas


def _footage_409():
    return VASConflictError(
        "Device HPCL-1 still has footage ... Retire it instead",
        error_code="has_footage",
        details={"error": "has_footage", "footage": {"recordings": 12}},
    )


# --- admin endpoints --------------------------------------------------------


async def test_delete_ok_hides_ruth_mirror():
    dev, service, vas = _deps()
    with patch.object(admin_devices, "cache_delete", AsyncMock()) as cache:
        await admin_devices.delete_device(dev.id, ADMIN, DB, service, vas)
    vas.delete_device.assert_awaited_once_with("vas-1")
    assert dev.retired_at is not None and dev.enabled is False and dev.is_active is False
    cache.assert_awaited_once()


async def test_delete_with_footage_is_409_can_retire_and_changes_nothing():
    dev, service, vas = _deps()
    vas.delete_device.side_effect = _footage_409()
    with patch.object(admin_devices, "cache_delete", AsyncMock()):
        with pytest.raises(HTTPException) as e:
            await admin_devices.delete_device(dev.id, ADMIN, DB, service, vas)
    assert e.value.status_code == 409
    assert e.value.detail["error"] == "has_footage"
    assert e.value.detail["can_retire"] is True
    assert e.value.detail["footage"] == {"recordings": 12}
    assert dev.retired_at is None and dev.enabled is True


async def test_delete_while_streaming_is_409_stream_active():
    dev, service, vas = _deps()
    vas.delete_device.side_effect = VASValidationError("Cannot delete device while stream is active")
    with patch.object(admin_devices, "cache_delete", AsyncMock()):
        with pytest.raises(HTTPException) as e:
            await admin_devices.delete_device(dev.id, ADMIN, DB, service, vas)
    assert e.value.status_code == 409 and e.value.detail["error"] == "stream_active"
    assert "can_retire" not in e.value.detail


async def test_delete_already_gone_in_vas_still_hides_mirror():
    dev, service, vas = _deps()
    vas.delete_device.side_effect = VASNotFoundError(resource_type="Resource")
    with patch.object(admin_devices, "cache_delete", AsyncMock()):
        await admin_devices.delete_device(dev.id, ADMIN, DB, service, vas)
    assert dev.retired_at is not None


async def test_retire_and_delete_end_project_memberships():
    for call in ("retire", "delete"):
        dev, service, vas = _deps()
        vas.retire_device.return_value = SimpleNamespace(retired_at=RETIRED_AT)
        with patch.object(admin_devices, "cache_delete", AsyncMock()), \
             patch("app.services.project_lifecycle.close_device_memberships", AsyncMock()) as close:
            fn = admin_devices.retire_device if call == "retire" else admin_devices.delete_device
            await fn(dev.id, ADMIN, DB, service, vas)
        close.assert_awaited_once()
        assert close.await_args.args[1] == dev.id


async def test_sync_ends_memberships_only_when_newly_retired():
    from app.integrations.vas.models import Device as VASDevice

    for before, expect in ((None, 1), (RETIRED_AT, 0)):
        existing = SimpleNamespace(id=uuid4(), retired_at=before)
        svc, _ = _service_with_capture(result=existing)
        with patch("app.services.project_lifecycle.close_device_memberships", AsyncMock()) as close:
            await svc._sync_single_device(VASDevice(id="v", name="X", enabled=False, retired_at=RETIRED_AT))
        assert close.await_count == expect


async def test_retire_mirrors_vas_timestamp():
    dev, service, vas = _deps()
    vas.retire_device.return_value = SimpleNamespace(retired_at=RETIRED_AT)
    with patch.object(admin_devices, "cache_delete", AsyncMock()):
        resp = await admin_devices.retire_device(dev.id, ADMIN, DB, service, vas)
    vas.retire_device.assert_awaited_once_with("vas-1")
    assert dev.retired_at == RETIRED_AT and dev.enabled is False
    assert resp["retired_at"] == RETIRED_AT.isoformat()


def test_admin_routes_are_behind_require_admin():
    # Same check as test_admin_auth: `security` present <=> require_admin.
    from app.main import create_application

    paths = create_application().openapi()["paths"]
    assert paths["/api/v1/admin/devices/{device_id}"]["delete"].get("security")
    assert paths["/api/v1/admin/devices/{device_id}/retire"]["post"].get("security")


# --- VAS client -------------------------------------------------------------


def test_unwrap_vas_conflict_reads_vas_envelope():
    raw = json.dumps({"error": {"message": {
        "error": "has_footage", "message": "Device X still has footage", "footage": {"recordings": 3},
        "retire_url": "/api/v1/devices/abc/retire",
    }}})
    e = VASClient._unwrap_vas_conflict(VASConflictError(raw))
    assert e.error_code == "has_footage"
    assert e.message == "Device X still has footage"
    assert e.details["footage"] == {"recordings": 3}


def test_unwrap_vas_conflict_leaves_unparseable_alone():
    orig = VASConflictError("plain text")
    assert VASClient._unwrap_vas_conflict(orig) is orig


async def test_get_devices_excludes_retired_unless_asked():
    client = VASClient.__new__(VASClient)
    resp = MagicMock()
    resp.json.return_value = [{"id": "d1", "name": "HPCL-1", "retired_at": RETIRED_AT.isoformat()}]
    client._request = AsyncMock(return_value=resp)
    # Default: project lifecycle, reconciler and stream status never see them.
    await client.get_devices()
    assert "retired" not in client._request.await_args.kwargs["params"]
    devices = await client.get_devices(include_retired=True)
    assert client._request.await_args.kwargs["params"]["retired"] == "include"
    assert devices[0].retired_at == RETIRED_AT


async def test_device_sync_asks_for_retired():
    from app.services.device_service import DeviceService

    svc = DeviceService.__new__(DeviceService)
    svc._vas = SimpleNamespace(get_devices=AsyncMock(return_value=[]))
    svc._db = SimpleNamespace()
    svc._mark_missing_devices_inactive = AsyncMock()
    await svc.sync_devices_from_vas()
    svc._vas.get_devices.assert_awaited_once_with(include_retired=True)


# --- sync + list filters ----------------------------------------------------


def _service_with_capture(result=None):
    from app.services.device_service import DeviceService

    captured = []

    async def execute(stmt, *a, **kw):
        captured.append(stmt)
        r = MagicMock()
        r.scalars.return_value.all.return_value = []
        r.scalar_one.return_value = 0
        r.scalar_one_or_none.return_value = result
        return r

    db = SimpleNamespace(execute=execute, add=MagicMock(), flush=AsyncMock())
    svc = DeviceService.__new__(DeviceService)
    svc._db = db
    return svc, captured


def _sql(stmt):
    return str(stmt.compile(compile_kwargs={"literal_binds": True}))


@pytest.mark.parametrize("method", ["list_devices", "count_devices"])
async def test_lists_exclude_retired_by_default(method):
    svc, captured = _service_with_capture()
    await getattr(svc, method)()
    assert "retired_at IS NULL" in _sql(captured[-1])
    await getattr(svc, method)(include_retired=True)
    assert "retired_at IS NULL" not in _sql(captured[-1])


async def test_sync_mirrors_retired_at_on_existing_device():
    existing = SimpleNamespace(id=uuid4(), retired_at=None)
    svc, _ = _service_with_capture(result=existing)
    from app.integrations.vas.models import Device as VASDevice

    await svc._sync_single_device(
        VASDevice(id="vas-1", name="HPCL-1", enabled=False, retired_at=RETIRED_AT)
    )
    assert existing.retired_at == RETIRED_AT and existing.enabled is False


@pytest.mark.parametrize(
    "state, shows",
    [("active", False), ("stopped", False), ("ended", True), ("archived", True)],
)
def test_only_past_projects_show_retired_cameras(state, shows):
    from app.models.project import shows_retired_cameras

    assert shows_retired_cameras(SimpleNamespace(state=state)) is shows
    assert shows_retired_cameras(None) is False


def _capturing_db():
    captured = []

    async def execute(stmt, *a, **kw):
        captured.append(stmt)
        r = MagicMock()
        r.scalars.return_value.all.return_value = []
        return r

    return SimpleNamespace(execute=execute), captured


@pytest.mark.parametrize("state, hides", [("active", True), ("stopped", True), ("ended", False), ("archived", False)])
async def test_project_cameras_hide_retired_only_in_current_project(state, hides):
    from app.api.v1 import projects

    db, captured = _capturing_db()
    project = SimpleNamespace(id=uuid4(), state=state)
    with patch.object(projects, "find_project", AsyncMock(return_value=project)):
        assert await projects.project_cameras("p", db) == []
    assert ("devices.retired_at IS NULL" in _sql(captured[-1])) is hides


@pytest.mark.parametrize("state", ["active", "stopped", "ended", "archived"])
async def test_analytics_members_never_drop_retired_cameras(state):
    """Analytics count a camera for its membership period, retired or not."""
    from app.api.v1 import analytics

    db, captured = _capturing_db()
    scope = SimpleNamespace(project=SimpleNamespace(id=uuid4(), state=state), project_id=uuid4(),
                            is_current=state in ("active", "stopped"))
    with patch.object(analytics, "member_device_ids", AsyncMock(return_value={uuid4()})):
        await analytics._member_devices(db, scope, RETIRED_AT, RETIRED_AT)
    assert "retired_at IS NULL" not in _sql(captured[-1])


async def test_current_project_member_view_hides_retired():
    from app.api.v1.admin import projects as admin_projects

    live, gone = uuid4(), uuid4()
    rows = [
        SimpleNamespace(id=live, vas_device_id="v1", name="LIVE", display_name=None, retired_at=None),
        SimpleNamespace(id=gone, vas_device_id="v2", name="HPCL", display_name=None, retired_at=RETIRED_AT),
    ]

    async def execute(stmt, *a, **kw):
        r = MagicMock()
        r.scalars.return_value.all.return_value = rows
        return r

    member = lambda d: SimpleNamespace(device_id=d, joined_at=RETIRED_AT, inferred=False, source="start")
    out = await admin_projects._members_view(
        SimpleNamespace(execute=execute), {str(live): member(live), str(gone): member(gone)}
    )
    assert [m.name for m in out] == ["LIVE"]
