from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api")


class InfoItem(BaseModel):
    header: str
    body: str


@router.post("/course-info")
async def add_info(item: InfoItem):
    return {"id": await repo.add_info(item)}
