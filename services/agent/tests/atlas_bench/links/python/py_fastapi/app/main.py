from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import crud
from .database import get_db

app = FastAPI()


@app.get("/users/")
def read_users(skip: int = 0, db: Session = Depends(get_db)):
    return crud.get_users(db, skip=skip)


@app.get("/users/by-email")
def by_email(email: str, db: Session = Depends(get_db)):
    return crud.get_user_by_email(db, email)


@app.post("/users/{user_id}/items/")
def create_item_for_user(user_id: int, title: str, db: Session = Depends(get_db)):
    return crud.create_item(db, owner_id=user_id, title=title)


@app.delete("/users/{user_id}")
def deactivate_user(user_id: int, db: Session = Depends(get_db)):
    crud.deactivate(db, user_id)
    return {"ok": True}


@app.get("/stats")
def stats(db: Session = Depends(get_db)):
    n = db.execute(text("SELECT count(*) FROM audit_events WHERE kind = 'login'")).scalar()
    return {"logins": n}


@app.get("/healthz")
def healthz():
    return {"ok": True}
