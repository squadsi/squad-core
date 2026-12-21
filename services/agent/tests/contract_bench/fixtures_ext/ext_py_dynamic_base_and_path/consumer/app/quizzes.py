import requests


def fetch(base, route_name, **params):
    path = ROUTES_FROM_SERVER[route_name].format(**params)
    return requests.get(base + path, timeout=5).json()
