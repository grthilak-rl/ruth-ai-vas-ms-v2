"""VAS API async client.

Defensive async client for VAS-MS-V2 integration with:
- Automatic token management (refresh at 80% TTL)
- Exponential backoff retry logic
- Typed responses via Pydantic models
- Structured error handling
"""

import asyncio
import json
import os
import time
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator

import httpx
from pydantic import ValidationError

from app.core.logging import get_logger

from .exceptions import (
    VASAuthenticationError,
    VASConflictError,
    VASConnectionError,
    VASError,
    VASForbiddenError,
    VASMediaSoupUnavailableError,
    VASNotFoundError,
    VASRefreshTokenError,
    VASRTSPError,
    VASServerError,
    VASStreamNotLiveError,
    VASTimeoutError,
    VASValidationError,
)
from .models import (
    Bookmark,
    BookmarkCreateRequest,
    BookmarkListResponse,
    Device,
    DeviceStatus,
    Snapshot,
    SnapshotCreateRequest,
    SnapshotListResponse,
    Stream,
    StreamHealth,
    StreamListResponse,
    StreamStartResponse,
    StreamStopResponse,
    TokenRefreshResponse,
    TokenResponse,
    VASErrorResponse,
)

logger = get_logger(__name__)


# Token refresh threshold: refresh when 80% of TTL has elapsed
TOKEN_REFRESH_THRESHOLD = 0.8

# Default timeouts (in seconds)
DEFAULT_TIMEOUT = 30.0
STREAM_START_TIMEOUT = 45.0  # Stream start can take longer
# Frame fetches are on the inference hot path and are never retried: a frame
# slower than this is staler than max_age_ms would accept anyway.
FRAME_FETCH_TIMEOUT = float(os.getenv("RUTH_VAS_FRAME_TIMEOUT_SEC", "3.0"))

# Retry configuration
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 2.0  # Exponential backoff: 2^attempt seconds
RETRY_BACKOFF_MAX = 30.0  # Maximum backoff delay


