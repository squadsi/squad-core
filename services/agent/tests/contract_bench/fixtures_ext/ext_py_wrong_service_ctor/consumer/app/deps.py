from app.clients.certs import CertsClient
from app.settings import settings


def certs_client() -> CertsClient:
    return CertsClient(base_url=settings.lms_api_url)
