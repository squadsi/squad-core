from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/short-courses")
async def list_short_courses():
    courses = [{"id": 1, "name": "Intro"}]
    return {"success": True, "data": courses, "message": "ok"}
