from fastapi import APIRouter

router = APIRouter(prefix="/api/items")


@router.patch("/{item_id}")
def update_item(item_id: int, body: dict):
    return {"id": item_id, **body}
