"""What a run's deliveries came to, and the run's status with them.

A delivery is retried long after its run ended. Each time one is over, the run is brought up to
date from the stored deliveries, under the run's row lock: a retry on another replica and the
run's own settling then cannot write each other's older view over the newer one.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from sqlalchemy import select

from api.db.models import MissionDeliveryModel, MissionRunModel
from api.services.mission_records import RunStore

# The statuses that only say what became of a run's deliveries; any other is left alone.
_BY_DELIVERIES = ("completed", "delivered", "delivery_failed")


def status_of(results: list[dict[str, str]]) -> str:
    """The status of a run that worked, from what became of its deliveries."""
    sent = [r for r in results if r["status"] != "skipped"]
    if not sent:
        return "completed"
    if all(r["status"] == "delivered" for r in sent):
        return "delivered"
    if any(r["status"] == "pending" for r in sent):
        return "completed"
    return "delivery_failed"


def outcome_of(row: dict[str, Any]) -> dict[str, str]:
    """One stored delivery as its run lists it. One that was sent but is not what the run was
    asked for (a check reporting failure for a verdict it never got) counts as failed."""
    status, error = str(row["status"]), str(row["last_error"])
    if status == "delivered" and (shortfall := row["payload"].get("shortfall")):
        status, error = "failed", str(shortfall)
    return {"kind": str(row["kind"]), "status": status, "error": error}


def _revised(
    status: str, listed: list[dict[str, str]], rows: list[dict[str, Any]]
) -> tuple[str, list[dict[str, str]]]:
    stored = {str(row["kind"]): outcome_of(row) for row in rows}
    deliveries = [{**one, **stored.get(one["kind"], {})} for one in listed]
    return (status_of(deliveries) if status in _BY_DELIVERIES else status), deliveries


async def reconcile(
    db_mgr: Any, memory_rows: list[dict[str, Any]], org_id: str, run_id: str
) -> bool:
    """Bring an ended run up to date with its stored deliveries (``memory_rows`` without a
    database). ``True`` when that is what made it ``delivery_failed``."""
    if db_mgr is None:
        held = RunStore._MEMORY.get(run_id)
        if held is None or held[0].org_id != org_id or held[0].status == "running":
            return False
        run = held[0]
        rows = [row for row in memory_rows if row["run_id"] == run_id]
        status, deliveries = _revised(run.status, list(run.deliveries), rows)
        RunStore._MEMORY[run_id] = (
            replace(run, status=status, deliveries=tuple(deliveries)),
            held[1],
        )
        return status == "delivery_failed" != run.status
    async with db_mgr.session(tenant_org_id=org_id) as session:
        stored = await session.get(MissionRunModel, run_id, with_for_update=True)
        if stored is None or stored.org_id != org_id or stored.status == "running":
            return False
        model = MissionDeliveryModel
        found = await session.execute(
            select(model.kind, model.status, model.last_error, model.payload).where(
                model.run_id == run_id, model.org_id == org_id
            )
        )
        before = str(stored.status)
        status, deliveries = _revised(
            before, list(stored.deliveries or []), [dict(row._mapping) for row in found]
        )
        stored.status, stored.deliveries = status, deliveries
        return status == "delivery_failed" != before
