"""Moves unreachable client windows to the currently focused workspace."""

from ..common import is_rotated
from ..models import ClientInfo, Environment, MonitorInfo
from .interface import Plugin


def logical_size(monitor: MonitorInfo) -> tuple[float, float]:
    """Return the size of a monitor in the coordinates used by the windows.

    Hyprland reports the size in pixels, ignoring the scale and the rotation.

    Args:
        monitor: The monitor info
    """
    width, height = monitor["width"], monitor["height"]
    if is_rotated(monitor):
        width, height = height, width
    return width / monitor["scale"], height / monitor["scale"]


def contains(monitor: MonitorInfo, window: ClientInfo) -> bool:
    """Tell if a window is visible in a monitor.

    Args:
        monitor: The monitor info
        window: The window info
    """
    width, height = logical_size(monitor)
    if not (window["at"][0] >= monitor["x"] and window["at"][0] < monitor["x"] + width):
        return False
    return bool(window["at"][1] >= monitor["y"] and window["at"][1] < monitor["y"] + height)


class Extension(Plugin, environments=[Environment.HYPRLAND]):
    """Brings lost floating windows (which are out of reach) to the current workspace."""

    async def run_attract_lost(self) -> None:
        """Brings lost floating windows to the current workspace."""
        monitors = await self.backend.get_monitors()
        windows = await self.get_clients()
        lost = [win for win in windows if win["floating"] and not any(contains(mon, win) for mon in monitors)]
        focused = await self.get_focused_monitor_or_warn()
        if focused is None:
            return
        width, height = logical_size(focused)
        interval = width / (1 + len(lost))
        interval_y = height / (1 + len(lost))
        batch = []
        workspace: int = focused["activeWorkspace"].get("id")
        if workspace is None:
            return
        margin = interval // 2
        margin_y = interval_y // 2
        for i, window in enumerate(lost):
            pos_x = int(margin + focused["x"] + i * interval)
            pos_y = int(margin_y + focused["y"] + i * interval_y)
            batch.append(f"movetoworkspacesilent {workspace},address:{window['address']}")
            batch.append(f"movewindowpixel exact {pos_x} {pos_y},address:{window['address']}")
        await self.backend.execute(batch)
