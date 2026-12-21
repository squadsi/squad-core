from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api")


class SaveBody(BaseModel):
    description: str


@router.post("/courses/{course_id}/generated-content")
async def save_generated(course_id: int, body: SaveBody):
    return {"success": True}
