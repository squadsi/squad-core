import os

SSO_ISSUER = os.getenv("SSO_ISSUER", "https://sso.example.com")
# Browsers without a token are sent to the standalone login page on the SSO server.
SSO_LOGIN_URL = os.getenv("SSO_LOGIN_URL") or (SSO_ISSUER.rstrip("/") + "/sso-login")
