# type: ignore
# isort: dont-add-imports

from fastapi import APIRouter

from .api import router
from .lazer import router as lazer_router

apiv1_router = APIRouter(tags=["API v1"], prefix="/v1")

apiv1_router.include_router(router)
apiv1_router.include_router(lazer_router)
