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

__all__ = [
    "IdempotencyAlreadySatisfied",
    "IdempotencyRecord",
    "IdempotencyStore",
    "LEGACY_DB_TABLES",
    "OperationKey",
    "SCHEMA_VERSION",
    "make_operation_key",
    "open_recharge_db",
    "recharge_db_path",
    "unified_transaction",
]
