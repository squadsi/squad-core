from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api")


class CohortOut(BaseModel):
    id: int
    name: str


@router.get("/cohorts", response_model=list[CohortOut])
async def list_cohorts():
    return await repo.all_cohorts()
