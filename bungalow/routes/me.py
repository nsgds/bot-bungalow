"""Who am I."""

from fastapi import APIRouter

from bungalow.identity import CurrentUser

router = APIRouter(prefix="/api")


@router.get("/me")
async def get_me(identity: CurrentUser) -> dict[str, object]:
    return {
        "uid": identity.uid,
        "username": identity.username,
        "is_admin": identity.is_admin,
    }
