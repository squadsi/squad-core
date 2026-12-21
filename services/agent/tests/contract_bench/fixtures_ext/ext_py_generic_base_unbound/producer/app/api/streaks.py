from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/streaks")
async def streaks():
    return await repo.streaks()
