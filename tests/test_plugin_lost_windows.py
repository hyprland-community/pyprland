import pytest
from pyprland.plugins.lost_windows import Extension, contains
from tests.conftest import make_extension


@pytest.fixture
def extension():
    return make_extension(Extension)


def test_contains():
    monitor = {"x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "transform": 0}

    # Inside
    assert contains(monitor, {"at": [100, 100]}) is True
    assert contains(monitor, {"at": [1919, 1079]}) is True
    assert contains(monitor, {"at": [0, 0]}) is True

    # Outside
    assert contains(monitor, {"at": [-10, 100]}) is False
    assert contains(monitor, {"at": [100, -10]}) is False
    assert contains(monitor, {"at": [1920, 100]}) is False
    assert contains(monitor, {"at": [100, 1080]}) is False


@pytest.mark.asyncio
async def test_run_attract_lost(extension):
    monitor = {
        "id": 1,
        "name": "DP-1",
        "width": 1920,
        "height": 1080,
        "scale": 1.0,
        "transform": 0,
        "x": 0,
        "y": 0,
        "focused": True,
        "activeWorkspace": {"id": 1},
    }
    monitors = [monitor]

    # One window inside, one lost
    clients = [
        {"address": "0x1", "floating": True, "at": [100, 100], "class": "ok"},
        {"address": "0x2", "floating": True, "at": [3000, 3000], "class": "lost"},
        {"address": "0x3", "floating": False, "at": [3000, 3000], "class": "tiled_lost_ignored"},
    ]

    extension.backend.get_monitors.return_value = monitors
    extension.backend.get_monitor_props.return_value = monitor
    extension.get_clients.return_value = clients

    await extension.run_attract_lost()

    extension.hyprctl.assert_called_once()
    calls = extension.hyprctl.call_args[0][0]

    # Should only move the lost floating window (0x2)
    assert len(calls) == 2
    assert "address:0x2" in calls[0]
    assert "address:0x2" in calls[1]
    assert "movetoworkspacesilent 1" in calls[0]
    assert "movewindowpixel exact" in calls[1]


def test_contains_scaled_and_rotated_monitor():
    # 3840x2160 pixels are 1920x1080 for the windows
    scaled = {"x": 0, "y": 0, "width": 3840, "height": 2160, "scale": 2.0, "transform": 0}
    assert contains(scaled, {"at": [1919, 1079]}) is True
    assert contains(scaled, {"at": [2500, 100]}) is False
    assert contains(scaled, {"at": [100, 1500]}) is False

    # 1920x1080 turned by 90 degrees
    rotated = {"x": 0, "y": 0, "width": 1920, "height": 1080, "scale": 1.0, "transform": 1}
    assert contains(rotated, {"at": [100, 1500]}) is True
    assert contains(rotated, {"at": [1500, 100]}) is False


@pytest.mark.asyncio
async def test_attract_lost_windows_of_one_process_to_scaled_monitor(extension):
    monitor = {
        "id": 1,
        "name": "DP-1",
        "width": 3840,
        "height": 2160,
        "scale": 2.0,
        "transform": 0,
        "x": 0,
        "y": 0,
        "focused": True,
        "activeWorkspace": {"id": 1},
    }
    extension.backend.get_monitors.return_value = [monitor]
    extension.backend.get_monitor_props.return_value = monitor
    # two lost windows with the same pid, as with a browser
    extension.get_clients.return_value = [
        {"address": "0xa", "pid": 2, "floating": True, "at": [2500, 100]},
        {"address": "0xb", "pid": 2, "floating": True, "at": [9000, 9000]},
    ]

    await extension.run_attract_lost()

    # each window gets its own place inside the 1920x1080 area
    assert extension.hyprctl.call_args[0][0] == [
        "movetoworkspacesilent 1,address:0xa",
        "movewindowpixel exact 320 180,address:0xa",
        "movetoworkspacesilent 1,address:0xb",
        "movewindowpixel exact 960 540,address:0xb",
    ]
