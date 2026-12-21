class B2BClient:
    LIST_PATH = "/api/short-courses"

    def __init__(self, session, base):
        self._session = session
        self._base = base

    def list(self):
        return self._session.get(self._base + self.LIST_PATH).json()
