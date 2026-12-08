"""SQLAlchemy models for Ruth AI Backend.

This module exports all database models for use throughout the application.
Models are designed to match the Ruth AI API Contract Specification exactly.
"""

from app.models.app_setting import SHIFT_SCHEDULE_KEY, AppSetting
from app.models.archive import (
    BookmarkAnalysisArchive,
    EventArchive,
    EvidenceArchive,
    StreamSessionArchive,
    ViolationArchive,
)
from app.models.base import Base, TimestampMixin
from app.models.bookmark_analysis import BookmarkAnalysis
from app.models.device import Device
from app.models.enums import (
    BookmarkAnalysisState,
    EvidenceStatus,
    EvidenceType,
    EventType,
    StreamState,
    ViolationStatus,
    ViolationType,
)
from app.models.event import Event
from app.models.evidence import Evidence
from app.models.inference_intent import (
    INTENT_ACTIVE,
    INTENT_OFF,
    INTENT_SUSPENDED,
    DeviceInferenceIntent,
)
from app.models.model_store import (
    ModelNote,
    ModelRecommendation,
    ModelStoreFile,
    ModelStoreModel,
    ModelStoreUpload,
)
from app.models.project import (
    PROJECT_START_LOCK_KEY,
    PROJECT_STATE_ACTIVE,
    PROJECT_STATE_ARCHIVED,
    PROJECT_STATE_ENDED,
    PROJECT_STATE_RESUMING,
    PROJECT_STATE_STOPPED,
    PROJECT_STATE_STOPPING,
    PROJECT_STATES,
    CURRENT_PROJECT_STATES,
    PAST_PROJECT_STATES,
    Project,
    ProjectCamera,
)
from app.models.people_count import PeopleCountHour, PeopleCountMinute
from app.models.project_job import ProjectJob
from app.models.project_tag import TAGGED_TABLES, ProjectTagMixin
from app.models.stream_session import StreamSession
from app.models.violation import Violation
from app.models.customer_report import CustomerReport
from app.models.violation_export import (
    EXPORT_BUILDING,
    EXPORT_EXPIRED,
    EXPORT_FAILED,
    EXPORT_READY,
    ViolationExport,
)

__all__ = [
    "ProjectJob",
    # Base
    "Base",
    "TimestampMixin",
    # Enums
    "BookmarkAnalysisState",
    "StreamState",
    "EventType",
    "ViolationType",
    "ViolationStatus",
    "EvidenceType",
    "EvidenceStatus",
    # Models
    "AppSetting",
    "SHIFT_SCHEDULE_KEY",
    "CustomerReport",
    "BookmarkAnalysis",
    "Device",
    "StreamSession",
    "Event",
    "Violation",
    "Evidence",
    "PeopleCountMinute",
    "PeopleCountHour",
    "DeviceInferenceIntent",
    "ViolationExport",
    "EXPORT_BUILDING",
    "EXPORT_READY",
    "EXPORT_FAILED",
    "EXPORT_EXPIRED",
    "INTENT_ACTIVE",
    "INTENT_OFF",
    "INTENT_SUSPENDED",
    "ModelStoreModel",
    "ModelStoreFile",
    "ModelStoreUpload",
    "ModelNote",
    "ModelRecommendation",
    # Projects
    "Project",
    "PROJECT_STATE_ACTIVE",
    "PROJECT_STATE_STOPPING",
    "PROJECT_STATE_STOPPED",
    "PROJECT_STATE_RESUMING",
    "PROJECT_STATE_ENDED",
    "CURRENT_PROJECT_STATES",
    "PAST_PROJECT_STATES",
    "ProjectCamera",
    "ProjectTagMixin",
    "TAGGED_TABLES",
    "PROJECT_STATE_ARCHIVED",
    "PROJECT_STATES",
    "PROJECT_START_LOCK_KEY",
    # Archive tables
    "ViolationArchive",
    "EventArchive",
    "EvidenceArchive",
    "StreamSessionArchive",
    "BookmarkAnalysisArchive",
]
