import pytest

from pyprland.plugins.toggle_special import Extension
from tests.conftest import make_extension
from tests.testtools import get_executed_commands


@pytest.fixture
def extension():
    return make_extension(Extension)


@pytest.mark.asyncio
async def test_run_toggle_special_minimize(extension):
    # Current window is in a normal workspace (id >= 1)
    # Should move to special workspace
    extension.backend.execute_json.return_value = {"address": "0x123", "workspace": {"id": 1}}

    await extension.run_toggle_special("minimized")

    extension.backend.move_window_to_workspace.assert_called_with("0x123", "special:minimized")


@pytest.mark.asyncio
async def test_run_toggle_special_restore(extension):
    # Current window is in a special workspace (id < 1)
    # Should toggle special workspace, move back to active, and focus
    extension.backend.execute_json.return_value = {"address": "0x123", "workspace": {"id": -99}}

    await extension.run_toggle_special("minimized")

    commands = get_executed_commands(extension.backend.execute)
    cmd_strings = [c for c, _ in commands]
    assert cmd_strings == [
        f"movetoworkspacesilent {extension.state.active_workspace},address:0x123",
        "togglespecialworkspace minimized",
        "focuswindow address:0x123",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("config", "expected"), [({"name": "stash"}, "stash"), ({}, "minimized")])
async def test_run_toggle_special_default_name(config, expected):
    # Without an argument, the "name" option is used
    extension = make_extension(Extension, config=config)
    extension.backend.execute_json.return_value = {"address": "0x123", "workspace": {"id": 1}}

    await extension.run_toggle_special()

    extension.backend.move_window_to_workspace.assert_called_with("0x123", f"special:{expected}")
