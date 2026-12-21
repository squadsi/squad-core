from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/tags")
async def tags():
    return {"success": True, "data": await repo.tags()}
