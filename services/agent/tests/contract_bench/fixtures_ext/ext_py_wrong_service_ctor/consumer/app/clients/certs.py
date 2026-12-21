import httpx


class CertsClient:
    def __init__(self, base_url: str):
        self._base = base_url

    async def get_certificate(self, cert_id: int):
        async with httpx.AsyncClient() as c:
            r = await c.get(f"{self._base}/api/certificates/{cert_id}")
            return r.json()
