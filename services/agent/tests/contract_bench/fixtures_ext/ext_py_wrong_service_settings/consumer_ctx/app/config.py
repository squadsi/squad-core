from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    b2b_api_base_url: str = "http://b2b-service:8000"
    v1_api_base_url: str = "http://v1-api:5000"


settings = Settings()
