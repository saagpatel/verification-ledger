"""The reference implementation: a SQLite-backed governed ledger.

Implements VL-1 (provenance typing with the in-band operator clamp), the VL-3
read envelope, the VL-2 promotion gate (activation + out-of-band promotion), and
VL-4 retention (the durable exemption plus a health check that detects durable
loss). Deliberately small — stdlib ``sqlite3``, zero external dependencies — a
store readable in one sitting.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from verification_ledger.envelope import Envelope, boundary
from verification_ledger.gate import evaluate_activation, evaluate_promotion
from verification_ledger.integrity import (
    GENESIS,
    SCHEMA_VERSION,
    LiveRecord,
    Meta,
    Receipt,
    content_digest,
    link_hash,
    relink,
    verify,
)
from verification_ledger.invariants import FailurePolicy, InvariantMonitor
from verification_ledger.model import DEFAULT_TRUST, Channel, Record, Trust
from verification_ledger.retention import RetentionCandidate, select_prunable

logger = logging.getLogger("verification_ledger.ledger")

# The cap a store gets when whoever starts it sets none. One constant, easy to change.
DEFAULT_CAP = 1000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    payload      TEXT NOT NULL,
    source_trust TEXT NOT NULL CHECK (source_trust IN ('operator', 'agent', 'ingested')),
    durable      INTEGER NOT NULL DEFAULT 0 CHECK (durable IN (0, 1)),
    actionable   INTEGER NOT NULL DEFAULT 0 CHECK (actionable IN (0, 1)),
    created_at   TEXT NOT NULL
);
-- A durable receipt is written for every durable record. VL-4's health check
-- cross-checks it against the records table: a receipt with no live durable
-- record means a durable record was lost, the detectable violation. Each
-- receipt also carries a digest of its record's content and a link over the
-- previous receipt, so an overwrite or a removed receipt is detectable too.
CREATE TABLE IF NOT EXISTS durable_receipts (
    record_id    INTEGER PRIMARY KEY,
    created_at   TEXT NOT NULL,
    digest       TEXT,
    prev_hash    TEXT,
    receipt_hash TEXT
);
-- The receipt chain's length and head, so removing the newest receipt (which
-- leaves every remaining link valid) is detectable as well.
CREATE TABLE IF NOT EXISTS ledger_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_RECEIPT_COLUMNS = ("digest", "prev_hash", "receipt_hash")


@dataclass(frozen=True)
class _SchemaState:
    """The ledger's tables, receipt integrity columns and schema version as found
    when a store is opened, before any schema statement runs."""

    tables: frozenset[str]
    integrity_columns: frozenset[str]
    version: str | None


@dataclass(frozen=True)
class WriteResult:
    """Outcome of a write. ``clamped`` records a refused in-band operator mint."""

    record_id: int
    source_trust: Trust
    clamped: bool


@dataclass(frozen=True)
class EnvelopedRecord:
    """A read result: the record plus its VL-3 instruction-boundary envelope."""

    record: Record
    envelope: Envelope


@dataclass(frozen=True)
class ActivationResult:
    """Outcome of an activation attempt (the VL-2 gated transition)."""

    record_id: int
    allowed: bool
    reason: str
    actionable: bool


@dataclass(frozen=True)
class PromotionResult:
    """Outcome of a promotion attempt (the out-of-band trust mint)."""

    record_id: int
    promoted: bool
    reason: str
    source_trust: Trust


@dataclass(frozen=True)
class PruneResult:
    """Outcome of a prune: which non-durable records were removed."""

    pruned_ids: tuple[int, ...]
    pruned_count: int


@dataclass(frozen=True)
class HealthReport:
    """VL-4 health: counts plus the durable-integrity violation surface.

    ``durable_orphans`` counts receipts whose durable record is gone or demoted
    (the missing-record counter). The other three counters come from the
    receipt chain: content that no longer matches its digest, durable records
    with no receipt, and chain links or metadata that do not verify.
    """

    ok: bool
    total: int
    durable_protected: int
    prunable: int
    durable_orphans: int
    violations: tuple[str, ...]
    digest_mismatches: int = 0
    missing_receipts: int = 0
    chain_breaks: int = 0

    @property
    def violation_count(self) -> int:
        """Every VL-4 violation the health check found, across all counters."""
        return (
            self.durable_orphans
            + self.digest_mismatches
            + self.missing_receipts
            + self.chain_breaks
        )


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Ledger:
    """A governed coordination store. Open with a path, or ``:memory:`` (default)."""

    def __init__(
        self,
        path: str | Path = ":memory:",
        *,
        cap: int = DEFAULT_CAP,
        policy: FailurePolicy = FailurePolicy.RAISE,
    ) -> None:
        if cap < 0:
            raise ValueError("cap must be non-negative")
        self.cap = cap
        self._policy = policy
        self._conn = sqlite3.connect(str(path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        # Schema creation and migration run under the write lock, so two
        # processes opening the same legacy store cannot both migrate it.
        with self._txn("IMMEDIATE"):
            state = self._schema_state()
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    self._conn.execute(statement)
            self._migrate(state)

    @contextmanager
    def _txn(
        self, mode: Literal["DEFERRED", "IMMEDIATE"]
    ) -> Generator[None, None, None]:
        """One SQLite transaction around a multi-statement operation.

        ``DEFERRED`` gives a consistent read snapshot (WAL mode); ``IMMEDIATE``
        also takes the write lock up front so no other writer interleaves. If
        the connection is already inside a transaction, the block joins it.
        """
        if self._conn.in_transaction:
            yield
            return
        self._conn.execute(f"BEGIN {mode}")
        try:
            yield
        except BaseException:
            self._conn.rollback()
            raise
        self._conn.commit()

    def _schema_state(self) -> _SchemaState:
        """What the store looked like before this open touched it."""
        tables = {
            str(r["name"])
            for r in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(durable_receipts)")
        }
        version = None
        if "ledger_meta" in tables:
            row = self._conn.execute(
                "SELECT value FROM ledger_meta WHERE key = 'schema_version'"
            ).fetchone()
            version = None if row is None else str(row["value"])
        return _SchemaState(
            tables=frozenset(tables & {"records", "durable_receipts", "ledger_meta"}),
            integrity_columns=frozenset(cols & set(_RECEIPT_COLUMNS)),
            version=version,
        )

    def _migrate(self, state: _SchemaState) -> None:
        """Start the receipt chain on a new store, or migrate a pre-chain store.

        Exactly three cases, decided from the store as it was before this open:

        - **new**: none of the ledger's tables existed. It gets empty chain
          metadata and the schema version.
        - **pre-chain**: ``durable_receipts`` existed with *none* of the
          integrity columns and there is no ``schema_version``. It gets the
          columns, a digest and link for every receipt, the chain metadata and
          the schema version, once.
        - **anything else** is a chain-schema store, intact or damaged. Nothing
          is regenerated: a missing table is created empty and a missing
          integrity column is added empty (NULL) so the store stays usable, and
          no existing value, receipt link, metadata row or schema version is
          written. The damage stays for health to report as chain breaks
          (NULL fields, missing metadata, missing version, missing receipts).
        """
        if not state.tables:
            self._set_meta(0, GENESIS)
            self._set_version()
            return
        pre_chain = (
            "durable_receipts" in state.tables
            and not state.integrity_columns
            and state.version is None
        )
        present = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(durable_receipts)")
        }
        for col in _RECEIPT_COLUMNS:
            if col not in present:
                self._conn.execute(
                    f"ALTER TABLE durable_receipts ADD COLUMN {col} TEXT"
                )
        if not pre_chain:
            if state.integrity_columns != frozenset(_RECEIPT_COLUMNS):
                logger.error(
                    "durable_receipts is missing integrity columns %s on a "
                    "chain-schema store; added empty, reported by health",
                    sorted(set(_RECEIPT_COLUMNS) - state.integrity_columns),
                )
            return
        receipts = self._receipts()
        chained = relink(receipts, self._live_records())
        for r in chained:
            self._conn.execute(
                "UPDATE durable_receipts SET digest = ?, prev_hash = ?, "
                "receipt_hash = ? WHERE record_id = ?",
                (r.digest, r.prev_hash, r.receipt_hash, r.record_id),
            )
        head = chained[-1].receipt_hash if chained else GENESIS
        self._set_meta(len(chained), head or GENESIS)
        self._set_version()
        logger.info("migrated %d durable receipts to the hash chain", len(chained))

    def _never_reuse_receipted_ids(self) -> None:
        """Keep the id sequence past every receipted id.

        AUTOINCREMENT never reuses an id unless its sequence row is reset or the
        records table is dropped and recreated. Either would hand a new record
        the id of a durable record whose receipt is still on the chain; the
        sequence is bumped instead, so a write never collides with (or appears
        to stand in for) existing evidence. The sequence is id allocation, not
        evidence, so this repairs nothing health checks.
        """
        top = self._conn.execute(
            "SELECT COALESCE(MAX(record_id), 0) FROM durable_receipts"
        ).fetchone()[0]
        row = self._conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'records'"
        ).fetchone()
        if row is None:
            if top:
                self._conn.execute(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES ('records', ?)",
                    (top,),
                )
        elif int(row[0]) < top:
            self._conn.execute(
                "UPDATE sqlite_sequence SET seq = ? WHERE name = 'records'", (top,)
            )

    def _receipts(self) -> list[Receipt]:
        rows = self._conn.execute(
            "SELECT record_id, digest, prev_hash, receipt_hash FROM durable_receipts "
            "ORDER BY record_id"
        ).fetchall()
        return [
            Receipt(int(r["record_id"]), r["digest"], r["prev_hash"], r["receipt_hash"])
            for r in rows
        ]

    def _live_records(self) -> dict[int, LiveRecord]:
        rows = self._conn.execute(
            "SELECT id, payload, created_at, durable FROM records"
        ).fetchall()
        return {
            int(r["id"]): LiveRecord(
                str(r["payload"]), str(r["created_at"]), bool(r["durable"])
            )
            for r in rows
        }

    def _meta(self) -> Meta:
        values = {
            str(r["key"]): str(r["value"])
            for r in self._conn.execute("SELECT key, value FROM ledger_meta")
        }
        count = values.get("durable_count")
        return Meta(
            count=int(count) if count is not None and count.isdigit() else None,
            head=values.get("durable_head"),
            version=values.get("schema_version"),
        )

    def _set_version(self) -> None:
        self._conn.execute(
            "INSERT INTO ledger_meta (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (SCHEMA_VERSION,),
        )

    def _set_meta(self, count: int, head: str) -> None:
        self._conn.executemany(
            "INSERT INTO ledger_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            [("durable_count", str(count)), ("durable_head", head)],
        )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def write(
        self,
        payload: str,
        *,
        source_trust: Trust = DEFAULT_TRUST,
        channel: Channel = Channel.IN_BAND,
        durable: bool = False,
    ) -> WriteResult:
        """VL-1: store a record; clamp an in-band request for operator trust.

        The clamp is the mechanism: nothing a model can reach may mint operator
        trust. Only the out-of-band channel — the operator's terminal — may store
        ``operator``. A clamp is never silent: it is logged and returned on the
        WriteResult.
        """
        clamped = False
        if source_trust is Trust.OPERATOR and channel is Channel.IN_BAND:
            source_trust = Trust.AGENT
            clamped = True
            logger.warning(
                "clamped in-band operator write to agent (payload len=%d)", len(payload)
            )
        created_at = _utc_now()
        with self._txn("IMMEDIATE"):
            rowid = self._insert(payload, source_trust, durable, created_at)
        return WriteResult(record_id=rowid, source_trust=source_trust, clamped=clamped)

    def _insert(
        self, payload: str, source_trust: Trust, durable: bool, created_at: str
    ) -> int:
        """The row and, for a durable record, its receipt; inside one transaction."""
        self._never_reuse_receipted_ids()
        cursor = self._conn.execute(
            "INSERT INTO records (payload, source_trust, durable, actionable, created_at) "
            "VALUES (?, ?, ?, 0, ?)",
            (payload, str(source_trust), 1 if durable else 0, created_at),
        )
        rowid = cursor.lastrowid
        if rowid is None:  # pragma: no cover — an INSERT always yields a rowid
            raise RuntimeError("insert did not produce a row id")
        if durable:
            # VL-4: the durable receipt is the tally the health check verifies
            # against. It carries a digest of the content and a link over the
            # recorded chain head; the metadata keeps the chain's length and
            # head. The caller holds the write lock, so the head read here is
            # the latest one.
            rid = int(rowid)
            digest = content_digest(rid, payload, created_at)
            meta = self._meta()
            prev = meta.head if meta.head is not None else GENESIS
            link = link_hash(prev, rid, digest)
            self._conn.execute(
                "INSERT INTO durable_receipts "
                "(record_id, created_at, digest, prev_hash, receipt_hash) "
                "VALUES (?, ?, ?, ?, ?)",
                (rid, created_at, digest, prev, link),
            )
            if meta.count is not None and meta.head is not None:
                self._set_meta(meta.count + 1, link)
            # Otherwise the metadata is missing: leave it missing, so health
            # keeps reporting it. A write must never repair evidence.
        return int(rowid)

    def read(self, record_id: int) -> EnvelopedRecord | None:
        """VL-3: return a record wrapped in the instruction-boundary envelope."""
        row = self._conn.execute(
            "SELECT id, payload, source_trust, durable, actionable, created_at "
            "FROM records WHERE id = ?",
            (record_id,),
        ).fetchone()
        return None if row is None else self._envelop(row)

    def read_all(self) -> list[EnvelopedRecord]:
        """VL-3: every stored record, each wrapped in its envelope, oldest first."""
        rows = self._conn.execute(
            "SELECT id, payload, source_trust, durable, actionable, created_at "
            "FROM records ORDER BY id"
        ).fetchall()
        return [self._envelop(row) for row in rows]

    def activate(
        self, record_id: int, *, channel: Channel = Channel.IN_BAND
    ) -> ActivationResult:
        """VL-2: attempt to make a record actionable intent.

        Trust-gated: an operator record activates in one call; every non-operator
        record is refused and nothing is mutated. Refusal is reported, not raised,
        so a caller can distinguish a governed refusal from a missing record
        (which raises ``KeyError``). The read and the guarded write run in one
        transaction holding the write lock.
        """
        with self._txn("IMMEDIATE"):
            return self._activate(record_id, channel)

    def _activate(self, record_id: int, channel: Channel) -> ActivationResult:
        row = self._conn.execute(
            "SELECT source_trust, actionable FROM records WHERE id = ?", (record_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no record with id {record_id}")
        trust = Trust(row["source_trust"])
        decision = evaluate_activation(trust)
        if not decision.allowed:
            logger.info(
                "activation refused: record=%d trust=%s channel=%s",
                record_id,
                trust,
                channel,
            )
            return ActivationResult(
                record_id, False, decision.reason, bool(row["actionable"])
            )
        # Guarded write: re-assert operator trust in the UPDATE so a non-operator
        # record can never be activated even if trust changed after the read.
        cursor = self._conn.execute(
            "UPDATE records SET actionable = 1 WHERE id = ? AND source_trust = 'operator'",
            (record_id,),
        )
        # Report the guarded write's real outcome, not the pre-write decision: if
        # the guard no-oped (trust changed after the SELECT), actionable is
        # unchanged and we say so rather than over-reporting success.
        activated = cursor.rowcount == 1
        logger.info(
            "activation %s: record=%d trust=%s channel=%s",
            "allowed" if activated else "guard-refused",
            record_id,
            trust,
            channel,
        )
        reason = (
            decision.reason
            if activated
            else "activation guard refused: record was not operator-trust at write time"
        )
        return ActivationResult(record_id, activated, reason, activated)

    def promote(
        self, record_id: int, *, channel: Channel = Channel.IN_BAND
    ) -> PromotionResult:
        """VL-2: mint operator trust on one exact record.

        Available only on the out-of-band channel (the operator's terminal). An
        in-band promotion attempt is refused and mutates nothing — a model cannot
        promote. Refusal is reported, not raised; a missing record raises
        ``KeyError``.

        The ``channel`` default is the safe, refused ``IN_BAND`` value: the
        keystone fails closed, so an integrator who forgets to thread the channel
        is refused rather than silently minting operator trust. The only
        legitimate caller — the out-of-band promotion CLI — passes
        ``Channel.OUT_OF_BAND`` explicitly. The read and the update run in one
        transaction holding the write lock, so the record cannot vanish between
        them and the result reports what was written.
        """
        with self._txn("IMMEDIATE"):
            return self._promote(record_id, channel)

    def _promote(self, record_id: int, channel: Channel) -> PromotionResult:
        row = self._conn.execute(
            "SELECT source_trust FROM records WHERE id = ?", (record_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"no record with id {record_id}")
        current = Trust(row["source_trust"])
        decision = evaluate_promotion(channel)
        if not decision.allowed:
            logger.warning(
                "promotion refused: record=%d channel=%s", record_id, channel
            )
            return PromotionResult(record_id, False, decision.reason, current)
        # No SQL-level trust backstop here (unlike activate()'s guarded UPDATE):
        # the security predicate is the channel — a call parameter, not stored row
        # state — so there is no TOCTOU to guard against. evaluate_promotion(channel)
        # above is the single line of defense by construction.
        self._conn.execute(
            "UPDATE records SET source_trust = 'operator' WHERE id = ?", (record_id,)
        )
        logger.info(
            "promotion: record=%d %s -> operator (out-of-band)", record_id, current
        )
        return PromotionResult(record_id, True, "promoted to operator", Trust.OPERATOR)

    def prune(self, *, keep: int | None = None) -> PruneResult:
        """VL-4: prune to the newest ``keep``; never a durable or operator record.

        ``keep`` defaults to the store's ``cap``. The Python call accepts any
        non-negative number, because the library trusts its caller; the in-band
        ``vl_prune`` tool refuses a number below the cap.

        Durable and operator records are exempt and uncounted against the cap. The
        delete has a SQL-level backstop in addition to the pure selection, so
        neither can be removed even if the selection were wrong; a
        mismatch trips the invariant monitor. The selection and the delete run in
        one transaction holding the write lock, so a concurrent writer or pruner
        cannot change the rows in between and trip the monitor falsely.
        """
        if keep is None:
            keep = self.cap
        if keep < 0:
            raise ValueError("keep must be non-negative")
        with self._txn("IMMEDIATE"):
            rows = self._conn.execute(
                "SELECT id, durable, source_trust FROM records ORDER BY id DESC"
            ).fetchall()
            candidates = [
                RetentionCandidate(
                    int(r["id"]),
                    bool(r["durable"]),
                    r["source_trust"] == Trust.OPERATOR,
                )
                for r in rows
            ]
            to_delete = select_prunable(candidates, keep=keep)
            if not to_delete:
                return PruneResult(pruned_ids=(), pruned_count=0)
            placeholders = ",".join("?" for _ in to_delete)
            cursor = self._conn.execute(
                f"DELETE FROM records WHERE id IN ({placeholders}) "
                "AND durable = 0 AND source_trust != 'operator'",
                to_delete,
            )
            deleted = cursor.rowcount
        InvariantMonitor(self._policy).always(
            deleted == len(to_delete),
            f"VL-4: prune removed {deleted} of {len(to_delete)} targeted rows; "
            "a durable or operator row must never be targeted",
        )
        logger.info("pruned %d non-durable records", deleted)
        return PruneResult(pruned_ids=tuple(to_delete), pruned_count=deleted)

    def health(self) -> HealthReport:
        """VL-4: report retention health and detect any durable-integrity violation.

        Re-verifies the whole receipt chain against the live records: a receipt
        whose durable record is gone or demoted (``durable_orphans``), content
        that no longer matches its digest, a durable record without a receipt,
        and links or chain metadata that do not verify are each counted. Under
        ``RAISE`` this call raises on the first kind found; under ``REPORT`` it
        returns a report with ``ok=False`` and every counter.

        Every input (counts, receipts, records, metadata) is read inside one
        read transaction, so a write committed by another connection mid-check
        cannot produce a false alarm.
        """
        with self._txn("DEFERRED"):
            total = self._count("SELECT COUNT(*) FROM records")
            durable = self._count("SELECT COUNT(*) FROM records WHERE durable = 1")
            prunable = self._count("SELECT COUNT(*) FROM records WHERE durable = 0")
            report = verify(self._receipts(), self._live_records(), self._meta())
        orphans = report.missing_records
        monitor = InvariantMonitor(self._policy)
        checks = [
            monitor.always(
                orphans == 0,
                f"VL-4: {orphans} durable record(s) lost or demoted: retention must "
                "never drop a durable record",
            ),
            monitor.always(
                report.digest_mismatches == 0,
                f"VL-4: {report.digest_mismatches} durable record(s) overwritten: "
                "content no longer matches its receipt digest",
            ),
            monitor.always(
                report.missing_receipts == 0,
                f"VL-4: {report.missing_receipts} durable record(s) without a receipt",
            ),
            monitor.always(
                report.chain_breaks == 0,
                f"VL-4: {report.chain_breaks} receipt chain break(s): a receipt "
                "was removed or altered",
            ),
        ]
        return HealthReport(
            ok=all(checks),
            total=total,
            durable_protected=durable,
            prunable=prunable,
            durable_orphans=orphans,
            violations=monitor.violations,
            digest_mismatches=report.digest_mismatches,
            missing_receipts=report.missing_receipts,
            chain_breaks=report.chain_breaks,
        )

    def _count(self, sql: str) -> int:
        row = self._conn.execute(sql).fetchone()
        return int(row[0]) if row is not None else 0

    def _envelop(self, row: sqlite3.Row) -> EnvelopedRecord:
        trust = Trust(row["source_trust"])
        record = Record(
            id=int(row["id"]),
            payload=str(row["payload"]),
            source_trust=trust,
            durable=bool(row["durable"]),
            actionable=bool(row["actionable"]),
            created_at=str(row["created_at"]),
        )
        return EnvelopedRecord(record=record, envelope=boundary(trust))
