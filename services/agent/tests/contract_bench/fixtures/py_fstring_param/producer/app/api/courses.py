from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/courses/{course_id}")
async def course_detail(course_id: int):
    return {"id": course_id, "name": "Intro"}
