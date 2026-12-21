from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/courses/catalog")
async def catalog():
    return []
