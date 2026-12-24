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

__all__ = [
    "FailureCategory",
    "IdempotencyAlreadySatisfied",
    "IdempotencyRecord",
    "IdempotencyStore",
    "LEGACY_DB_TABLES",
    "OperationKey",
    "RetentionPolicy",
    "RetentionReport",
    "RetryRecord",
    "RetryStore",
    "SCHEMA_VERSION",
    "StorageUsageSummary",
    "apply_retention",
    "classify_failure",
    "inspect_storage",
    "make_failure_id",
    "make_operation_key",
    "open_recharge_db",
    "recharge_db_path",
    "unified_transaction",
]
