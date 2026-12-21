from fastapi import APIRouter

router = APIRouter(prefix="/oauth")


@router.post("/register")
def register(body: dict):
    return {"client_id": "c-123"}


@router.post("/token")
def token(body: dict):
    return {"access_token": "t"}
