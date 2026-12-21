from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/short-courses")
async def list_short_courses():
    return [{"id": 1, "name": "Intro", "description": None}]
