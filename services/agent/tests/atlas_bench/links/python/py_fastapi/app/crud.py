from sqlalchemy import select, update
from sqlalchemy.orm import Session

from . import models


def get_users(db: Session, skip: int = 0, limit: int = 100):
    return db.query(models.User).offset(skip).limit(limit).all()


def get_user_by_email(db: Session, email: str):
    return db.execute(select(models.User).where(models.User.email == email)).scalar_one_or_none()


def create_item(db: Session, owner_id: int, title: str):
    item = models.Item(owner_id=owner_id)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def deactivate(db: Session, user_id: int):
    db.execute(update(models.User).where(models.User.id == user_id).values(active=False))
    db.commit()
