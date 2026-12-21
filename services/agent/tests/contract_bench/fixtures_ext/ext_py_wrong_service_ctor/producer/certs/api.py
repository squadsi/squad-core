from fastapi import APIRouter

router = APIRouter(prefix="/api")


@router.get("/certificates/{cert_id}")
async def certificate(cert_id: int):
    return await store.get(cert_id)
