from fastapi import APIRouter

router = APIRouter(prefix="/api/summary")


@router.get("/{user_id}")
def user_summary(user_id: int):
    return {"user_id": user_id, "courses": 3}
