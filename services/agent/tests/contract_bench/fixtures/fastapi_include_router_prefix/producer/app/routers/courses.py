from fastapi import APIRouter

router = APIRouter()


@router.get("/short-courses")
async def list_short_courses():
    return []