class VASClient:
    """Async client for VAS-MS-V2 API.

    Usage:
        async with VASClient(base_url, client_id, client_secret) as client:
            devices = await client.get_devices()
            stream = await client.start_stream(device_id)

    Or manually manage lifecycle:
        client = VASClient(base_url, client_id, client_secret)
        await client.connect()
        try:
            devices = await client.get_devices()
        finally:
            await client.close()
    """

    def __init__(
        self,
        base_url: str,
        client_id: str,
        client_secret: str,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        """Initialize VAS client.

        Args:
            base_url: VAS API base URL (e.g., http://10.30.250.245:8085)
            client_id: OAuth client ID
            client_secret: OAuth client secret
            timeout: Default request timeout in seconds
        """
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.timeout = timeout

        # Token state
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._token_expires_at: float = 0
        # Real TTL of the token we hold, as VAS reported it. Previously the
        # refresh decision assumed 3600s, and computed it in a way that always
        # yielded 3600 whatever the token's actual lifetime.
        self._token_lifetime: float = 0
        self._token_lock = asyncio.Lock()
        # Serialises the refresh itself. Separate from _token_lock because
        # _authenticate/_refresh_access_token take that one to publish the new
        # token, and asyncio.Lock is not reentrant — holding _token_lock across
        # a refresh would deadlock. Without this second lock every concurrent
        # caller refreshed at once and VAS's refresh-token rotation made each
        # one revoke the others': 27 "Refresh token has been revoked" in 3h.
        self._refresh_lock = asyncio.Lock()

        # HTTP client
        self._client: httpx.AsyncClient | None = None

    async def connect(self) -> None:
        """Initialize HTTP client and authenticate."""
        if self._client is not None:
            return

        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(self.timeout),
            follow_redirects=True,
        )

        # Obtain initial tokens
        await self._authenticate()
        logger.info("VAS client connected", base_url=self.base_url)

    async def close(self) -> None:
        """Close HTTP client and clean up resources."""
        if self._client:
            await self._client.aclose()
            self._client = None
            self._access_token = None
            self._refresh_token = None
            logger.info("VAS client closed")

    async def __aenter__(self) -> "VASClient":
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        await self.close()

    # -------------------------------------------------------------------------
    # Authentication
    # -------------------------------------------------------------------------

    async def _authenticate(self) -> None:
        """Obtain access and refresh tokens using client credentials."""
        if not self._client:
            raise VASConnectionError("Client not connected")

        try:
            response = await self._client.post(
                "/v2/auth/token",
                json={
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
            )

            if response.status_code == 401:
                raise VASAuthenticationError(
                    "Invalid client credentials",
                    error_code="INVALID_CREDENTIALS",
                )

            response.raise_for_status()
            token_data = TokenResponse.model_validate(response.json())

            async with self._token_lock:
                self._access_token = token_data.access_token
                self._refresh_token = token_data.refresh_token
                self._token_expires_at = time.time() + token_data.expires_in
                self._token_lifetime = float(token_data.expires_in)

            logger.info(
                "Authenticated with VAS",
                expires_in=token_data.expires_in,
                scopes=token_data.scopes,
            )

        except httpx.ConnectError as e:
            raise VASConnectionError(f"Failed to connect to VAS: {e}") from e
        except httpx.TimeoutException as e:
            raise VASTimeoutError("Authentication request timed out") from e

    async def _refresh_access_token(self) -> None:
        """Refresh the access token using the refresh token."""
        if not self._client or not self._refresh_token:
            await self._authenticate()
            return

        try:
            response = await self._client.post(
                "/v2/auth/token/refresh",
                json={"refresh_token": self._refresh_token},
            )

            if response.status_code == 401:
                # Refresh token expired - need full re-auth
                logger.warning("Refresh token expired, re-authenticating")
                raise VASRefreshTokenError()

            response.raise_for_status()
            token_data = TokenRefreshResponse.model_validate(response.json())

            async with self._token_lock:
                self._access_token = token_data.access_token
                self._token_expires_at = time.time() + token_data.expires_in
                self._token_lifetime = float(token_data.expires_in)

            logger.debug("Access token refreshed", expires_in=token_data.expires_in)

        except VASRefreshTokenError:
            # Re-authenticate with credentials
            await self._authenticate()
        except httpx.ConnectError as e:
            raise VASConnectionError(f"Failed to connect to VAS: {e}") from e

    def _token_is_fresh(self) -> bool:
        """True when the held token is still inside its usable window.

        Refresh once TOKEN_REFRESH_THRESHOLD of the real TTL has elapsed, i.e.
        while more than (1 - threshold) of it remains. The old arithmetic
        compared the remaining time against 0.8 * lifetime, which refreshed
        after 20% of the TTL rather than 80% — five times too often — and
        derived `lifetime` as `expires_at - (expires_at - 3600)`, a constant
        3600 that ignored what VAS actually issued.
        """
        if not self._access_token or self._token_lifetime <= 0:
            return False
        remaining = self._token_expires_at - time.time()
        return remaining > self._token_lifetime * (1.0 - TOKEN_REFRESH_THRESHOLD)

    async def _ensure_valid_token(self) -> str:
        """Ensure we have a valid access token, refreshing if needed.

        Returns:
            Valid access token
        """
        async with self._token_lock:
            if self._token_is_fresh():
                return self._access_token

        # One refresh at a time. Concurrent callers queue here and the
        # re-check below means all but the first return the token the first
        # one fetched, instead of each firing its own rotation.
        async with self._refresh_lock:
            async with self._token_lock:
                if self._token_is_fresh():
                    return self._access_token

            await self._refresh_access_token()

            async with self._token_lock:
                if not self._access_token:
                    raise VASAuthenticationError("Failed to obtain access token")
                return self._access_token

    async def _force_refresh_token(self, stale_token: str | None) -> str:
        """Refresh after a 401, serialised like the expiry-driven path.

        `stale_token` is the token that just got rejected. If another caller
        has already replaced it while this one queued on the lock, that newer
        token is returned instead of firing a second rotation.
        """
        async with self._refresh_lock:
            async with self._token_lock:
                if self._access_token and self._access_token != stale_token:
                    return self._access_token

            await self._refresh_access_token()

            async with self._token_lock:
                if not self._access_token:
                    raise VASAuthenticationError("Failed to obtain access token")
                return self._access_token

    def _get_auth_headers(self, token: str) -> dict[str, str]:
        """Build authorization headers."""
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    # -------------------------------------------------------------------------
    # Request Handling
    # -------------------------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        authenticated: bool = True,
        timeout: float | None = None,
        retries: int = MAX_RETRIES,
    ) -> httpx.Response:
        """Make an HTTP request with retry logic.

        Args:
            method: HTTP method
            path: API path
            json: JSON body
            params: Query parameters
            authenticated: Whether to include auth header
            timeout: Request timeout override
            retries: Number of retries

        Returns:
            HTTP response

        Raises:
            VASError: On API errors
        """
        if not self._client:
            raise VASConnectionError("Client not connected")

        headers = {}
        if authenticated:
            token = await self._ensure_valid_token()
            headers = self._get_auth_headers(token)

        request_timeout = timeout or self.timeout
        attempt = 0

        while True:
            try:
                response = await self._client.request(
                    method,
                    path,
                    json=json,
                    params=params,
                    headers=headers,
                    timeout=request_timeout,
                )

                # Handle auth errors with refresh
                if response.status_code == 401 and authenticated:
                    if attempt == 0:
                        logger.debug("Token expired, refreshing and retrying")
                        token = await self._force_refresh_token(token)
                        headers = self._get_auth_headers(token)
                        attempt += 1
                        continue
                    else:
                        self._raise_for_status(response)

                # Check for errors
                self._raise_for_status(response)
                return response

            except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                if attempt < retries:
                    delay = min(
                        RETRY_BACKOFF_BASE ** attempt,
                        RETRY_BACKOFF_MAX,
                    )
                    logger.warning(
                        "Connection failed, retrying",
                        attempt=attempt + 1,
                        max_retries=retries,
                        delay=delay,
                        error=str(e),
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                else:
                    raise VASConnectionError(
                        f"Failed to connect after {retries} retries: {e}"
                    ) from e

            except httpx.TimeoutException as e:
                if attempt < retries:
                    delay = min(
                        RETRY_BACKOFF_BASE ** attempt,
                        RETRY_BACKOFF_MAX,
                    )
                    logger.warning(
                        "Request timed out, retrying",
                        attempt=attempt + 1,
                        max_retries=retries,
                        delay=delay,
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                else:
                    raise VASTimeoutError(
                        f"Request timed out after {retries} retries"
                    ) from e

            except VASServerError as e:
                # Retry 5xx errors with backoff
                if attempt < retries and e.status_code >= 500:
                    delay = min(
                        RETRY_BACKOFF_BASE ** attempt,
                        RETRY_BACKOFF_MAX,
                    )
                    logger.warning(
                        "Server error, retrying",
                        attempt=attempt + 1,
                        max_retries=retries,
                        delay=delay,
                        status_code=e.status_code,
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                else:
                    raise

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Raise appropriate exception for error responses."""
        if response.is_success:
            return

        # Try to parse error response
        error_data: dict[str, Any] = {}
        try:
            error_data = response.json()
            vas_error = VASErrorResponse.model_validate(error_data)
            error_code = vas_error.error
            error_message = vas_error.error_description
            details = vas_error.details
            request_id = vas_error.request_id
        except (ValueError, ValidationError):
            error_code = None
            error_message = response.text or f"HTTP {response.status_code}"
            details = None
            request_id = None

        status = response.status_code

        # Map to specific exceptions
        if status == 400:
            raise VASValidationError(
                error_message,
                details=details,
                request_id=request_id,
            )

        if status == 401:
            raise VASAuthenticationError(
                error_message,
                error_code=error_code,
                request_id=request_id,
            )

        if status == 403:
            raise VASForbiddenError(
                error_message,
                error_code=error_code,
                request_id=request_id,
            )

        if status == 404:
            raise VASNotFoundError(
                resource_type="Resource",
                request_id=request_id,
            )

        if status == 409:
            # Check for stream not live error
            if error_code == "STREAM_NOT_LIVE":
                raise VASStreamNotLiveError(
                    stream_id=details.get("stream_id") if details else None,
                    current_state=details.get("current_state") if details else None,
                    request_id=request_id,
                )
            raise VASConflictError(
                error_message,
                error_code=error_code,
                details=details,
                request_id=request_id,
            )

        if status == 502:
            # RTSP/Camera errors
            if error_code in ("RTSP_CONNECTION_FAILED", "SSRC_CAPTURE_FAILED"):
                raise VASRTSPError(
                    error_message,
                    status_code=status,
                    error_code=error_code,
                    details=details,
                    request_id=request_id,
                )
            raise VASServerError(
                error_message,
                status_code=status,
                error_code=error_code,
                details=details,
                request_id=request_id,
            )

        if status == 503:
            if error_code == "MEDIASOUP_UNAVAILABLE":
                raise VASMediaSoupUnavailableError(
                    error_message,
                    request_id=request_id,
                )
            raise VASServerError(
                error_message,
                status_code=status,
                error_code=error_code,
                request_id=request_id,
            )

        if status == 504:
            raise VASRTSPError(
                error_message or "RTSP timeout",
                status_code=status,
                error_code=error_code or "RTSP_TIMEOUT",
                request_id=request_id,
            )

        if status >= 500:
            raise VASServerError(
                error_message,
                status_code=status,
                error_code=error_code,
                details=details,
                request_id=request_id,
            )

        # Generic error for other status codes
        raise VASError(
            error_message,
            status_code=status,
            error_code=error_code,
            details=details,
            request_id=request_id,
        )

    # -------------------------------------------------------------------------
    # Health API
    # -------------------------------------------------------------------------

    async def get_health(self) -> dict[str, Any]:
        """Check VAS service health.

        Returns:
            Health status dict
        """
        response = await self._request(
            "GET",
            "/health",
            authenticated=False,
        )
        return response.json()

    # -------------------------------------------------------------------------
    # Device APIs (V1 - Legacy)
    # -------------------------------------------------------------------------

    async def get_devices(
        self,
        skip: int = 0,
        limit: int = 100,
        *,
        include_retired: bool = False,
    ) -> list[Device]:
        """List all devices.

        Args:
            skip: Pagination offset
            limit: Max results
            include_retired: Also return cameras retired in VAS. Only the
                device sync wants them (to mirror retired_at); every other
                caller (project lifecycle, reconciler, stream status) must
                not see them, so they are never re-enabled or restarted.

        Returns:
            List of devices
        """
        response = await self._request(
            "GET",
            "/api/v1/devices",
            # VAS hides retired cameras by default.
            params={
                "skip": skip,
                "limit": limit,
                **({"retired": "include"} if include_retired else {}),
            },
            authenticated=False,  # V1 API doesn't require auth
        )
        return [Device.model_validate(d) for d in response.json()]

    @staticmethod
    def _unwrap_vas_conflict(e: VASConflictError) -> VASConflictError:
        """Recover VAS's structured 409 detail.

        VAS wraps HTTPException detail as {"error": {"message": <detail>}},
        which VASErrorResponse does not parse, so the raw body ends up in
        ``e.message``. Pull out ``detail.error`` / ``detail.message`` so
        callers can tell has_footage apart from other conflicts.
        """
        import json as _json

        try:
            detail = _json.loads(e.message)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            return e
        if not isinstance(detail, dict):
            return VASConflictError(str(detail), request_id=e.request_id)
        return VASConflictError(
            str(detail.get("message") or e.message),
            error_code=detail.get("error"),
            details=detail,
            request_id=e.request_id,
        )

    async def delete_device(self, device_id: str) -> None:
        """Delete a device in VAS.

        Raises:
            VASConflictError: error_code "has_footage" when the camera still
                has recordings, bookmarks or snapshots (retire it instead).
            VASValidationError: the camera is still streaming.
            VASNotFoundError: no such device.
        """
        try:
            await self._request(
                "DELETE",
                f"/api/v1/devices/{device_id}",
                authenticated=False,  # /api/v1/devices: same as update_device
                retries=0,
            )
        except VASConflictError as e:
            raise self._unwrap_vas_conflict(e) from e

    async def retire_device(self, device_id: str) -> Device:
        """Retire a device in VAS: stop, disable, hide; footage kept."""
        response = await self._request(
            "POST",
            f"/api/v1/devices/{device_id}/retire",
            authenticated=False,
            retries=0,
        )
        return Device.model_validate(response.json())

    async def get_device(self, device_id: str) -> Device:
        """Get device by ID.

        Args:
            device_id: Device UUID

        Returns:
            Device details
        """
        response = await self._request(
            "GET",
            f"/api/v1/devices/{device_id}",
            authenticated=False,
        )
        return Device.model_validate(response.json())

    async def update_device(
        self,
        device_id: str,
        fields: dict[str, Any],
    ) -> Device:
        """Update a device in VAS.

        VAS is the source of truth for device metadata. Ruth never edits its
        own mirrored copy as the primary write — it writes here, and VAS
        re-derives display_name from the updated fields.

        Only the keys present in ``fields`` are sent, so a caller can clear a
        field by passing an explicit None without disturbing its neighbours.

        Args:
            device_id: VAS device ID (NOT Ruth's internal device UUID)
            fields: Partial device payload, e.g. {"manway": "TANK5",
                "in_out": "IN"}

        Returns:
            The updated device, including VAS's freshly derived display_name

        Raises:
            VASNotFoundError: Device does not exist in VAS
            VASError: On other API errors
        """
        response = await self._request(
            "PUT",
            f"/api/v1/devices/{device_id}",
            json=fields,
            # Same unauthenticated V1 path the device sync already uses:
            # /api/v1/devices is listed in VAS's JWT_AUTH_PREFIXES, so the
            # API-key middleware skips it and the route declares no auth
            # dependency.
            authenticated=False,
        )
        return Device.model_validate(response.json())

    async def move_device(
        self,
        device_id: str,
        location: str | None,
        in_out: str | None,
        *,
        effective_at: datetime | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Move camera in VAS: record where the camera is installed from now
        (or ``effective_at``). VAS keeps the location history; past footage
        and events stay with the old location.

        Returns VAS's response: device_id, display_name, manway, in_out and
        the new open ``placement`` (None when the camera was taken down).
        """
        body: dict[str, Any] = {"location": location, "in_out": in_out}
        if effective_at is not None:
            body["effective_at"] = effective_at.isoformat()
        if note:
            body["note"] = note
        response = await self._request(
            "POST",
            f"/api/v1/devices/{device_id}/move",
            json=body,
            authenticated=False,  # /api/v1/devices: same as update_device
        )
        return response.json()

    async def get_placement_at(
        self,
        device_id: str,
        at: datetime,
        *,
        timeout: float | None = None,
        retries: int | None = None,
    ) -> dict[str, Any]:
        """Where VAS says the camera was at ``at``.

        Returns {"placement": {...} | None, "display_name": str, ...}.
        ``placement`` None = not installed anywhere at that time.
        ``timeout``/``retries`` let the violation write path fail fast.
        """
        kwargs: dict[str, Any] = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        if retries is not None:
            kwargs["retries"] = retries
        response = await self._request(
            "GET",
            f"/api/v1/devices/{device_id}/placement",
            params={"at": at.isoformat()},
            authenticated=False,
            **kwargs,
        )
        return response.json()

    async def get_placements(self, device_id: str) -> list[dict[str, Any]]:
        """The camera's full location history from VAS, oldest first."""
        response = await self._request(
            "GET",
            f"/api/v1/devices/{device_id}/placements",
            authenticated=False,
        )
        return list(response.json().get("placements", []))

    async def get_manways(self) -> list[str]:
        """List the distinct manway values currently in use in VAS.

        Feeds Ruth's manway autocomplete so a second naming entry point
        reuses the existing vocabulary instead of fragmenting it.

        Returns:
            Sorted manway values, or [] if none are assigned
        """
        response = await self._request(
            "GET",
            "/api/v1/devices/manways",
            authenticated=False,
        )
        return [str(m) for m in response.json()]

    async def get_device_status(self, device_id: str) -> DeviceStatus:
        """Get device status including streaming state.

        Args:
            device_id: Device UUID

        Returns:
            Device status with streaming info
        """
        response = await self._request(
            "GET",
            f"/api/v1/devices/{device_id}/status",
            authenticated=False,
        )
        return DeviceStatus.model_validate(response.json())

    async def start_stream(self, device_id: str) -> StreamStartResponse:
        """Start streaming from a device.

        Args:
            device_id: Device UUID

        Returns:
            Stream start response with v2_stream_id
        """
        response = await self._request(
            "POST",
            f"/api/v1/devices/{device_id}/start-stream",
            authenticated=False,
            timeout=STREAM_START_TIMEOUT,
        )
        return StreamStartResponse.model_validate(response.json())

    async def stop_stream(self, device_id: str) -> StreamStopResponse:
        """Stop streaming from a device.

        Args:
            device_id: Device UUID

        Returns:
            Stream stop response
        """
        response = await self._request(
            "POST",
            f"/api/v1/devices/{device_id}/stop-stream",
            authenticated=False,
        )
        return StreamStopResponse.model_validate(response.json())

    # -------------------------------------------------------------------------
    # Stream APIs (V2)
    # -------------------------------------------------------------------------

    async def get_streams(
        self,
        state: str | None = None,
        camera_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> StreamListResponse:
        """List streams with optional filtering.

        Args:
            state: Filter by state (LIVE, STOPPED, etc.)
            camera_id: Filter by camera/device ID
            limit: Max results (1-100)
            offset: Pagination offset

        Returns:
            Stream list with pagination
        """
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if state:
            params["state"] = state
        if camera_id:
            params["camera_id"] = camera_id

        response = await self._request("GET", "/v2/streams", params=params)
        return StreamListResponse.model_validate(response.json())

    async def get_stream(self, stream_id: str) -> Stream:
        """Get stream by ID.

        Args:
            stream_id: Stream UUID

        Returns:
            Stream details
        """
        response = await self._request("GET", f"/v2/streams/{stream_id}")
        return Stream.model_validate(response.json())

    async def get_stream_health(self, stream_id: str) -> StreamHealth:
        """Get stream health metrics.

        Args:
            stream_id: Stream UUID

        Returns:
            Stream health status
        """
        response = await self._request("GET", f"/v2/streams/{stream_id}/health")
        return StreamHealth.model_validate(response.json())

    async def delete_stream(self, stream_id: str) -> None:
        """Stop and delete a stream.

        Args:
            stream_id: Stream UUID
        """
        await self._request("DELETE", f"/v2/streams/{stream_id}")

    # -------------------------------------------------------------------------
    # Snapshot APIs
    # -------------------------------------------------------------------------

    async def create_snapshot(
        self,
        stream_id: str,
        request: SnapshotCreateRequest,
    ) -> Snapshot:
        """Create a snapshot from a stream.

        Args:
            stream_id: Stream UUID
            request: Snapshot creation parameters

        Returns:
            Created snapshot (status=processing)
        """
        response = await self._request(
            "POST",
            f"/v2/streams/{stream_id}/snapshots",
            json=request.model_dump(exclude_none=True),
        )
        return Snapshot.model_validate(response.json())

    async def get_snapshot(self, snapshot_id: str) -> Snapshot:
        """Get snapshot by ID.

        Args:
            snapshot_id: Snapshot UUID

        Returns:
            Snapshot details
        """
        response = await self._request("GET", f"/v2/snapshots/{snapshot_id}")
        return Snapshot.model_validate(response.json())

    async def get_snapshots(
        self,
        stream_id: str | None = None,
        created_by: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> SnapshotListResponse:
        """List snapshots with optional filtering.

        Args:
            stream_id: Filter by stream
            created_by: Filter by creator
            limit: Max results
            offset: Pagination offset

        Returns:
            Snapshot list
        """
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if stream_id:
            params["stream_id"] = stream_id
        if created_by:
            params["created_by"] = created_by

        response = await self._request("GET", "/v2/snapshots", params=params)
        return SnapshotListResponse.model_validate(response.json())

    async def delete_snapshot(self, snapshot_id: str) -> None:
        """Delete a snapshot.

        Args:
            snapshot_id: Snapshot UUID
        """
        await self._request("DELETE", f"/v2/snapshots/{snapshot_id}")

    @asynccontextmanager
    async def download_snapshot_image(
        self,
        snapshot_id: str,
    ) -> AsyncIterator[httpx.Response]:
        """Download snapshot image as streaming response.

        Usage:
            async with client.download_snapshot_image(snapshot_id) as response:
                async for chunk in response.aiter_bytes():
                    # Process image data

        Args:
            snapshot_id: Snapshot UUID

        Yields:
            Streaming HTTP response
        """
        if not self._client:
            raise VASConnectionError("Client not connected")

        token = await self._ensure_valid_token()
        async with self._client.stream(
            "GET",
            f"/v2/snapshots/{snapshot_id}/image",
            headers=self._get_auth_headers(token),
        ) as response:
            # For streaming responses, we can't use _raise_for_status
            # as it tries to read response.json() which doesn't work with streams
            if not response.is_success:
                # Read the error response
                error_text = await response.aread()
                try:
                    error_data = json.loads(error_text)
                    vas_error = VASErrorResponse.model_validate(error_data)
                    error_message = vas_error.error_description
                except (ValueError, ValidationError):
                    error_message = error_text.decode() if isinstance(error_text, bytes) else str(error_text)

                if response.status_code == 404:
                    raise VASNotFoundError(error_message)
                else:
                    raise VASError(error_message)

            yield response

    async def set_device_enabled(self, device_id: str, enabled: bool) -> Device:
        """VAS's operator switch for a camera (PATCH /devices/{id}/enabled).

        Disabled: VAS stops the stream (live view, recording and AI frames
        are one ffmpeg process) and refuses every start path, including its
        own crash restarts and auto-resume after a VAS reboot. Nothing is
        deleted; enabling again starts the stream. Idempotent in VAS.
        """
        response = await self._request(
            "PATCH",
            f"/api/v1/devices/{device_id}/enabled",
            json={"enabled": enabled},
            retries=0,
        )
        return Device.model_validate(response.json())

    # -------------------------------------------------------------------------
    # Storage / footage retention (VAS is the single source of truth)
    # -------------------------------------------------------------------------

    async def get_storage_config(self) -> dict:
        """VAS's effective storage config, incl. the footage-deletion switch,
        the pause, retention days and the disk status."""
        response = await self._request("GET", "/v2/storage/config")
        return response.json()

    async def update_storage_config(self, updates: dict) -> dict:
        """Change VAS storage config fields; only the keys given are written."""
        response = await self._request("PUT", "/v2/storage/config", json=updates, retries=0)
        return response.json()

    # -------------------------------------------------------------------------
    # Bookmark APIs
    # -------------------------------------------------------------------------

    async def get_stream_coverage(
        self,
        stream_id: str,
        at: datetime,
        before_seconds: int = 5,
        after_seconds: int = 5,
    ) -> dict:
        """Can a clip be cut around `at` for this stream?

        VAS answers from the same segment scan its extractor performs, so a
        True here means the cut will find footage — not that it probably
        will. Also returns the camera's oldest and newest recorded moment,
        which is what lets the UI say *why* a clip is unavailable instead of
        just greying out a button.
        """
        response = await self._request(
            "GET",
            f"/v2/streams/{stream_id}/coverage",
            params={
                "at": at.isoformat(),
                "before_seconds": before_seconds,
                "after_seconds": after_seconds,
            },
        )
        return response.json()

    async def create_bookmark(
        self,
        stream_id: str,
        request: BookmarkCreateRequest,
    ) -> Bookmark:
        """Create a bookmark (video clip) from a stream.

        Args:
            stream_id: Stream UUID
            request: Bookmark creation parameters

        Returns:
            Created bookmark (status=processing)
        """
        # mode="json" because `center_timestamp` is a datetime and the plain
        # model_dump leaves it as one, which httpx cannot serialise —
        # "Object of type datetime is not JSON serializable". This path had
        # never been exercised: nothing called create_bookmark until
        # violations started requesting clips.
        response = await self._request(
            "POST",
            f"/v2/streams/{stream_id}/bookmarks",
            json=request.model_dump(mode="json", exclude_none=True),
        )
        return Bookmark.model_validate(response.json())

    async def get_bookmark(self, bookmark_id: str) -> Bookmark:
        """Get bookmark by ID.

        Args:
            bookmark_id: Bookmark UUID

        Returns:
            Bookmark details
        """
        response = await self._request("GET", f"/v2/bookmarks/{bookmark_id}")
        return Bookmark.model_validate(response.json())

    async def get_bookmarks(
        self,
        stream_id: str | None = None,
        event_type: str | None = None,
        created_by: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> BookmarkListResponse:
        """List bookmarks with optional filtering.

        Args:
            stream_id: Filter by stream
            event_type: Filter by event type
            created_by: Filter by creator
            limit: Max results
            offset: Pagination offset

        Returns:
            Bookmark list
        """
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if stream_id:
            params["stream_id"] = stream_id
        if event_type:
            params["event_type"] = event_type
        if created_by:
            params["created_by"] = created_by

        response = await self._request("GET", "/v2/bookmarks", params=params)
        return BookmarkListResponse.model_validate(response.json())

    async def delete_bookmark(self, bookmark_id: str) -> None:
        """Delete a bookmark.

        Args:
            bookmark_id: Bookmark UUID
        """
        await self._request("DELETE", f"/v2/bookmarks/{bookmark_id}")

    # -------------------------------------------------------------------------
    # Bulk media paths (project archiving)
    # -------------------------------------------------------------------------

    async def get_snapshot_paths(
        self,
        snapshot_ids: Sequence[str],
    ) -> dict[str, dict[str, Any]]:
        """Resolve VAS's on-disk paths for a batch of snapshot ids.

        Used only when archiving a project: Evidence rows keep a VAS id, and
        VAS deletes the file and the row together at retention, after which
        nothing records where the file was. See the VAS endpoint's docstring.

        Args:
            snapshot_ids: Up to MAX_IDS (1000) snapshot UUIDs.

        Returns:
            ``{snapshot_id: {"file_path": str, "file_size": int | None}}``.
            Ids VAS no longer has are absent — a missing key means "gone",
            not an error.
        """
        if not snapshot_ids:
            return {}
        response = await self._request(
            "POST",
            "/v2/media-paths/snapshots",
            json={"ids": list(snapshot_ids)},
        )
        return response.json().get("paths", {})

    async def get_bookmark_paths(
        self,
        bookmark_ids: Sequence[str],
    ) -> dict[str, dict[str, Any]]:
        """Resolve VAS's on-disk paths for a batch of bookmark ids.

        Args:
            bookmark_ids: Up to MAX_IDS (1000) bookmark UUIDs.

        Returns:
            ``{bookmark_id: {"video_file_path": str, "thumbnail_path": str |
            None, "file_size": int | None}}``. Absent ids are gone from VAS.
        """
        if not bookmark_ids:
            return {}
        response = await self._request(
            "POST",
            "/v2/media-paths/bookmarks",
            json={"ids": list(bookmark_ids)},
        )
        return response.json().get("paths", {})

    @asynccontextmanager
    async def download_bookmark_video(
        self,
        bookmark_id: str,
    ) -> AsyncIterator[httpx.Response]:
        """Download bookmark video as streaming response.

        Usage:
            async with client.download_bookmark_video(bookmark_id) as response:
                async for chunk in response.aiter_bytes():
                    # Process video data

        Args:
            bookmark_id: Bookmark UUID

        Yields:
            Streaming HTTP response
        """
        if not self._client:
            raise VASConnectionError("Client not connected")

        token = await self._ensure_valid_token()
        async with self._client.stream(
            "GET",
            f"/v2/bookmarks/{bookmark_id}/video",
            headers=self._get_auth_headers(token),
        ) as response:
            # On a streaming response the body isn't materialized yet;
            # _raise_for_status calls response.json()/text which would
            # otherwise blow up with "Attempted to access streaming
            # response content, without having called read()". Drain
            # before raising so error messages are clean.
            if not response.is_success:
                await response.aread()
            self._raise_for_status(response)
            yield response

    async def download_bookmark_thumbnail(
        self,
        bookmark_id: str,
    ) -> bytes:
        """Download bookmark thumbnail JPEG bytes.

        Unlike video/snapshot downloads we don't stream — thumbnails are
        ~70KB JPEGs, fully buffering is cheap and lets us return bytes
        directly to the caller.
        """
        if not self._client:
            raise VASConnectionError("Client not connected")
        token = await self._ensure_valid_token()
        response = await self._client.get(
            f"/v2/bookmarks/{bookmark_id}/thumbnail",
            headers=self._get_auth_headers(token),
        )
        self._raise_for_status(response)
        return response.content

    async def download_bookmark_video_bytes(
        self,
        bookmark_id: str,
    ) -> tuple[bytes, str]:
        """Buffered download of a bookmark video.

        Returns the full body and the upstream content-type. Used by
        the Ruth proxy that fronts the browser <video> element — VAS
        requires a Bearer token an <img>/<video> tag can't supply, and
        it doesn't honor Range, so the proxy slices the bytes itself.

        Bookmark clips range from ~50KB (10s) to ~46MB (21-min), so
        full-buffer is acceptable. Switch to a streaming slice if larger
        clips show up.
        """
        if not self._client:
            raise VASConnectionError("Client not connected")
        token = await self._ensure_valid_token()
        response = await self._client.get(
            f"/v2/bookmarks/{bookmark_id}/video",
            headers=self._get_auth_headers(token),
        )
        self._raise_for_status(response)
        content_type = response.headers.get("content-type", "video/mp4")
        return response.content, content_type

    # -------------------------------------------------------------------------
    # Utility Methods
    # -------------------------------------------------------------------------

    async def wait_for_stream_live(
        self,
        stream_id: str,
        timeout: float = 30.0,
        poll_interval: float = 1.0,
    ) -> Stream:
        """Wait for a stream to reach LIVE state.

        Args:
            stream_id: Stream UUID
            timeout: Maximum wait time in seconds
            poll_interval: Time between status checks

        Returns:
            Stream in LIVE state

        Raises:
            VASTimeoutError: If timeout reached
            VASError: If stream enters ERROR/CLOSED state
        """
        start_time = time.time()

        while time.time() - start_time < timeout:
            stream = await self.get_stream(stream_id)

            if stream.state.value == "live":
                return stream

            if stream.state.value in ("error", "closed"):
                raise VASError(
                    f"Stream entered {stream.state.value} state",
                    error_code=f"STREAM_{stream.state.value.upper()}",
                )

            await asyncio.sleep(poll_interval)

        raise VASTimeoutError(
            f"Timeout waiting for stream {stream_id} to become LIVE"
        )

    async def wait_for_snapshot_ready(
        self,
        snapshot_id: str,
        timeout: float = 30.0,
        poll_interval: float = 1.0,
    ) -> Snapshot:
        """Wait for a snapshot to be ready.

        Args:
            snapshot_id: Snapshot UUID
            timeout: Maximum wait time in seconds
            poll_interval: Time between status checks

        Returns:
            Snapshot in ready state

        Raises:
            VASTimeoutError: If timeout reached
            VASError: If processing failed
        """
        start_time = time.time()

        while time.time() - start_time < timeout:
            snapshot = await self.get_snapshot(snapshot_id)

            if snapshot.status and snapshot.status.value == "ready":
                return snapshot

            if snapshot.status and snapshot.status.value == "failed":
                raise VASError(
                    f"Snapshot processing failed: {snapshot.error}",
                    error_code="SNAPSHOT_PROCESSING_FAILED",
                )

            await asyncio.sleep(poll_interval)

        raise VASTimeoutError(
            f"Timeout waiting for snapshot {snapshot_id} to be ready"
        )

    async def get_snapshot_image(self, snapshot_id: str) -> bytes:
        """Get snapshot image as bytes.

        Args:
            snapshot_id: Snapshot UUID

        Returns:
            Image data as bytes
        """
        async with self.download_snapshot_image(snapshot_id) as response:
            return await response.aread()

    async def get_latest_frame(
        self,
        stream_id: str,
        max_age_ms: int | None = None,
    ) -> tuple[bytes, int | None, int | None]:
        """Get the newest decoded frame for a stream from VAS's frame tap.

        Replaces the create-snapshot / poll-until-ready / download sequence.
        That path opened a fresh RTSP connection to the camera per frame, which
        is what produced the timeout-and-retry storms; this is a single GET
        against a frame VAS's existing pipeline has already decoded.

        Args:
            stream_id: VAS stream UUID
            max_age_ms: Reject frames older than this, in milliseconds

        Returns:
            (image_bytes, width, height). Dimensions are None if VAS did not
            report them; callers fall back to reading them off the image.

        Raises:
            VASConnectionError: If the client is not connected
            VASError: If no frame is available or the request fails
        """
        if not self._client:
            raise VASConnectionError("Client not connected")

        token = await self._ensure_valid_token()
        params: dict[str, Any] = {}
        if max_age_ms is not None:
            params["max_age_ms"] = max_age_ms

        # Deliberately short, and deliberately not retried (this bypasses
        # _request's retry wrapper). The frame tap is refreshed at 2fps and
        # the request is asked for with max_age_ms, so a frame that has not
        # arrived within FRAME_FETCH_TIMEOUT is already too stale to infer
        # on. Waiting out the 30s client default just held the tick open and
        # pushed the whole camera's cadence out; failing fast lets the loop
        # skip to the next tick. Retrying would be worse still: these stalls
        # are a shared VAS event-loop stall (BL-12), so a retry queues more
        # work behind the same blockage.
        response = await self._client.get(
            f"/v2/streams/{stream_id}/frame/latest",
            headers=self._get_auth_headers(token),
            params=params,
            timeout=FRAME_FETCH_TIMEOUT,
        )

        if not response.is_success:
            try:
                error_data = response.json()
                error_message = VASErrorResponse.model_validate(
                    error_data
                ).error_description
            except (ValueError, ValidationError):
                error_message = response.text

            raise VASError(
                f"Failed to fetch latest frame for stream {stream_id}: "
                f"{error_message}"
            )

        def _header_int(name: str) -> int | None:
            raw = response.headers.get(name)
            try:
                return int(raw) if raw is not None else None
            except ValueError:
                return None

        return (
            response.content,
            _header_int("X-Frame-Width"),
            _header_int("X-Frame-Height"),
        )

    async def wait_for_bookmark_ready(
        self,
        bookmark_id: str,
        timeout: float = 60.0,
        poll_interval: float = 2.0,
    ) -> Bookmark:
        """Wait for a bookmark to be ready.

        Args:
            bookmark_id: Bookmark UUID
            timeout: Maximum wait time in seconds
            poll_interval: Time between status checks

        Returns:
            Bookmark in ready state

        Raises:
            VASTimeoutError: If timeout reached
            VASError: If processing failed
        """
        start_time = time.time()

        while time.time() - start_time < timeout:
            bookmark = await self.get_bookmark(bookmark_id)

            if bookmark.status and bookmark.status.value == "ready":
                return bookmark

            if bookmark.status and bookmark.status.value == "failed":
                raise VASError(
                    f"Bookmark processing failed: {bookmark.error}",
                    error_code="BOOKMARK_PROCESSING_FAILED",
                )

            await asyncio.sleep(poll_interval)

        raise VASTimeoutError(
            f"Timeout waiting for bookmark {bookmark_id} to be ready"
        )
