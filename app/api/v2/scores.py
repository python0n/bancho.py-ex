"""bancho.py's v2 apis for interacting with scores"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi import Depends
from fastapi import status
from fastapi.param_functions import Query

from app.api.keys import sees_cheats
from app.api.v2.common import responses
from app.api.v2.common.responses import Failure
from app.api.v2.common.responses import Success
from app.api.v2.models.scores import MarkedScore
from app.api.v2.models.scores import Score
from app.constants.gamemodes import GameMode
from app.constants.privileges import Privileges
from app.repositories import scores as scores_repo
from app.repositories import users as users_repo
from app.usecases.lazer_marks import fetch_lazer_marks

router = APIRouter()


@router.get("/scores")
async def get_all_scores(
    map_md5: str | None = None,
    mods: int | None = None,
    status: int | None = None,
    mode: int | None = None,
    user_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    cheats: bool = Depends(sees_cheats),
) -> Success[list[Score]] | Failure:
    scores = await scores_repo.fetch_many(
        map_md5=map_md5,
        mods=mods,
        status=status,
        mode=mode,
        user_id=user_id,
        page=page,
        page_size=page_size,
        hide_restricted=True,
        hide_cheats=not cheats,
    )
    total_scores = await scores_repo.fetch_count(
        map_md5=map_md5,
        mods=mods,
        status=status,
        mode=mode,
        user_id=user_id,
        hide_restricted=True,
        hide_cheats=not cheats,
    )

    response = [Score.from_mapping(rec) for rec in scores]
    if cheats:
        marks = await fetch_lazer_marks(rec["id"] for rec in scores)
        response = [
            MarkedScore.from_mapping({**rec, "lazer": marks.get(rec["id"])}) for rec in scores
        ]

    return responses.success(
        content=response,
        meta={
            "total": total_scores,
            "page": page,
            "page_size": page_size,
        },
    )


@router.get("/scores/{score_id}")
async def get_score(
    score_id: int,
    cheats: bool = Depends(sees_cheats),
) -> Success[Score] | Failure:
    data = await scores_repo.fetch_one(id=score_id)
    if data is not None and GameMode(data["mode"]).is_cheat and not cheats:
        data = None
    if data is not None:
        # scores of restricted accounts do not exist for this public api
        owner = await users_repo.fetch_one(id=data["userid"])
        if owner is None or not owner["priv"] & Privileges.UNRESTRICTED:
            data = None

    if data is None:
        return responses.failure(
            message="Score not found.",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    response = Score.from_mapping(data)
    if cheats:
        marks = await fetch_lazer_marks([score_id])
        response = MarkedScore.from_mapping({**data, "lazer": marks.get(score_id)})
    return responses.success(response)
