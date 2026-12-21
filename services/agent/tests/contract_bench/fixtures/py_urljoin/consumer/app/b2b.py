from urllib.parse import urljoin

import requests

from app.config import settings


def fetch():
    return requests.get(urljoin(settings.B2B_URL, "/api/short-courses")).json()
