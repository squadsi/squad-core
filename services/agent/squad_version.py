"""squad-core version (reported by /api/setup/status and, when the operator opts in, telemetry)."""
import os

VERSION = (os.getenv("SQUAD_CORE_VERSION") or "0.1.0-dev").strip()[:32]
