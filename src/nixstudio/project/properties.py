"""Settings reserved by nixstudio.project; defaults live beside the code."""

from __future__ import annotations

from arche.core import SettingRef, SettingsView


class ProjectConfig(SettingsView):
    nixpkgs = SettingRef(
        "project_nixpkgs", "nixos-26.11", str, "The nixpkgs branch a new project starts from."
    )
