from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/quizzes/{quiz_id}")
async def quiz(quiz_id: int):
    return await repo.quiz(quiz_id)
