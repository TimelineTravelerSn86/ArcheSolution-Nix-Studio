"""Settings reserved by nixstudio.project; defaults live beside the code."""

from __future__ import annotations

from arche.core import SettingRef, SettingsView
from arche.core.casts import positive_int


class ProjectConfig(SettingsView):
    nixpkgs = SettingRef(
        "project_nixpkgs", "nixos-26.11", str, "The nixpkgs branch a new project starts from."
    )
    download_mb = SettingRef("project_download_mb", 512, positive_int, "Largest download, MiB.")
    max_concurrent_jobs = SettingRef(
        "project_max_concurrent_jobs",
        2,
        positive_int,
        "Maximum concurrent running jobs allowed per user.",
    )
