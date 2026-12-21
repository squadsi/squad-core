class B2BClient:
    def __init__(self, client, base, routes):
        self._client = client
        self._base = base
        self._routes = routes

    def call(self, op):
        return self._client.get(self._base + self._routes[op]).json()
