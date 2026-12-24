"""Changing the status of a map or of its whole set from TSG Lazer.

The same as !map in stable and the panel on the website: the maps are frozen, their requests
closed, the change goes to the Discord bot, the owner of the map and the audit log of the panel.
"""

from __future__ import annotations

import json

import app.state
from app.api.utils import change_bm_status
from app.logging import Ansi
from app.logging import log
from app.objects.beatmap import Beatmap
from app.objects.beatmap import BeatmapSet
from app.repositories import map_requests as map_requests_repo
from app.usecases.notifications import notify_map_status_change
from app.usecases.notifications import rank_type_name


async def change(
    user_id: int, user_name: str, status: int, *, map_id: int | None = None, set_id: int | None = None,
) -> dict[str, object] | None:
    """One difficulty with `map_id`, every one with `set_id`. None when there is no such map."""
    if map_id is not None:
        bmap = await Beatmap.from_bid(map_id)
        if bmap is None:
            return None
        set_id, map_ids = bmap.set_id, [bmap.id]
    else:
        assert set_id is not None
        bmap_set = await BeatmapSet.from_bsid(set_id)
        if bmap_set is None or not bmap_set.maps:
            return None
        map_ids = [bmap.id for bmap in bmap_set.maps]

    changed, failed = [], []
    for id in map_ids:
        result = await change_bm_status(id, status, True)
        if result == "success":
            changed.append(id)
        else:
            log(f"[map-status] map {id} not changed: {result}", Ansi.LYELLOW)
            failed.append(id)

    if changed:
        await map_requests_repo.mark_batch_as_inactive(map_ids=changed)
        await app.state.services.redis.publish(
            "ex:map_status_change",
            json.dumps({
                "map_ids": changed,
                "ranktype": "map" if map_id is not None else "set",
                "type": rank_type_name(status),
                "status": status,
                "user_id": user_id,
                "user_name": user_name,
            }),
        )
        await notify_map_status_change(changed, status, user_id)
        try:
            # written by the website for changes made in the panel
            await app.state.services.database.execute(
                "INSERT INTO sh_audit (action, user_id, target_id, status, reason) "
                "VALUES ('RANK', :user_id, :set_id, :status, :reason)",
                {"user_id": user_id, "set_id": set_id, "status": status,
                 "reason": json.dumps(changed, separators=(",", ":"))},
            )
        except Exception as e:
            log(f"[map-status] not in the audit log: {e!r}", Ansi.LYELLOW)
        log(f"[map-status] {user_name} set {rank_type_name(status)} on {changed}", Ansi.LBLUE)
    return {"set_id": set_id, "changed": changed, "failed": failed}
