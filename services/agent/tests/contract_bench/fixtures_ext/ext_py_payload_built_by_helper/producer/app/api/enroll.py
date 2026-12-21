from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api")


class EnrollIn(BaseModel):
    student_id: int
    course_id: int


@router.post("/enrollments")
async def enroll(body: EnrollIn):
    return {"id": await repo.enroll(body)}
