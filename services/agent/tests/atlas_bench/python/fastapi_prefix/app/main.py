from fastapi import FastAPI

from app.routers import items, users

app = FastAPI(title="svc")
app.include_router(users.router, prefix="/api/v1")
app.include_router(items.router, prefix="/api/v1", tags=["items"])


@app.get("/health")
async def health():
    return {"ok": True}
