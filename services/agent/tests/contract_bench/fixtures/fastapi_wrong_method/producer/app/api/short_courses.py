from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.post("/short-courses")
async def list_short_courses():
    return []
