"""Durable pre-dispatch idempotency keys backed by unified ``recharge.sqlite``."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import time
import uuid

from ..domain.errors import DeliveryUncertain, RechargeError, SessionBusy
from ..domain.outcomes import DeliveryOutcome
from .database import open_recharge_db, recharge_db_path, unified_transaction

IDEMPOTENCY_STATES = frozenset({
    "reserved",
    "dispatched",
    "accepted",
    "rejected",
    "uncertain",
    "cancelled",
})
ACTIVE_IDEMPOTENCY_STATES = frozenset({"reserved", "dispatched"})
UNCERTAIN_RESOLUTIONS = frozenset({"accepted", "rejected", "cancelled"})


class IdempotencyAlreadySatisfied(RechargeError):
    """An operation with the same recovery-cycle scope was already accepted."""

    default_outcome = DeliveryOutcome.ALREADY_SATISFIED

    def __init__(self, message: str = "", *, record: IdempotencyRecord | None = None) -> None:
        super().__init__(message)
        self.record = record


@dataclass(frozen=True)
class OperationKey:
    """Deterministic pre-dispatch operation identity scoped to one recovery cycle."""

    provider: str
    profile: str
    session_key: str
    recovery_cycle: str
    action: str
    operation_uuid: str

    @property
    def scope_key(self) -> str:
        return f"{self.provider}|{self.profile}|{self.session_key}|{self.recovery_cycle}|{self.action}"

    @property
    def idempotency_key(self) -> str:
        return f"{self.scope_key}/{self.operation_uuid}"


@dataclass(frozen=True)
class IdempotencyRecord:
    """Persisted state of one pre-dispatch idempotency key."""

    idempotency_key: str
    scope_key: str
    provider: str
    profile: str
    session_key: str
    recovery_cycle: str
    action: str
    state: str
    owner_pid: int | None
    owner_created_at: float | None
    native_request_id: str
    one_use_token: str
    detail: str
    created_at: float
    updated_at: float


def make_operation_key(
    provider: str,
    profile: str,
    session_key: str,
    recovery_cycle: str,
    action: str,
    operation_uuid: str | None = None,
) -> OperationKey:
    """Construct a normalized :class:`OperationKey`."""
    norm_provider = (provider or "codex").strip().lower()
    norm_profile = str(profile or "").strip()
    norm_session = str(session_key or "").strip()
    norm_cycle = str(recovery_cycle or "default").strip() or "default"
    norm_action = str(action or "").strip().lower()
    norm_uuid = str(operation_uuid).strip() if operation_uuid else uuid.uuid4().hex
    if not norm_session:
        raise ValueError("session_key cannot be empty")
    if not norm_action:
        raise ValueError("action cannot be empty")
    if not norm_uuid:
        raise ValueError("operation_uuid cannot be empty")
    return OperationKey(
        provider=norm_provider,
        profile=norm_profile,
        session_key=norm_session,
        recovery_cycle=norm_cycle,
        action=norm_action,
        operation_uuid=norm_uuid,
    )


def _row_to_record(row: sqlite3.Row) -> IdempotencyRecord:
    return IdempotencyRecord(
        idempotency_key=row["idempotency_key"],
        scope_key=row["scope_key"],
        provider=row["provider"],
        profile=row["profile"],
        session_key=row["session_key"],
        recovery_cycle=row["recovery_cycle"],
        action=row["action"],
        state=row["state"],
        owner_pid=int(row["owner_pid"]) if row["owner_pid"] is not None else None,
        owner_created_at=float(row["owner_created_at"]) if row["owner_created_at"] is not None else None,
        native_request_id=row["native_request_id"] or "",
        one_use_token=row["one_use_token"] or "",
        detail=row["detail"] or "",
        created_at=float(row["created_at"]),
        updated_at=float(row["updated_at"]),
    )


def _outcome_to_state(outcome: DeliveryOutcome | str) -> str:
    value = outcome if isinstance(outcome, DeliveryOutcome) else DeliveryOutcome(outcome)
    if value in (DeliveryOutcome.ACCEPTED, DeliveryOutcome.ALREADY_SATISFIED):
        return "accepted"
    if value is DeliveryOutcome.UNCERTAIN:
        return "uncertain"
    if value is DeliveryOutcome.CANCELLED:
        return "cancelled"
    return "rejected"


class IdempotencyStore:
    """Atomic durable pre-dispatch operation store backed by ``recharge.sqlite``."""

    def __init__(self, path: Path | None = None) -> None:
        self._explicit_path = Path(path) if path is not None else None

    @property
    def path(self) -> Path:
        return self._explicit_path if self._explicit_path is not None else recharge_db_path()

    def reserve(
        self,
        key: OperationKey,
        *,
        one_use_token: str = "",
        native_request_id: str = "",
        check_session_uncertain: bool = True,
    ) -> IdempotencyRecord:
        """Atomically reserve ``key`` prior to dispatching an external operation."""
        from ..delivery_policy import UsageLedger, current_process_identity

        identity = current_process_identity()
        now = time.time()
        with unified_transaction(self.path) as db:
            if check_session_uncertain:
                uncertain_row = db.execute(
                    "SELECT * FROM idempotency_keys WHERE session_key=? AND action=? AND state='uncertain' LIMIT 1",
                    (key.session_key, key.action),
                ).fetchone()
                if uncertain_row is not None:
                    raise DeliveryUncertain(
                        f"Unresolved uncertain {key.action} operation ({uncertain_row['idempotency_key']}); "
                        "inspect and resolve before dispatching again."
                    )

            scope_rows = db.execute(
                "SELECT * FROM idempotency_keys WHERE scope_key=? ORDER BY updated_at DESC",
                (key.scope_key,),
            ).fetchall()
            for row in scope_rows:
                state = row["state"]
                if state == "uncertain":
                    raise DeliveryUncertain(
                        f"Unresolved uncertain {key.action} operation ({row['idempotency_key']}); "
                        "inspect and resolve before dispatching again."
                    )
                if state == "dispatched":
                    raise SessionBusy(
                        f"Operation already dispatched in recovery cycle {key.recovery_cycle!r}"
                    )
                if state == "accepted":
                    raise IdempotencyAlreadySatisfied(
                        f"Operation already accepted in recovery cycle {key.recovery_cycle!r}",
                        record=_row_to_record(row),
                    )
                if state == "reserved":
                    if UsageLedger._owner_alive(row["owner_pid"], row["owner_created_at"]):
                        raise SessionBusy(
                            f"Operation already reserved by live worker PID {row['owner_pid']}"
                        )
                    db.execute(
                        "UPDATE idempotency_keys SET state='cancelled', owner_pid=NULL, "
                        "owner_created_at=NULL, detail='Reclaimed stale reservation from exited worker', "
                        "updated_at=? WHERE idempotency_key=?",
                        (now, row["idempotency_key"]),
                    )

            existing = db.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                (key.idempotency_key,),
            ).fetchone()
            if existing is not None:
                if existing["state"] in {"rejected", "cancelled"}:
                    db.execute(
                        "UPDATE idempotency_keys SET state='reserved', owner_pid=?, owner_created_at=?, "
                        "native_request_id=CASE WHEN ?!='' THEN ? ELSE native_request_id END, "
                        "one_use_token=CASE WHEN ?!='' THEN ? ELSE one_use_token END, "
                        "detail='', updated_at=? WHERE idempotency_key=?",
                        (
                            identity.pid,
                            identity.created_at,
                            native_request_id,
                            native_request_id,
                            one_use_token,
                            one_use_token,
                            now,
                            key.idempotency_key,
                        ),
                    )
                    updated = db.execute(
                        "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                        (key.idempotency_key,),
                    ).fetchone()
                    return _row_to_record(updated)
                raise SessionBusy(f"Operation key already exists in state {existing['state']!r}")

            db.execute(
                "INSERT INTO idempotency_keys("
                "idempotency_key, scope_key, provider, profile, session_key, recovery_cycle, action, "
                "state, owner_pid, owner_created_at, native_request_id, one_use_token, detail, "
                "created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?, ?, '', ?, ?)",
                (
                    key.idempotency_key,
                    key.scope_key,
                    key.provider,
                    key.profile,
                    key.session_key,
                    key.recovery_cycle,
                    key.action,
                    identity.pid,
                    identity.created_at,
                    native_request_id,
                    one_use_token,
                    now,
                    now,
                ),
            )
            created = db.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                (key.idempotency_key,),
            ).fetchone()
            return _row_to_record(created)

    def mark_dispatched(
        self,
        idempotency_key: str,
        *,
        native_request_id: str = "",
    ) -> IdempotencyRecord:
        """Transition a ``reserved`` record to ``dispatched`` just before external I/O."""
        now = time.time()
        with unified_transaction(self.path) as db:
            row = db.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown idempotency key: {idempotency_key!r}")
            if row["state"] not in {"reserved", "dispatched"}:
                raise ValueError(
                    f"Cannot mark idempotency key dispatched from state {row['state']!r}"
                )
            db.execute(
                "UPDATE idempotency_keys SET state='dispatched', "
                "native_request_id=CASE WHEN ?!='' THEN ? ELSE native_request_id END, "
                "updated_at=? WHERE idempotency_key=?",
                (native_request_id, native_request_id, now, idempotency_key),
            )
            updated = db.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            return _row_to_record(updated)

    def mark_outcome(
        self,
        idempotency_key: str,
        outcome: DeliveryOutcome | str,
        *,
        native_request_id: str = "",
        detail: str = "",
    ) -> IdempotencyRecord:
        """Record the terminal or uncertain outcome for ``idempotency_key``."""
        target_state = _outcome_to_state(outcome)
        now = time.time()
        with unified_transaction(self.path) as db:
            row = db.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown idempotency key: {idempotency_key!r}")
            db.execute(
                "UPDATE idempotency_keys SET state=?, owner_pid=NULL, owner_created_at=NULL, "
                "native_request_id=CASE WHEN ?!='' THEN ? ELSE native_request_id END, "
                "detail=?, updated_at=? WHERE idempotency_key=?",
                (target_state, native_request_id, native_request_id, detail[:4000], now, idempotency_key),
            )
            updated = db.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            return _row_to_record(updated)

    def resolve_uncertain(
        self,
        idempotency_key: str,
        *,
        resolution: str,
        detail: str = "",
    ) -> IdempotencyRecord:
        """Explicitly resolve an ``uncertain`` operation to ``accepted``, ``rejected``, or ``cancelled``."""
        norm = str(resolution or "").strip().lower()
        if norm not in UNCERTAIN_RESOLUTIONS:
            raise ValueError(
                f"Invalid uncertain resolution: {resolution!r} "
                f"(expected one of {', '.join(sorted(UNCERTAIN_RESOLUTIONS))})"
            )
        now = time.time()
        with unified_transaction(self.path) as db:
            row = db.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Unknown idempotency key: {idempotency_key!r}")
            if row["state"] != "uncertain":
                raise ValueError(
                    f"Cannot resolve non-uncertain idempotency key in state {row['state']!r}"
                )
            db.execute(
                "UPDATE idempotency_keys SET state=?, owner_pid=NULL, owner_created_at=NULL, "
                "detail=?, updated_at=? WHERE idempotency_key=?",
                (norm, detail[:4000], now, idempotency_key),
            )
            updated = db.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            return _row_to_record(updated)

    def has_unresolved_uncertain(self, session_key: str, *, action: str | None = None) -> bool:
        """Return True if any unresolved ``uncertain`` record exists for ``session_key`` (and optional ``action``)."""
        with closing(open_recharge_db(self.path)) as db:
            if action is not None:
                row = db.execute(
                    "SELECT 1 FROM idempotency_keys WHERE session_key=? AND action=? AND state='uncertain' LIMIT 1",
                    (session_key, str(action).strip().lower()),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT 1 FROM idempotency_keys WHERE session_key=? AND state='uncertain' LIMIT 1",
                    (session_key,),
                ).fetchone()
            return row is not None

    def get(self, idempotency_key: str) -> IdempotencyRecord | None:
        with closing(open_recharge_db(self.path)) as db:
            row = db.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            return _row_to_record(row) if row is not None else None

    def list_records(
        self,
        session_key: str | None = None,
        state: str | None = None,
    ) -> list[IdempotencyRecord]:
        clauses: list[str] = []
        params: list[object] = []
        if session_key is not None:
            clauses.append("session_key=?")
            params.append(session_key)
        if state is not None:
            clauses.append("state=?")
            params.append(state)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(open_recharge_db(self.path)) as db:
            rows = db.execute(
                f"SELECT * FROM idempotency_keys{where} ORDER BY created_at ASC, idempotency_key ASC",
                params,
            ).fetchall()
            return [_row_to_record(row) for row in rows]
