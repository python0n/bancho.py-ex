"""Accounts for the lazer gateway (tsg-lazer).

The gateway never sees password hashes and has no database access: it sends
what the player typed (md5, like the stable client) and gets back a few
fields. Not reachable from the internet: nginx adds X-Forwarded-For to
everything it passes on, and requests carrying it are refused here.
"""

from __future__ import annotations

import hashlib
import secrets

from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import status
from fastapi.param_functions import Header
from fastapi.requests import Request
from pydantic import BaseModel
from pydantic import Field

import app.settings
from app.repositories import users as users_repo
from app.usecases import passwords


def only_gateway(
    request: Request,
    x_lazer_key: str | None = Header(None, include_in_schema=False),
) -> None:
    key = app.settings.LAZER_API_KEY
    if (
        not key
        or x_lazer_key is None
        or "x-forwarded-for" in request.headers
        or not secrets.compare_digest(x_lazer_key.encode(), key.encode())
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND)


router = APIRouter(
    prefix="/lazer",
    include_in_schema=False,
    dependencies=[Depends(only_gateway)],
)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password_md5: str = Field(pattern=r"^[0-9a-f]{32}$")
    ip: str | None = Field(None, max_length=64)


class AccountRequest(BaseModel):
    id: int = Field(ge=1, le=2_147_483_647)


def _answer(user: users_repo.User) -> dict[str, object]:
    # changes with the password, so tokens given out before stop working
    digest = hashlib.sha256(b"lazer:" + user["pw_bcrypt"].encode()).digest()
    return {
        "account": {
            "id": user["id"],
            "name": user["name"],
            "priv": int(user["priv"]),
            "country": user["country"],
            "silence_end": user["silence_end"],
            "key_version": int.from_bytes(digest[:4], "big") >> 1,
        },
    }


@router.post("/login")
async def lazer_login(args: LoginRequest) -> dict[str, object]:
    user = await users_repo.fetch_one(name=args.username, fetch_all_fields=True)
    if (
        user is None
        or user["id"] == 1  # the bot
        or not await passwords.verify(
            user["pw_bcrypt"].encode(),
            args.password_md5.encode(),
            scope=passwords.SCOPE_LAZER,
            ip=args.ip,
            account_name=user["name"],
        )
    ):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED)
    return _answer(user)


@router.post("/account")
async def lazer_account(args: AccountRequest) -> dict[str, object]:
    user = await users_repo.fetch_one(id=args.id, fetch_all_fields=True)
    if user is None or user["id"] == 1:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return _answer(user)
