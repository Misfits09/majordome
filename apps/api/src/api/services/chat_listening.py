"""What a chat listener may fetch of what was posted while nobody listened.

A message is taken once because its delivery is claimed. The releases before claimed nothing, so
what was posted before the first listener that does must never be fetched again.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from sqlalchemy import select

from api.db.models import WebhookDeliveryModel
from api.services.trigger_intake import FIRST_LISTENED, claim_delivery

logger = logging.getLogger(__name__)


async def catch_up_since(db_mgr: Any, org_id: str, platform: str, window_seconds: int) -> int:
    """From when (in milliseconds) a listener that takes over fetches the posts; 0 for none.

    Without a database nothing remembers what was taken, so nothing is fetched."""
    if db_mgr is None:
        return 0
    source = f"chat:{platform}"
    try:
        await claim_delivery(db_mgr, org_id, source, FIRST_LISTENED)
        async with db_mgr.session(tenant_org_id=org_id) as session:
            first = await session.scalar(
                select(WebhookDeliveryModel.created_at).where(
                    WebhookDeliveryModel.org_id == org_id,
                    WebhookDeliveryModel.source == source,
                    WebhookDeliveryModel.delivery_id == FIRST_LISTENED,
                )
            )
    except Exception:
        logger.exception("Missed %s posts are not fetched", platform)
        return 0
    if first is None:
        return 0
    now = int(time.time() * 1000)
    # The second after it: ``created_at`` is in whole seconds.
    return min(now, max(now - window_seconds * 1000, (int(first) + 1) * 1000))
