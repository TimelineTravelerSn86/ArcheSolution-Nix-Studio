"""Settings reserved by nixstudio.share; defaults live beside the code."""

from __future__ import annotations

from arche.core import SettingRef, SettingsView
from arche.core.casts import to_bool


class ShareConfig(SettingsView):
    enabled = SettingRef("share_enabled", True, to_bool, "Allow share links to notebooks.")
