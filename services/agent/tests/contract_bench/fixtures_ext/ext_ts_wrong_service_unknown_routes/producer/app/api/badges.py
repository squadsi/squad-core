from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/badges")
async def badges():
    return await repo.badges()
