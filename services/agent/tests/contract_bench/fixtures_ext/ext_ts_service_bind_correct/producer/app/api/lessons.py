from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/lessons/{lesson_id}")
async def lesson(lesson_id: int):
    return await repo.lesson(lesson_id)
