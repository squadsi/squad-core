from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/levels")
async def levels():
    rows = await repo.levels()
    return {"success": True, "data": rows}
