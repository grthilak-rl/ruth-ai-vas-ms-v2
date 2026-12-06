"""Admin API (/api/v1/admin) for the Model Management and Projects pages.

Everything here is admin-only via require_admin, except POST /admin/auth/login.
Protected endpoints go on ``protected_router``; nothing else in the app
depends on this package.
"""

from fastapi import APIRouter, Depends

from app.api.v1 import footage_retention
from app.api.v1.admin import (
    auth,
    customer_reports,
    devices,
    me,
    model_store,
    product_branding,
    projects,
    report_branding,
    violation_exports,
)
from app.core.admin_auth import require_admin

router = APIRouter(prefix="/admin", tags=["Admin"])

# Unauthenticated: login only.
router.include_router(auth.router)

# Everything else requires a valid admin token.
protected_router = APIRouter(dependencies=[Depends(require_admin)])
protected_router.include_router(me.router)
protected_router.include_router(devices.router)
protected_router.include_router(model_store.router)
protected_router.include_router(projects.router)
protected_router.include_router(violation_exports.router)
protected_router.include_router(customer_reports.router)
protected_router.include_router(report_branding.router)
protected_router.include_router(report_branding.project_router)
protected_router.include_router(product_branding.router)
protected_router.include_router(footage_retention.admin_router)
router.include_router(protected_router)

__all__ = ["router"]
