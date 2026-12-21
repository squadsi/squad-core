import requests

PARTNERS = "/api/partners"


def partner_names(base):
    payload = requests.get(base + PARTNERS, timeout=5).json()
    if not payload.get("success"):
        raise RuntimeError("partners failed")
    return [p["name"] for p in payload["data"]]
