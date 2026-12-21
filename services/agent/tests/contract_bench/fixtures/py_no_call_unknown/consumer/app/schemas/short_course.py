from pydantic import BaseModel


class ShortCourseOut(BaseModel):
    id: int
    name: str
