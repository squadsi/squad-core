from fastapi import APIRouter

router = APIRouter()
admin = APIRouter(prefix="/admin")


@router.put("/items/{item_id}")
def update_item(item_id: int):
    return {}


@admin.delete("/items/{item_id}")
def purge_item(item_id: int):
    return {}


def export_items():
    return []


router.add_api_route("/items/export", export_items, methods=["GET"])
router.include_router(admin)
