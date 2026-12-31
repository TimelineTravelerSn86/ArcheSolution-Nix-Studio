"""The workspace module's reserved settings."""

from __future__ import annotations

from arche.core import SettingRef, SettingsView
from arche.core.casts import non_negative_int, one_of, positive_int, to_bool


class WorkspaceConfig(SettingsView):
    allow = SettingRef("workspace_allow", "member", str, "Account kinds that may use a workspace.")
    mode = SettingRef(
        "workspace_mode",
        "docker",
        one_of("docker", "worker"),
        'How sandboxes run: "docker" (local Docker CLI) or "worker" (remote sandbox worker RPC).',
    )
    worker_url = SettingRef(
        "workspace_worker_url",
        "",
        str,
        "Base URL of the remote sandbox worker (when workspace_mode=worker).",
    )
    worker_token = SettingRef(
        "workspace_worker_token",
        "",
        str,
        "Bearer token used to authenticate requests to the remote sandbox worker.",
    )
    runtime = SettingRef("workspace_runtime", "runsc", str, "OCI runtime (gVisor).")
    network = SettingRef("workspace_network", "nixws", str, "Docker network.")
    egress_policy = SettingRef(
        "workspace_egress_policy",
        "public",
        one_of("public", "none"),
        'Sandbox egress: "public" (isolated bridge; pair with deploy/workspace-firewall.sh) or '
        '"none" (airgapped --network none).',
    )
    storage_opt = SettingRef(
        "workspace_storage_opt",
        "",
        str,
        'Optional Docker --storage-opt value for hard disk quotas (e.g. "size=10G" on XFS pquota).',
    )
    image = SettingRef("workspace_image", "nixos/nix:latest", str, "Container image.")
    use_agent = SettingRef(
        "workspace_use_agent",
        "auto",
        one_of("auto", "always", "never"),
        'Use the baked-in nixws-agent helper: "auto" detects it, "always" requires it, '
        '"never" uses legacy shell scripts.',
    )
    memory = SettingRef("workspace_memory", "2g", str, "Memory limit.")
    cpus = SettingRef("workspace_cpus", "1", str, "CPU limit.")
    max_active = SettingRef("workspace_max_active", 10, positive_int, "Workspaces running at once.")
    idle = SettingRef(
        "workspace_idle", 43200, positive_int, "Idle seconds before a terminal closes."
    )
    max_sandboxes = SettingRef("workspace_max_sandboxes", 3, positive_int, "Sandboxes per user.")
    max_sessions = SettingRef("workspace_max_sessions", 8, positive_int, "Open shells per user.")
    max_sockets = SettingRef(
        "workspace_max_sockets",
        16,
        positive_int,
        "Concurrent terminal WebSocket connections per user.",
    )
    max_session_seconds = SettingRef(
        "workspace_max_session_seconds",
        0,
        non_negative_int,
        "Maximum lifetime of a terminal WebSocket connection in seconds (0 = unlimited).",
    )
    dns = SettingRef("workspace_dns", "1.1.1.1", str, "Public DNS server of a sandbox.")
    disk_gb = SettingRef("workspace_disk_gb", 10, positive_int, "Disk per sandbox, GiB.")
    build_sandbox = SettingRef(
        "workspace_build_sandbox",
        False,
        to_bool,
        "Experimental: run Nix builds sandboxed (gVisor only; adds SYS_ADMIN inside it).",
    )
