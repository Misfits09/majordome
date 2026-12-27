"""Spend limits enforced before a model call is made, by reservation.

Checking the ledger before each call and writing it after lets parallel calls all pass the
check and overshoot together. Instead, before a call the gateway reserves its estimated cost
on every limit that applies:

* on PostgreSQL, one transaction runs a conditional ``UPDATE ... WHERE spent + reserved <
  amount RETURNING`` per block limit and writes the reservation; the row lock serialises
  concurrent calls, and a miss rolls everything back and raises ``BudgetExceededError``;
* without a database, the same arithmetic runs under one lock.

A call is admitted while the limit is not reached, so a block limit is overshot by at most one
call: an estimate is only what calls running at once see of each other, never a reason to stop
early. After the call (``settle``) the estimate leaves ``reserved_usd`` and the real cost joins
``spent_usd``. A reservation whose call has not settled after ``STALE_RESERVATION_SECONDS``
(a crash, or a very long answer) is given back by ``release_stale``; if the call does end, its
cost still counts.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from api.db.models import SpendCounterModel, SpendReservationModel
from api.services.spend_history import window_spend
from api.services.spend_limits import (
    AppliedLimit,
    SpendLimit,
    SpendLimitStore,
    applicable,
    describe,
    window,
)
from api.services.usage import UsageLedger
from specifications.interfaces.llm import BudgetExceededError, ModelScope, Reservation

# Limits change rarely and are read before every model call; a short cache keeps that off the
# database. A replica notices an edit within this window (``forget`` clears it at once here).
SETTINGS_TTL_SECONDS = 15.0
STALE_RESERVATION_SECONDS = 15 * 60
# A released reservation is kept this long, so that a call still running can be counted once.
RELEASED_RETENTION_SECONDS = 24 * 60 * 60
# ``amount_usd`` of a reservation whose estimate was already given back.
RELEASED = -1.0

Counter = tuple[str, str, int]  # (limit id, subject key, window start)


@dataclass(frozen=True)
class LimitStatus:
    """How much of one limit this caller has used."""

    limit: SpendLimit
    amount_usd: float
    spent_usd: float
    resets_at: int | None

    @property
    def percent(self) -> float:
        return self.spent_usd / self.amount_usd * 100 if self.amount_usd > 0 else 0.0

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.amount_usd - self.spent_usd)

    @property
    def label(self) -> str:
        return describe(self.limit)

    def payload(self) -> dict[str, Any]:
        return {
            "limit_id": self.limit.id,
            "subject": self.limit.subject_kind,
            "subject_id": self.limit.subject_id or "",
            "period": self.limit.period,
            "mode": self.limit.mode,
            "label": self.label,
            "spent": round(self.spent_usd, 4),
            "amount": round(self.amount_usd, 4),
            "resets_at": self.resets_at,
        }


@dataclass
class BudgetStatus:
    limits: list[LimitStatus]

    def warnings(self) -> list[LimitStatus]:
        return [
            item
            for item in self.limits
            if item.amount_usd > 0 and item.limit.warn_at_percent <= item.percent
        ]

    def tightest(self) -> LimitStatus | None:
        """The limit with the least room left (block limits first)."""
        if not self.limits:
            return None
        return min(self.limits, key=lambda s: (s.limit.mode != "block", s.remaining_usd))


def exceeded(
    item: AppliedLimit, spent: float, held: float, resets_at: int | None
) -> BudgetExceededError:
    used = spent + held
    what = f"${spent:.2f}"
    if held >= 0.005:
        what += f" spent and ${held:.2f} held by calls in progress,"
    when = (
        time.strftime(" It resets at %Y-%m-%d %H:%M UTC.", time.gmtime(resets_at))
        if resets_at
        else ""
    )
    return BudgetExceededError(
        f"Spend limit reached ({describe(item.limit)}): {what} of "
        f"${item.amount_usd:.2f}.{when} An administrator can raise it.",
        scope=describe(item.limit),
        limit_usd=item.amount_usd,
        spent_usd=used,
        limit_id=item.limit.id,
        subject=item.limit.subject_kind,
        period=item.limit.period,
        resets_at=resets_at,
    )


class _MemoryCounters:
    """Counters without a database: the same rule under one lock."""

    def __init__(self) -> None:
        self.values: dict[Counter, list[float]] = {}
        self.reservations: dict[str, tuple[Reservation, int]] = {}
        self.lock = asyncio.Lock()

    def split(self, limit_id: str, key: str, since: int, until: int) -> tuple[float, float]:
        """What is spent and what is held in the window."""
        found = [
            values
            for (lid, k, start), values in self.values.items()
            if lid == limit_id and k == key and since <= start <= until
        ]
        return sum(spent for spent, _ in found), sum(held for _, held in found)

    def used(self, limit_id: str, key: str, since: int, until: int) -> float:
        return sum(self.split(limit_id, key, since, until))

    def give_back(self, reservation: Reservation, actual: float) -> None:
        for counter in reservation.counters:
            values = self.values.setdefault(counter, [0.0, 0.0])
            values[1] = max(0.0, values[1] - max(0.0, reservation.amount_usd))
            values[0] += actual


class BudgetService:
    """Implements ``BudgetGuardProtocol`` over the organization's spend limits."""

    def __init__(
        self, db_mgr: Any, ledger: UsageLedger, store: SpendLimitStore | None = None
    ) -> None:
        self._manager = db_mgr
        self._db: Any = (
            db_mgr if db_mgr is not None and getattr(db_mgr, "session_factory", None) else None
        )
        self._ledger = ledger
        self.store = store or SpendLimitStore(db_mgr)
        self._limits: dict[str, tuple[float, list[SpendLimit]]] = {}
        self._memory = _MemoryCounters()

    async def _org_limits(self, org_id: str) -> list[SpendLimit]:
        cached = self._limits.get(org_id)
        if cached and time.monotonic() - cached[0] < SETTINGS_TTL_SECONDS:
            return cached[1]
        limits = await self.store.list(org_id)
        self._limits[org_id] = (time.monotonic(), limits)
        return limits

    def forget(self, org_id: str) -> None:
        """Drop the cached limits (called when an administrator changes them)."""
        self._limits.pop(org_id, None)

    async def add_limit(self, limit: SpendLimit) -> SpendLimit:
        """Store a new limit, counting what the ledger says was spent in its current window.

        The ledger is read first: a call that reserves on the new limit cannot be in it.
        """
        spent = await window_spend(self._manager, self._ledger, limit)
        created = await self.store.create(limit)
        await self._add_spent(created, spent)
        self.forget(created.org_id)
        return created

    async def _add_spent(self, limit: SpendLimit, spent: dict[tuple[str, int], float]) -> None:
        if self._db is None:
            async with self._memory.lock:
                for (key, start), amount in spent.items():
                    self._memory.values.setdefault((limit.id, key, start), [0.0, 0.0])[0] += amount
            return
        now = int(time.time())
        async with self._db.session(tenant_org_id=limit.org_id) as session:
            for (key, start), amount in spent.items():
                statement = pg_insert(SpendCounterModel).values(
                    limit_id=limit.id,
                    subject_key=key,
                    window_start=start,
                    org_id=limit.org_id,
                    spent_usd=amount,
                    reserved_usd=0.0,
                    updated_at=now,
                )
                await session.execute(
                    statement.on_conflict_do_update(
                        index_elements=["limit_id", "subject_key", "window_start"],
                        set_={"spent_usd": SpendCounterModel.spent_usd + amount},
                    )
                )

    async def applied(self, scope: ModelScope, key_source: str = "platform") -> list[AppliedLimit]:
        return applicable(await self._org_limits(scope.org_id), scope, key_source)

    # -- reservation -------------------------------------------------------------------

    async def reserve(
        self, scope: ModelScope, *, estimate_usd: float, key_source: str
    ) -> Reservation | None:
        applied = await self.applied(scope, key_source)
        if not applied:
            return None
        now = time.time()
        reservation = Reservation(
            id=f"res_{uuid.uuid4().hex[:16]}",
            org_id=scope.org_id,
            amount_usd=max(0.0, float(estimate_usd)),
            counters=(),
        )
        if self._db is None:
            return await self._reserve_in_memory(applied, reservation, now)
        return await self._reserve_in_database(applied, reservation, now)

    async def _reserve_in_memory(
        self, applied: list[AppliedLimit], reservation: Reservation, now: float
    ) -> Reservation:
        async with self._memory.lock:
            counters: list[Counter] = []
            for item in applied:
                span = window(item.limit.period, now)
                spent, held = self._memory.split(
                    item.limit.id, item.subject_key, span.since, span.current
                )
                if item.limit.mode == "block" and spent + held >= item.amount_usd:
                    raise exceeded(item, spent, held, span.resets_at)
                counters.append((item.limit.id, item.subject_key, span.current))
            for counter in counters:
                values = self._memory.values.setdefault(counter, [0.0, 0.0])
                values[1] += reservation.amount_usd
            made = replace(reservation, counters=tuple(counters))
            self._memory.reservations[made.id] = (made, int(now))
            return made

    async def _reserve_in_database(
        self, applied: list[AppliedLimit], reservation: Reservation, now: float
    ) -> Reservation:
        org_id, estimate = reservation.org_id, reservation.amount_usd
        counters: list[Counter] = []
        async with self._db.session(tenant_org_id=org_id) as session:
            for item in applied:
                span = window(item.limit.period, now)
                counter = (item.limit.id, item.subject_key, span.current)
                await session.execute(
                    pg_insert(SpendCounterModel)
                    .values(
                        limit_id=counter[0],
                        subject_key=counter[1],
                        window_start=counter[2],
                        org_id=org_id,
                        spent_usd=0.0,
                        reserved_usd=0.0,
                        updated_at=int(now),
                    )
                    .on_conflict_do_nothing()
                )
                if not await self._take(session, item, counter, span.since, estimate, int(now)):
                    spent, held = await self._split(session, counter, span.since)
                    # Raising inside the session rolls back every reservation of this call.
                    raise exceeded(item, spent, held, span.resets_at)
                counters.append(counter)
            # In the same transaction as the counters: whatever is held can be given back.
            session.add(
                SpendReservationModel(
                    id=reservation.id,
                    org_id=org_id,
                    amount_usd=estimate,
                    counters=[list(c) for c in counters],
                    created_at=int(now),
                )
            )
        return replace(reservation, counters=tuple(counters))

    @staticmethod
    def _row(counter: Counter) -> Any:
        return (
            (SpendCounterModel.limit_id == counter[0])
            & (SpendCounterModel.subject_key == counter[1])
            & (SpendCounterModel.window_start == counter[2])
        )

    async def _take(
        self,
        session: Any,
        item: AppliedLimit,
        counter: Counter,
        since: int,
        estimate: float,
        now: int,
    ) -> bool:
        """Add ``estimate`` to the counter, and for a block limit only while it is not reached.

        Earlier buckets of a rolling window only change on settle, so summing them in the
        condition is safe; the current bucket is the row being locked and re-checked.
        """
        statement = update(SpendCounterModel).where(self._row(counter))
        if item.limit.mode == "block":
            earlier = (
                select(
                    func.coalesce(
                        func.sum(SpendCounterModel.spent_usd + SpendCounterModel.reserved_usd), 0.0
                    )
                )
                .where(
                    SpendCounterModel.limit_id == counter[0],
                    SpendCounterModel.subject_key == counter[1],
                    SpendCounterModel.window_start >= since,
                    SpendCounterModel.window_start < counter[2],
                )
                .scalar_subquery()
            )
            statement = statement.where(
                SpendCounterModel.spent_usd + SpendCounterModel.reserved_usd + earlier
                < item.amount_usd
            )
        result = await session.execute(
            statement.values(
                reserved_usd=SpendCounterModel.reserved_usd + estimate, updated_at=now
            ).returning(SpendCounterModel.limit_id)
        )
        return result.first() is not None

    @staticmethod
    async def _split(session: Any, counter: Counter, since: int) -> tuple[float, float]:
        """What is spent and what is held in the window."""
        row = (
            await session.execute(
                select(
                    func.coalesce(func.sum(SpendCounterModel.spent_usd), 0.0),
                    func.coalesce(func.sum(SpendCounterModel.reserved_usd), 0.0),
                ).where(
                    SpendCounterModel.limit_id == counter[0],
                    SpendCounterModel.subject_key == counter[1],
                    SpendCounterModel.window_start >= since,
                    SpendCounterModel.window_start <= counter[2],
                )
            )
        ).one()
        return float(row[0]), float(row[1])

    async def settle(self, reservation: Reservation, *, actual_usd: float) -> None:
        actual = max(0.0, float(actual_usd))
        if self._db is None:
            async with self._memory.lock:
                found = self._memory.reservations.pop(reservation.id, None)
                if found is not None:
                    self._memory.give_back(found[0], actual)
            return
        async with self._db.session(tenant_org_id=reservation.org_id) as session:
            # The row says what is still held: nothing once the sweeper gave it back.
            held = await session.scalar(
                delete(SpendReservationModel)
                .where(SpendReservationModel.id == reservation.id)
                .returning(SpendReservationModel.amount_usd)
            )
            if held is not None:
                await self._release(session, reservation.counters, max(0.0, held), actual)

    async def _release(
        self, session: Any, counters: tuple[Counter, ...], estimate: float, actual: float
    ) -> None:
        now = int(time.time())
        for counter in counters:
            await session.execute(
                update(SpendCounterModel)
                .where(self._row(counter))
                .values(
                    reserved_usd=func.greatest(SpendCounterModel.reserved_usd - estimate, 0.0),
                    spent_usd=SpendCounterModel.spent_usd + actual,
                    updated_at=now,
                )
            )

    async def release_stale(self, admin_db: Any = None, *, older_than: int | None = None) -> int:
        """Give back what reservations that never settled still hold.

        Crosses tenants, so it runs on the schema-owner connection (``admin_db``), like the
        other sweeps; without a database it sweeps the in-process reservations.
        """
        now = int(time.time())
        cutoff = now - (older_than if older_than is not None else STALE_RESERVATION_SECONDS)
        forgotten = now - RELEASED_RETENTION_SECONDS
        if self._db is None:
            return await self._release_stale_in_memory(cutoff, forgotten)
        manager: Any = admin_db if admin_db is not None else self._db
        async with manager.session() as session:
            rows = (
                await session.scalars(
                    select(SpendReservationModel)
                    .where(
                        SpendReservationModel.created_at < cutoff,
                        SpendReservationModel.amount_usd >= 0,
                    )
                    .with_for_update(skip_locked=True)
                )
            ).all()
            for row in rows:
                counters = tuple((str(a), str(b), int(c)) for a, b, c in row.counters)
                await self._release(session, counters, row.amount_usd, 0.0)
                row.amount_usd = RELEASED
            await session.execute(
                delete(SpendReservationModel).where(
                    SpendReservationModel.created_at < forgotten,
                    SpendReservationModel.amount_usd < 0,
                )
            )
        return len(rows)

    async def _release_stale_in_memory(self, cutoff: int, forgotten: int) -> int:
        async with self._memory.lock:
            released = 0
            for key, (held, at) in list(self._memory.reservations.items()):
                if held.amount_usd >= 0 and at < cutoff:
                    self._memory.give_back(held, 0.0)
                    self._memory.reservations[key] = (replace(held, amount_usd=RELEASED), at)
                    released += 1
                elif held.amount_usd < 0 and at < forgotten:
                    del self._memory.reservations[key]
            return released

    # -- status ------------------------------------------------------------------------

    async def status(self, scope: ModelScope) -> BudgetStatus:
        """Every limit that applies to this caller's next call, with what is used."""
        applied = await self.applied(scope)
        now = time.time()
        found: list[LimitStatus] = []
        for item in applied:
            span = window(item.limit.period, now)
            counter = (item.limit.id, item.subject_key, span.current)
            if self._db is None:
                used = self._memory.used(*counter[:2], span.since, span.current)
            else:
                async with self._db.session(tenant_org_id=scope.org_id) as session:
                    used = sum(await self._split(session, counter, span.since))
            found.append(LimitStatus(item.limit, item.amount_usd, used, span.resets_at))
        return BudgetStatus(found)
