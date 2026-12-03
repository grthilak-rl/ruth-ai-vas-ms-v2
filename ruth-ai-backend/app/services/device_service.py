"""Device Management Service.

Responsible for:
- Discovering and syncing devices from VAS
- Persisting devices in local database
- VAS device IDs are authoritative (local DB is a cache)

This service is the single source of truth for which cameras are known.

Usage:
    device_service = DeviceService(vas_client, db)

    # Sync all devices from VAS
    devices = await device_service.sync_devices_from_vas()

    # Get a specific device
    device = await device_service.get_device_by_id(device_id)

    # Ensure device exists (sync if needed)
    device = await device_service.ensure_device_exists(vas_device_id)
"""

from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.integrations.vas import (
    VASClient,
    VASConnectionError,
    VASError,
    VASNotFoundError,
)
from app.integrations.vas import Device as VASDevice
from app.models import Device

from .exceptions import (
    DeviceInactiveError,
    DeviceNotFoundError,
    DeviceSyncError,
)

logger = get_logger(__name__)


class DeviceService:
    """Service for device management and VAS synchronization.

    This service:
    - Discovers devices from VAS and caches them locally
    - Treats VAS as the source of truth for device metadata
    - NEVER deletes devices (only marks inactive)
    - Provides idempotent sync operations
    """

    def __init__(
        self,
        vas_client: VASClient,
        db: AsyncSession,
    ) -> None:
        """Initialize device service.

        Args:
            vas_client: VAS API client (dependency injected)
            db: Database session (dependency injected)
        """
        self._vas = vas_client
        self._db = db

    # -------------------------------------------------------------------------
    # Device Discovery & Sync
    # -------------------------------------------------------------------------

    async def sync_devices_from_vas(self) -> list[Device]:
        """Discover and sync all devices from VAS.

        This operation is idempotent:
        - Creates local records for new VAS devices
        - Updates metadata for existing devices
        - NEVER deletes devices (only marks inactive if not found)

        Returns:
            List of all synced devices

        Raises:
            DeviceSyncError: If VAS communication fails
        """
        logger.info("Starting device sync from VAS")

        try:
            # Retired cameras too, so retired_at is mirrored rather than the
            # camera merely looking "missing".
            vas_devices = await self._vas.get_devices(include_retired=True)
        except VASConnectionError as e:
            raise DeviceSyncError("Cannot connect to VAS", cause=e) from e
        except VASError as e:
            raise DeviceSyncError(f"VAS error during device sync: {e}", cause=e) from e

        logger.info("Fetched devices from VAS", count=len(vas_devices))

        # Track VAS device IDs for inactive detection
        vas_device_ids = {d.id for d in vas_devices}

        # Sync each VAS device to local DB
        synced_devices: list[Device] = []
        for vas_device in vas_devices:
            device = await self._sync_single_device(vas_device)
            synced_devices.append(device)

        # Mark devices not in VAS as inactive (but don't delete)
        await self._mark_missing_devices_inactive(vas_device_ids)

        logger.info(
            "Device sync completed",
            synced=len(synced_devices),
            vas_total=len(vas_devices),
        )

        return synced_devices

    async def _sync_single_device(self, vas_device: VASDevice) -> Device:
        """Sync a single VAS device to local database.

        Creates new device if not exists, updates if exists.

        Args:
            vas_device: Device data from VAS

        Returns:
            Local device record
        """
        # Check if device already exists locally
        stmt = select(Device).where(Device.vas_device_id == vas_device.id)
        result = await self._db.execute(stmt)
        device = result.scalar_one_or_none()

        now = datetime.now(timezone.utc)

        if device is None:
            # Create new device
            device = Device(
                vas_device_id=vas_device.id,
                name=vas_device.name,
                description=vas_device.description,
                location=vas_device.location,
                # Structured naming mirrored from VAS (source of truth).
                # display_name is derived there, never recomputed here.
                manway=vas_device.manway,
                in_out=vas_device.in_out,
                display_name=vas_device.display_name,
                is_active=vas_device.is_active,
                # Durable operator policy, owned by VAS. Mirrored, never
                # written by Ruth — see Device.enabled.
                enabled=vas_device.enabled,
                retired_at=vas_device.retired_at,
                last_synced_at=now,
            )
            self._db.add(device)
            logger.info(
                "Created new device",
                vas_device_id=vas_device.id,
                name=vas_device.name,
            )
        else:
            # Update existing device
            device.name = vas_device.name
            device.description = vas_device.description
            device.location = vas_device.location
            device.manway = vas_device.manway
            device.in_out = vas_device.in_out
            device.display_name = vas_device.display_name
            device.is_active = vas_device.is_active
            device.enabled = vas_device.enabled
            if device.retired_at is None and vas_device.retired_at is not None:
                # Retired in VAS since the last sync: it leaves its projects.
                from app.services.project_lifecycle import close_device_memberships

                await close_device_memberships(self._db, device.id, vas_device.retired_at)
            device.retired_at = vas_device.retired_at
            device.last_synced_at = now
            logger.debug(
                "Updated device",
                device_id=str(device.id),
                vas_device_id=vas_device.id,
            )

        await self._db.flush()
        return device

    async def _mark_missing_devices_inactive(
        self,
        active_vas_ids: set[str],
    ) -> None:
        """Mark devices not in VAS as inactive.

        Args:
            active_vas_ids: Set of VAS device IDs that are currently active
        """
        # Get all local devices
        stmt = select(Device).where(Device.is_active.is_(True))
        result = await self._db.execute(stmt)
        local_devices = result.scalars().all()

        for device in local_devices:
            if device.vas_device_id not in active_vas_ids:
                device.is_active = False
                logger.warning(
                    "Device no longer in VAS, marking inactive",
                    device_id=str(device.id),
                    vas_device_id=device.vas_device_id,
                )

    # -------------------------------------------------------------------------
    # Device Retrieval
    # -------------------------------------------------------------------------

    async def get_device_by_id(
        self,
        device_id: UUID,
        *,
        require_active: bool = False,
    ) -> Device:
        """Get device by internal ID.

        Args:
            device_id: Local device UUID
            require_active: If True, raise error if device is inactive

        Returns:
            Device record

        Raises:
            DeviceNotFoundError: Device does not exist
            DeviceInactiveError: Device exists but is inactive (if require_active)
        """
        stmt = select(Device).where(Device.id == device_id)
        result = await self._db.execute(stmt)
        device = result.scalar_one_or_none()

        if device is None:
            raise DeviceNotFoundError(device_id)

        if require_active and not device.is_active:
            raise DeviceInactiveError(device_id)

        return device

    async def apply_naming_from_vas(
        self,
        device_id: UUID,
        *,
        manway: str | None,
        in_out: str | None,
        display_name: str,
    ) -> Device:
        """Mirror structured naming that VAS has already accepted.

        Call this ONLY after VAS has confirmed the write. Ruth's devices table
        is a cache of VAS's, so these values must never be set speculatively —
        otherwise Ruth would show a name VAS does not have.

        The next full device sync overwrites these same columns with the same
        values; this exists so a refresh immediately after saving doesn't
        appear to lose the edit.

        Args:
            device_id: Local device UUID
            manway: Grouping key exactly as VAS stored it (already normalized)
            in_out: IN/OUT exactly as VAS stored it
            display_name: Name as DERIVED by VAS, never recomputed here

        Returns:
            The updated device record

        Raises:
            DeviceNotFoundError: Device does not exist
        """
        device = await self.get_device_by_id(device_id)

        device.manway = manway
        device.in_out = in_out
        device.display_name = display_name

        logger.info(
            "Mirrored naming from VAS",
            device_id=str(device_id),
            display_name=display_name,
        )

        return device

    async def get_device_by_vas_id(
        self,
        vas_device_id: str,
        *,
        require_active: bool = False,
    ) -> Device:
        """Get device by VAS device ID.

        Args:
            vas_device_id: VAS-assigned device identifier
            require_active: If True, raise error if device is inactive

        Returns:
            Device record

        Raises:
            DeviceNotFoundError: Device does not exist
            DeviceInactiveError: Device exists but is inactive (if require_active)
        """
        stmt = select(Device).where(Device.vas_device_id == vas_device_id)
        result = await self._db.execute(stmt)
        device = result.scalar_one_or_none()

        if device is None:
            raise DeviceNotFoundError(vas_device_id, vas_device_id=vas_device_id)

        if require_active and not device.is_active:
            raise DeviceInactiveError(device.id)

        return device

    async def ensure_device_exists(
        self,
        vas_device_id: str,
    ) -> Device:
        """Ensure a device exists locally, syncing from VAS if needed.

        This is idempotent - safe to call multiple times.

        Args:
            vas_device_id: VAS-assigned device identifier

        Returns:
            Device record (created or existing)

        Raises:
            DeviceNotFoundError: Device not found in VAS
            DeviceSyncError: VAS communication failed
        """
        # Check if already exists locally
        try:
            return await self.get_device_by_vas_id(vas_device_id)
        except DeviceNotFoundError:
            pass

        # Not found locally, fetch from VAS
        logger.info(
            "Device not found locally, fetching from VAS",
            vas_device_id=vas_device_id,
        )

        try:
            vas_device = await self._vas.get_device(vas_device_id)
        except VASNotFoundError as e:
            raise DeviceNotFoundError(
                vas_device_id,
                vas_device_id=vas_device_id,
            ) from e
        except VASError as e:
            raise DeviceSyncError(
                f"Failed to fetch device from VAS: {vas_device_id}",
                cause=e,
            ) from e

        # Create local record
        device = await self._sync_single_device(vas_device)
        await self._db.flush()

        return device

    async def list_devices(
        self,
        *,
        active_only: bool = True,
        include_disabled: bool = False,
        include_retired: bool = False,
        skip: int = 0,
        limit: int = 100,
    ) -> list[Device]:
        """List devices with optional filtering.

        `include_disabled` defaults to False: a camera an operator retired in
        VAS is excluded unless explicitly asked for. That is the behaviour
        every camera list in the product wants, so it is the default here
        rather than something each caller has to remember.

        Args:
            active_only: Only return active devices
            include_disabled: Also include cameras disabled in VAS
            skip: Pagination offset
            limit: Maximum results

        Returns:
            List of devices
        """
        stmt = select(Device).offset(skip).limit(limit).order_by(Device.name)

        if active_only:
            stmt = stmt.where(Device.is_active.is_(True))
        if not include_disabled:
            stmt = stmt.where(Device.enabled.is_(True))
        if not include_retired:
            stmt = stmt.where(Device.retired_at.is_(None))

        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def count_devices(
        self,
        *,
        active_only: bool = True,
        include_disabled: bool = False,
        include_retired: bool = False,
    ) -> int:
        """Count devices.

        Filters must match list_devices exactly: the two together produce
        `items` and `total` of one response, and a total that counted
        cameras the list omitted would make the UI claim cameras it never
        showed.

        Args:
            active_only: Only count active devices
            include_disabled: Also count cameras disabled in VAS

        Returns:
            Device count
        """
        from sqlalchemy import func

        stmt = select(func.count()).select_from(Device)
        if active_only:
            stmt = stmt.where(Device.is_active.is_(True))
        if not include_disabled:
            stmt = stmt.where(Device.enabled.is_(True))
        if not include_retired:
            stmt = stmt.where(Device.retired_at.is_(None))

        result = await self._db.execute(stmt)
        return result.scalar_one()

    # -------------------------------------------------------------------------
    # Device Status
    # -------------------------------------------------------------------------

    async def refresh_device_status(self, device_id: UUID) -> Device:
        """Refresh device status from VAS.

        Args:
            device_id: Local device UUID

        Returns:
            Updated device record
        """
        device = await self.get_device_by_id(device_id)

        try:
            vas_device = await self._vas.get_device(device.vas_device_id)
        except VASNotFoundError:
            # Device removed from VAS
            device.is_active = False
            logger.warning(
                "Device no longer exists in VAS",
                device_id=str(device_id),
                vas_device_id=device.vas_device_id,
            )
            return device
        except VASError as e:
            logger.error(
                "Failed to refresh device status",
                device_id=str(device_id),
                error=str(e),
            )
            raise DeviceSyncError(
                f"Failed to refresh device {device_id}",
                cause=e,
            ) from e

        # Update local record
        device.name = vas_device.name
        device.description = vas_device.description
        device.location = vas_device.location
        device.is_active = vas_device.is_active
        device.enabled = vas_device.enabled
        device.last_synced_at = datetime.now(timezone.utc)

        return device
