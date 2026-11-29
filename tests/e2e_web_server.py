"""Temporary E2E-only local API server with synthetic Vault data."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import uvicorn
from starlette.responses import JSONResponse

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT))

from apps.api import create_app
from core import product_state, profile, vault_management

with tempfile.TemporaryDirectory(prefix="personal-ai-profile-e2e-") as tmp:
    vault = Path(tmp) / "vault"
    vault_management.backup_root = lambda: Path(tmp) / "managed-backups"
    profile.init(str(vault))
    profile.remember(str(vault), "回答先给结论。", "e2e-agent", "preference", "回答风格")
    product_state.mark_initialized(vault)
    app = create_app(vault, token="e2e-token")

    # The shared E2E server represents an established daily-use Vault by
    # default. Onboarding specs explicitly toggle the one-time marker without
    # exposing a reset endpoint in the production API.
    @app.middleware("http")
    async def e2e_first_run_control(request, call_next):
        if request.url.path == "/__e2e/first-run/start" and request.method == "POST":
            state = product_state.read_state(vault)
            state["initialized"] = False
            product_state.write_state(vault, state)
            return JSONResponse({"ok": True})
        if request.url.path == "/__e2e/first-run/complete" and request.method == "POST":
            for candidate in (vault / profile.MEMORY_ROOT / "Inbox").glob("*.md"):
                candidate.unlink()
            profile.remember(str(vault), "回答先给结论。", "e2e-agent", "preference", "回答风格")
            product_state.mark_initialized(vault)
            return JSONResponse({"ok": True})
        return await call_next(request)

    uvicorn.run(app, host="127.0.0.1", port=8766, log_level="warning")
