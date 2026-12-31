"""Settings reserved by nixstudio.worker."""

from __future__ import annotations

from arche.core import SettingRef, SettingsView


class WorkerConfig(SettingsView):
    token = SettingRef(
        "worker_token",
        "",
        str,
        "Shared bearer token required on every /v1/* request to the sandbox worker.",
    )
    allow_insecure = SettingRef(
        "worker_allow_insecure",
        False,
        lambda v: (
            str(v).strip().lower() in {"1", "true", "yes", "on"} if isinstance(v, str) else bool(v)
        ),
        "Allow starting without worker_token (for local tests only).",
    )
