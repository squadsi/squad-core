from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(prefix="/api")


class CouponIn(BaseModel):
    code: str
    percent: int


@router.post("/coupons")
async def create_coupon(body: CouponIn):
    return {"id": await repo.add(body)}
