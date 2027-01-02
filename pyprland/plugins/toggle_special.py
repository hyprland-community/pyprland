"""toggle_special allows having an "expose" like selection of windows in a special group."""

from typing import cast

from ..models import Environment
from ..validation import ConfigField, ConfigItems
from .interface import Plugin


class Extension(Plugin, environments=[Environment.HYPRLAND]):
    """Toggle switching the focused window to a special workspace."""

    config_schema = ConfigItems(
        ConfigField("name", str, default="minimized", description="Default special workspace name", category="basic"),
    )

    async def run_toggle_special(self, special_workspace: str = "") -> None:
        """[name] Toggles switching the focused window to the special workspace "name" (default: the configured name).

        Args:
            special_workspace: The special workspace name, defaults to the "name" option
        """
        special_workspace = special_workspace or self.get_config_str("name")
        aw = cast("dict", await self.backend.execute_json("activewindow"))
        wid = aw["workspace"].get("id")
        if wid is None or wid < 1:  # special workspace
            await self.backend.execute(
                [
                    f"movetoworkspacesilent {self.state.active_workspace},address:{aw['address']}",
                    f"togglespecialworkspace {special_workspace}",
                    f"focuswindow address:{aw['address']}",
                ]
            )
        else:
            await self.backend.move_window_to_workspace(aw["address"], f"special:{special_workspace}")
