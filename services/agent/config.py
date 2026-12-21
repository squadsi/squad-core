"""
config.py — Single source of truth for all Squad environment variables.

Rules:
- Every env var is defined here. Nowhere else should call os.getenv() for
  config values — import from this module instead.
- Required vars raise a loud error on startup if missing.
- No defaults that hide misconfiguration in production.

Usage:
    from config import cfg
    print(cfg.database_url)
    print(cfg.anthropic_api_key)
"""
import os
import sys


def _require(name: str) -> str:
    """Read a required env var. Raises on startup if missing or empty."""
    val = os.getenv(name, "").strip()
    if not val:
        print(f"[config] FATAL: required env var '{name}' is not set.", file=sys.stderr)
        _MISSING.append(name)
    return val


def _optional(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


_MISSING: list[str] = []




class _Config:
    # ── Database ──────────────────────────────────────────────────────
    database_url:    str = ""
    db_host:         str = ""
    db_port:         str = "5432"
    db_name:         str = ""
    db_user:         str = ""
    db_password:     str = ""
    db_sslmode:      str = "require"

    # ── AI Models ────────────────────────────────────────────────────
    anthropic_api_key: str = ""
    google_api_key:    str = ""
    openai_api_key:    str = ""
    primary_model:     str = "anthropic"

    # ── GitHub ───────────────────────────────────────────────────────
    github_token:               str = ""
    github_app_id:              str = ""
    github_app_name:            str = ""
    github_app_client_id:       str = ""
    github_app_client_secret:   str = ""
    github_app_private_key:     str = ""
    github_app_webhook_secret:  str = ""
    github_webhook_secret:      str = ""

    # ── Internal Security ────────────────────────────────────────────
    internal_wa_secret: str = ""
    admin_web_token:    str = ""

    # ── Services ─────────────────────────────────────────────────────
    base_url:             str = ""
    app_url:              str = ""

    # ── CORS — never defaults to wildcard ────────────────────────────
    cors_origins_raw: str = ""

    # ── Tuning ───────────────────────────────────────────────────────
    rate_limit_per_min: int = 20
    dev_hourly_rate:    int = 50
    jira_poll_minutes:  int = 15
    data_path:          str = "./data"

    # ── Google OAuth ─────────────────────────────────────────────────
    google_client_id:     str = ""
    google_client_secret: str = ""

    # ── AWS ──────────────────────────────────────────────────────────
    aws_access_key_id:     str = ""
    aws_secret_access_key: str = ""
    aws_region:            str = "us-east-1"

    # ── Google Drive ─────────────────────────────────────────────────
    google_drive_api_key: str = ""

    # ── Stripe ───────────────────────────────────────────────────────
    # STRIPE_TEST_MODE=1  → uses sk_test_ keys and test price IDs
    # STRIPE_TEST_MODE=0  → uses sk_live_ keys (default in production)
    stripe_test_mode: bool = False

    # Live keys (production)
    stripe_secret_key:      str = ""
    stripe_webhook_secret:  str = ""
    stripe_publishable_key: str = ""

    # Test keys (development / QA — safe, no real charges)
    stripe_test_secret_key:      str = ""
    stripe_test_webhook_secret:  str = ""
    stripe_test_publishable_key: str = ""

    # ── Observability ─────────────────────────────────────────────────
    sentry_dsn:            str = ""
    grafana_admin_password: str = "squadcode"
    log_level:             str = "INFO"
    log_format:            str = "json"   # json | pretty

    # ── Dev flags ────────────────────────────────────────────────────
    dev_verbose: bool = False

    def _load(self):
        # Required
        self.database_url      = _require("DATABASE_URL")
        self.anthropic_api_key = _optional("ANTHROPIC_API_KEY")  # optional when using Bedrock
        # Shared secret for an external chat bridge (channel plugins only). Optional in core.
        self.internal_wa_secret = _optional("INTERNAL_WA_SECRET", "")
        # Static admin token: env ADMIN_WEB_TOKEN or ADMIN_WEB_TOKEN_FILE (security/admin_static_secret.py).
        from security.admin_static_secret import current as _admin_token
        self.admin_web_token = _admin_token()

        # Validate CORS — block wildcard in production
        _cors_raw = _optional("CORS_ORIGINS", "")
        if not _cors_raw:
            print(
                "[config] FATAL: CORS_ORIGINS is not set. "
                "Set it to a comma-separated list of allowed origins "
                "(e.g. https://squad.example.com,https://admin.squad.example.com).",
                file=sys.stderr,
            )
            _MISSING.append("CORS_ORIGINS")
        elif _cors_raw.strip() == "*":
            _env = _optional("SQUADCODE_ENV", "production")
            if _env != "development":
                print(
                    "[config] FATAL: CORS_ORIGINS='*' is not allowed in production. "
                    "Set SQUADCODE_ENV=development to allow wildcard locally.",
                    file=sys.stderr,
                )
                _MISSING.append("CORS_ORIGINS (wildcard blocked in production)")
        self.cors_origins_raw = _cors_raw

        # Optional — pull remaining
        self.db_host          = _optional("DB_HOST")
        self.db_port          = _optional("DB_PORT", "5432")
        self.db_name          = _optional("DB_NAME")
        self.db_user          = _optional("DB_USER")
        self.db_password      = _optional("DB_PASSWORD")
        self.db_sslmode       = _optional("DB_SSLMODE", "require")

        self.google_api_key   = _optional("GOOGLE_API_KEY")
        self.openai_api_key   = _optional("OPENAI_API_KEY")
        self.primary_model    = _optional("PRIMARY_MODEL", "anthropic")

        self.github_token               = _optional("GITHUB_TOKEN")
        self.github_app_id              = _optional("GITHUB_APP_ID")
        self.github_app_name            = _optional("GITHUB_APP_NAME")
        self.github_app_client_id       = _optional("GITHUB_APP_CLIENT_ID")
        self.github_app_client_secret   = _optional("GITHUB_APP_CLIENT_SECRET")
        # Resolved lazily from Secrets Manager (see identity/github_app_key.py);
        # a plain GITHUB_APP_PRIVATE_KEY env var still wins if set.
        from identity.github_app_key import get_github_app_private_key as _gh_pk
        self.github_app_private_key     = _gh_pk()
        self.github_app_webhook_secret  = _optional("GITHUB_APP_WEBHOOK_SECRET")
        self.github_webhook_secret      = _optional("GITHUB_WEBHOOK_SECRET")

        self.base_url             = _optional("BASE_URL")
        self.app_url              = _optional("APP_URL")

        self.data_path          = _optional("DATA_PATH", "./data")
        self.dev_hourly_rate    = int(_optional("DEV_HOURLY_RATE", "50") or "50")
        self.jira_poll_minutes  = int(_optional("JIRA_POLL_MINUTES", "15") or "15")
        self.rate_limit_per_min = int(_optional("RATE_LIMIT_PER_MIN", "20") or "20")

        self.google_client_id     = _optional("GOOGLE_CLIENT_ID")
        self.google_client_secret = _optional("GOOGLE_CLIENT_SECRET")

        self.aws_access_key_id     = _optional("AWS_ACCESS_KEY_ID")
        self.aws_secret_access_key = _optional("AWS_SECRET_ACCESS_KEY")
        self.aws_region            = _optional("AWS_REGION", "us-east-1")

        self.google_drive_api_key = _optional("GOOGLE_DRIVE_API_KEY")

        self.dev_verbose = _optional("SQUADCODE_DEV_VERBOSE", "0") == "1"

        self.sentry_dsn             = _optional("SENTRY_DSN")
        self.grafana_admin_password = _optional("GRAFANA_ADMIN_PASSWORD", "squadcode")
        self.log_level              = _optional("LOG_LEVEL", "INFO")
        self.log_format             = _optional("LOG_FORMAT", "json")

        self.stripe_test_mode = _optional("STRIPE_TEST_MODE", "0") == "1"

        self.stripe_secret_key      = _optional("STRIPE_SECRET_KEY")
        self.stripe_webhook_secret  = _optional("STRIPE_WEBHOOK_SECRET")
        self.stripe_publishable_key = _optional("STRIPE_PUBLISHABLE_KEY")

        self.stripe_test_secret_key      = _optional("STRIPE_TEST_SECRET_KEY")
        self.stripe_test_webhook_secret  = _optional("STRIPE_TEST_WEBHOOK_SECRET")
        self.stripe_test_publishable_key = _optional("STRIPE_TEST_PUBLISHABLE_KEY")
        # Set automatically when running: stripe listen --forward-to ...
        # Different from the dashboard webhook secret — only needed locally
        self.stripe_cli_webhook_secret   = _optional("STRIPE_CLI_WEBHOOK_SECRET")

    def validate(self):
        """Call after _load(). Aborts process if any required vars are missing."""
        if _MISSING:
            print(
                f"\n[config] STARTUP BLOCKED — {len(_MISSING)} required env var(s) missing:\n"
                + "\n".join(f"  • {v}" for v in _MISSING)
                + "\n\nCopy ecosystem.example.json → ecosystem.json and fill in all values.\n",
                file=sys.stderr,
            )
            sys.exit(1)

    @property
    def cors_origins(self) -> list[str]:
        """Parsed list of allowed CORS origins."""
        return [o.strip() for o in self.cors_origins_raw.split(",") if o.strip()]


cfg = _Config()
cfg._load()
cfg.validate()
