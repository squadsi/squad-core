from fastapi import FastAPI

from app.routers import courses

app = FastAPI()
app.include_router(courses.router, prefix="/api")
