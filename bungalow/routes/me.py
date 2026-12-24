"""Who am I, and which modes are on."""

from fastapi import APIRouter

from bungalow import modes
from bungalow.db import DbConnection
from bungalow.identity import CurrentUser

router = APIRouter(prefix="/api")


@router.get("/me")
async def get_me(identity: CurrentUser, db: DbConnection) -> dict[str, object]:
    """``{uid, username, is_admin, may_create_projects, modes: {project}}``.
    ``may_create_projects`` is the ``BUNGALOW_PROJECTS_GROUP`` result alone;
    creating a project needs it and ``modes.project`` both."""
    return {
        "uid": identity.uid,
        "username": identity.username,
        "is_admin": identity.is_admin,
        "may_create_projects": identity.may_create_projects,
        "modes": await modes.current(db),
    }
