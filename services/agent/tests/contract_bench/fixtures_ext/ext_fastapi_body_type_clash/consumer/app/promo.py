import requests

COUPONS = "/api/coupons"


def create_welcome_coupon(base):
    return requests.post(base + COUPONS, json={"code": 2024, "percent": 15}, timeout=5).json()
