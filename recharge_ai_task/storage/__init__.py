"""Unified WAL-mode SQLite persistence layer for Recharge AI-task."""

from .database import (
    LEGACY_DB_TABLES,
    SCHEMA_VERSION,
    open_recharge_db,
    recharge_db_path,
    unified_transaction,
)
from .idempotency import (
    IdempotencyAlreadySatisfied,
    IdempotencyRecord,
    IdempotencyStore,
    OperationKey,
    make_operation_key,
)
from .retention import (
    RetentionPolicy,
    RetentionReport,
    StorageUsageSummary,
    apply_retention,
    inspect_storage,
)
from .retry_records import (
    FailureCategory,
    RetryRecord,
    RetryStore,
    classify_failure,
    make_failure_id,
)
from .revisions import (
    REVISION_DOMAINS,
    RevisionSnapshot,
    RevisionTracker,
    bump_revision,
    clear_revision_cache,
    current_revisions,
)

__all__ = [
    "FailureCategory",
    "IdempotencyAlreadySatisfied",
    "IdempotencyRecord",
    "IdempotencyStore",
    "LEGACY_DB_TABLES",
    "OperationKey",
    "REVISION_DOMAINS",
    "RetentionPolicy",
    "RetentionReport",
    "RetryRecord",
    "RetryStore",
    "RevisionSnapshot",
    "RevisionTracker",
    "SCHEMA_VERSION",
    "StorageUsageSummary",
    "apply_retention",
    "bump_revision",
    "classify_failure",
    "clear_revision_cache",
    "current_revisions",
    "inspect_storage",
    "make_failure_id",
    "make_operation_key",
    "open_recharge_db",
    "recharge_db_path",
    "unified_transaction",
]
