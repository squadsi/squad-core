from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/holidays")
async def holidays():
    rows = await repo.holidays()
    return [{"date": h.date.isoformat(), "name": h.name} for h in rows]
