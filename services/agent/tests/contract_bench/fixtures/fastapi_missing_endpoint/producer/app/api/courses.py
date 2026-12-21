from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/courses")
async def list_courses():
    return []
