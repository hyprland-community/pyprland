"""Scratchpads addon."""

import asyncio
import contextlib
from asyncio.subprocess import Process
from functools import partial
from typing import cast

from ...adapters.units import convert_coords
from ...aioops import TaskManager
from ...common import MINIMUM_FULL_ADDR_LEN, is_rotated
from ...models import ClientInfo, Environment, MonitorInfo, ReloadReason, VersionInfo
from ..interface import Plugin
from .animations import Placement
from .common import ONE_FRAME, FocusTracker, HideFlavors
from .events import EventsMixin
from .helpers import (
    compute_offset,
    get_active_space_identifier,
    get_all_space_identifiers,
    get_match_fn,
)
from .lifecycle import LifecycleMixin
from .lookup import ScratchDB
from .objects import Scratch
from .schema import get_template_names, is_pure_template, validate_scratchpad_config
from .transitions import TransitionsMixin
from .windowruleset import WindowRuleSet


class Extension(LifecycleMixin, EventsMixin, TransitionsMixin, Plugin, environments=[Environment.HYPRLAND, Environment.NIRI]):
    """Makes your applications into dropdowns & togglable popups."""

    procs: dict[str, Process]
    scratches: ScratchDB

    workspace = ""  # Currently active workspace
    monitor = ""  # Currently active monitor

    _tasks: TaskManager  # Task manager for hysteresis and other background tasks
    focused_window_tracking: dict[str, FocusTracker]
    previously_focused_window: str = ""
    last_focused: Scratch | None = None

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.procs = {}
        self.scratches = ScratchDB()
        self.focused_window_tracking = {}
        self._tasks = TaskManager()
        self._tasks.start()

    async def exit(self) -> None:
        """Exit hook."""
        # Stop all managed tasks (hysteresis, etc.)
        await self._tasks.stop()

        async def die_in_piece(scratch: Scratch) -> None:
            if scratch.uid in self.procs:
                proc = self.procs[scratch.uid]

                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                else:
                    for _ in range(10):
                        if not await scratch.is_alive():
                            break
                        await asyncio.sleep(0.1)
                    if await scratch.is_alive():
                        with contextlib.suppress(ProcessLookupError):
                            proc.kill()
                await proc.wait()

        await asyncio.gather(*(die_in_piece(scratch) for scratch in self.scratches.values()))

    def validate_config(self) -> list[str]:
        """Validate tcratchpads configuration."""
        errors: list[str] = []

        template_names = get_template_names(self.config)

        for name, scratch_config in self.config.iter_subsections():
            # Skip per-monitor subsections (e.g. "term.monitor.DP-1") - validated within schema
            if "." in name:
                continue

            errors.extend(validate_scratchpad_config(name, scratch_config, is_template=is_pure_template(name, self.config, template_names)))

        return errors

    @classmethod
    def validate_config_static(cls, _plugin_name: str, config: dict) -> list[str]:
        """Validate scratchpads configuration without instantiation."""
        errors: list[str] = []

        template_names = get_template_names(config)

        for name, scratch_config in config.items():
            if not isinstance(scratch_config, dict) or "." in name:
                continue
            errors.extend(validate_scratchpad_config(name, scratch_config, is_template=is_pure_template(name, config, template_names)))
        return errors

    async def on_reload(self, reason: ReloadReason = ReloadReason.RELOAD) -> None:
        """Config loader."""
        _ = reason  # unused
        # Sanity checks
        _scratch_classes: dict[str, str] = {}

        for uid, scratch in filter(lambda x: x[1].get("class"), self.config.items()):
            _klass = scratch["class"]
            if _klass in _scratch_classes:
                text = "Scratch class %s is duplicated (in %s and %s)"
                args = (
                    _klass,
                    uid,
                    _scratch_classes[_klass],
                )
                self.log.error(text, *args)
                await self.backend.notify_error(text % args)
            _scratch_classes[_klass] = uid

        # Skip pure templates - they only provide defaults to other scratchpads
        # via "use" and should not be registered as togglable scratchpads.
        # Their config data stays in self.config so _make_initial_config() can
        # still resolve inheritance.
        template_names = get_template_names(self.config)

        # Create new scratches with fresh config items
        scratches = {
            name: Scratch(name, self.config, self)
            for name, options in self.config.iter_subsections()
            if not is_pure_template(name, self.config, template_names)
        }

        scratches_to_spawn = set()
        for name, new_scratch in scratches.items():
            scratch = self.scratches.get(name)
            if scratch:  # if existing scratch exists, overrides the conf object
                scratch.set_config(self.config)
            else:
                # else register it
                self.scratches.register(new_scratch, name)
                is_lazy = new_scratch.conf.get_bool("lazy")
                if not is_lazy:
                    scratches_to_spawn.add(name)

        # Register a noanim windowrule for the pypr_noanim tag.
        # This is used to skip Hyprland's window animation during offscreen pre-positioning
        # so that the show transition is instant (no need for show_delay).
        # Backends without runtime rules have no per-window animation control
        # anyway (see set_window_animations), so there is nothing to register.
        if self.backend.supports_window_rules:
            await self.backend.execute("windowrule no_anim on, match:tag pypr_noanim", base_command="keyword")

        for name in scratches_to_spawn:
            if await self.ensure_alive(name):
                scratch = self.scratches.get(name)
                assert scratch
                scratch.meta.should_hide = True
            else:
                self.log.error("Failure starting %s", name)

        for scratch in list(self.scratches.get_by_state("configured")):
            assert scratch
            self.scratches.clear_state(scratch, "configured")

        # Mark scratchpad parking workspaces as persistent. Compositors that
        # create them on demand accept this as a runtime keyword; the others
        # need them declared in the config file, so check and report instead.
        await self._register_scratch_workspaces()

    async def _register_scratch_workspaces(self) -> None:
        """Ensure every scratchpad has a workspace to hide on.

        Hyprland creates special workspaces on demand and only needs them
        marked persistent. Niri only knows the named workspaces declared in its
        config and silently ignores moves to any other name, so a missing one
        has to be reported rather than created.
        """
        uids = [s.uid for s in self.scratches.values()]
        if not uids:
            return

        if self.backend.scratch_workspaces_are_implicit:
            await self.backend.execute(
                [f"workspace {self.backend.scratch_workspace(uid)}, persistent:true" for uid in uids],
                base_command="keyword",
            )
            return

        missing = await self.backend.missing_scratch_workspaces(uids)
        if missing:
            declarations = "\n".join(f'workspace "{name}"' for name in missing)
            self.log.error(
                "Missing scratchpad workspaces. Add the following to your compositor config:\n%s",
                declarations,
            )
            await self.backend.notify_error(f"Scratchpads: {len(missing)} workspace(s) must be declared in your compositor config")

    async def apply_initial_state(self, scratch: Scratch) -> None:
        """Apply the state a windowrule would have set, for backends without them.

        On Hyprland the `float` rule is applied before the window is mapped;
        here it is applied once the window exists, causing a brief flash in
        its default state. The other rules need no counterpart: the parking
        workspace is set by `Scratch.initialize`, and size and position are
        applied on every show by `_fix_size` and `_show_transition`.

        Args:
            scratch: The scratchpad object
        """
        if self.backend.supports_window_rules:
            return
        skipped = cast("list", scratch.conf.get("skip_windowrules"))
        if "float" in skipped:
            return
        if not await self.backend.set_window_floating(scratch.full_address, floating=True):
            self.log.warning("Could not float %s; it may appear tiled", scratch.uid)

    async def _unset_windowrules(self, scratch: Scratch) -> None:
        """Unset the windowrules.

        Args:
            scratch: The scratchpad object
        """
        if not self.backend.supports_window_rules:
            return
        defined_class = scratch.conf.get("class")
        if defined_class:
            if self.state.hyprland_version < VersionInfo(0, 53, 0):
                if self.state.hyprland_version > VersionInfo(0, 47, 2):
                    await self.backend.set_keyword(f"windowrule unset, class: {defined_class}")
                else:
                    await self.backend.set_keyword(f"windowrule unset, ^({defined_class})$")
            else:
                await self.backend.set_keyword(f"windowrule[{scratch.uid}]:enable false")

    async def _wr_float(self, wr: WindowRuleSet, _: Scratch) -> None:
        if self.state.hyprland_version < VersionInfo(0, 53, 0):
            wr.set("float", "")
        else:
            wr.set("float", "on")

    async def _wr_workspace(self, wr: WindowRuleSet, scratch: Scratch) -> None:
        wr.set("workspace", f"{self.backend.scratch_workspace(scratch.uid)} silent")

    async def _wr_group(self, wr: WindowRuleSet, _: Scratch) -> None:
        wr.set("group", "deny")

    async def _wr_aspect(self, wr: WindowRuleSet, scratch: Scratch) -> None:
        forced_monitor = scratch.conf.get("force_monitor")
        if forced_monitor and forced_monitor not in self.state.active_monitors:
            self.log.error("forced monitor %s doesn't exist", forced_monitor)
            await self.backend.notify_error(f"Monitor '{forced_monitor}' doesn't exist, check {scratch.uid}'s scratch configuration")
            forced_monitor = None
        monitor = await self.backend.get_monitor_props(name=cast("str | None", forced_monitor))

        width, height = convert_coords(scratch.conf.get_str("size"), monitor)
        if scratch.animation_type:
            margin_x = (monitor["width"] - width) // 2
            margin_y = (monitor["height"] - height) // 2

            if is_rotated(monitor):
                margin_x, margin_y = margin_y, margin_x

            t_pos = {
                "fromtop": f"{margin_x} -200%",
                "frombottom": f"{margin_x} 200%",
                "fromright": f"200% {margin_y}",
                "fromleft": f"-200% {margin_y}",
                "fromtopleft": "-200% -200%",
                "fromtopright": "200% -200%",
                "frombottomleft": "-200% 200%",
                "frombottomright": "200% 200%",
            }[scratch.animation_type]
            wr.set("move", t_pos)
        wr.set("size", f"{width} {height}")

    async def _configure_windowrules(self, scratch: Scratch) -> None:
        """Set initial client window state (sets windowrules).

        Args:
            scratch: The scratchpad object
        """
        self.scratches.set_state(scratch, "configured")
        if not self.backend.supports_window_rules:
            # Nothing can be declared ahead of time; apply_initial_state() does
            # the equivalent once the window actually exists.
            self.log.debug("Skipping windowrules for %s, applied on window open instead", scratch.uid)
            return
        defined_class: str = scratch.conf.get_str("class")
        skipped_windowrules: list[str] = cast("list", scratch.conf.get("skip_windowrules"))
        wr = WindowRuleSet(self.state)
        wr.set_class(defined_class)
        wr.set_name(scratch.uid)
        if defined_class:
            forced_monitor = scratch.conf.get("force_monitor")
            if forced_monitor and forced_monitor not in self.state.active_monitors:
                self.log.error("forced monitor %s doesn't exist", forced_monitor)
                await self.backend.notify_error(f"Monitor '{forced_monitor}' doesn't exist, check {scratch.uid}'s scratch configuration")
                forced_monitor = None

            for wr_name in ("float", "workspace", "aspect", "group"):
                if wr_name not in skipped_windowrules:
                    await getattr(self, f"_wr_{wr_name}")(wr, scratch)

            await self.backend.execute(wr.get_content(), base_command="keyword")

    def cancel_task(self, uid: str) -> bool:
        """Cancel a hysteresis task.

        Args:
            uid: The scratchpad name

        Returns:
            True if task was cancelled, False if no task existed
        """
        cancelled = self._tasks.cancel_keyed(uid)
        if cancelled:
            self.log.debug("Canceled previous task for %s", uid)
        return cancelled

    async def _detach_window(self, scratch: Scratch, address: str) -> None:
        """Detach a window from a scratchpad.

        Args:
            scratch: The scratchpad to detach from
            address: The window address to detach
        """
        scratch.extra_addr.remove(address)
        if scratch.conf.get("pinned"):
            await self.backend.pin_window(address)  # toggles pin off

    async def _attach_window(self, scratch: Scratch, address: str) -> None:
        """Attach a window to a scratchpad.

        Args:
            scratch: The scratchpad to attach to
            address: The window address to attach
        """
        # Remove from any other scratchpad first
        for s in self.scratches.values():
            if address in s.extra_addr:
                s.extra_addr.remove(address)
        scratch.extra_addr.add(address)
        if scratch.conf.get("pinned"):
            await self.backend.pin_window(address)
        # If scratchpad is visible, move the attached window to same workspace
        if scratch.visible and scratch.client_info is not None:
            workspace = scratch.client_info.get("workspace", {}).get("name", "")
            if workspace:
                await self.backend.move_window_to_workspace(address, workspace)

    async def run_attach(self) -> None:
        """Attach the focused window to the last focused scratchpad."""
        if not self.last_focused:
            await self.backend.notify_error("No scratchpad was focused")
            return
        focused = self.state.active_window
        if not focused or len(focused) < MINIMUM_FULL_ADDR_LEN:
            await self.backend.notify_error("No valid window focused")
            return
        scratch = self.last_focused
        if focused == scratch.full_address:
            await self.backend.notify_info(f"Scratch {scratch.uid} can't attach or detach to itself")
            return
        if not scratch.visible:
            await self.run_show(scratch.uid)

        if focused in scratch.extra_addr:
            await self._detach_window(scratch, focused)
        else:
            await self._attach_window(scratch, focused)

    async def run_toggle(self, uid_or_uids: str) -> None:
        """<name> toggles visibility of scratchpad "name" (supports multiple names).

        Args:
            uid_or_uids: Space-separated scratchpad name(s)

        Example:
            pypr toggle term
            pypr toggle term music
        """
        uids = list(filter(bool, map(str.strip, uid_or_uids.split()))) if " " in uid_or_uids else [uid_or_uids.strip()]

        for uid in uids:
            self.cancel_task(uid)

        assert uids
        first_scratch = self.scratches.get(uids[0])
        if not first_scratch:
            self.log.warning("%s doesn't exist, can't toggle.", uids[0])
            await self.backend.notify_error(f"Scratchpad '{uids[0]}' not found, check your configuration & the toggle parameter")
            return

        self.log.debug(
            "visibility_check: %s == %s",
            first_scratch.meta.space_identifier,
            get_active_space_identifier(self.state),
        )
        if first_scratch.conf.get_bool("alt_toggle"):
            # Needs to be on any monitor (if workspace matches)
            extra_visibility_check = first_scratch.meta.space_identifier in await get_all_space_identifiers(
                await self.backend.get_monitors()
            )
        else:
            # Needs to be on the active monitor+workspace
            extra_visibility_check = first_scratch.meta.space_identifier == get_active_space_identifier(
                self.state
            )  # Visible on the currently focused monitor

        is_visible = first_scratch.visible and (
            first_scratch.forced_monitor or extra_visibility_check
        )  # Always showing on the same monitor
        tasks = []

        for uid in uids:
            item = self.scratches.get(uid)
            if not item:
                self.log.warning("%s is not configured", uid)
            else:
                self.log.debug("%s visibility: %s and %s", uid, is_visible, item.visible)
                if is_visible and await item.is_alive():
                    tasks.append(partial(self.run_hide, uid))
                else:
                    tasks.append(partial(self.run_show, uid))
        await asyncio.gather(*(asyncio.create_task(t()) for t in tasks))

    async def run_show(self, uid: str) -> None:
        """<name> shows scratchpad "name" (accepts "*").

        Args:
            uid: The scratchpad name, or "*" to show all hidden scratchpads
        """
        if uid == "*":
            await asyncio.gather(*(self.run_show(s.uid) for s in self.scratches.values() if not s.visible))
            return
        scratch = self.scratches.get(uid)

        if not scratch:
            self.log.warning("%s doesn't exist, can't hide.", uid)
            await self.backend.notify_error(f"Scratchpad '{uid}' not found, check your configuration or the show parameter")
            return

        self.cancel_task(uid)

        self.log.info("Showing %s", uid)
        was_alive = await scratch.is_alive()
        if not await self.ensure_alive(uid):
            self.log.error("Failed to show %s, aborting.", uid)
            return

        if not was_alive:
            was_alive = await scratch.is_alive()

        excluded_ids = scratch.conf.get("excludes")
        restore_excluded = scratch.conf.get_bool("restore_excluded")
        if excluded_ids in ("*", ["*"]):
            excluded_ids = [excluded.uid for excluded in self.scratches.values() if excluded.uid != scratch.uid]
        elif excluded_ids is None:
            excluded_ids = []

        await self._hide_excluded(scratch, cast("list[str]", excluded_ids), restore_excluded)

        await scratch.initialize(self)

        scratch.visible = True
        scratch.meta.space_identifier = get_active_space_identifier(self.state)
        monitor = await self.backend.get_monitor_props(name=scratch.forced_monitor)

        assert monitor
        assert scratch.full_address, "No address !"

        await self._show_transition(scratch, monitor, was_alive)
        scratch.monitor = monitor["name"]

    async def _hide_excluded(self, scratch: Scratch, excluded_ids: list[str], restore_excluded: bool) -> None:
        """Hide excluded scratchpads before showing the requested one."""
        for e_uid in excluded_ids:
            excluded = self.scratches.get(e_uid)
            assert excluded
            if excluded.visible:
                try:
                    await self.run_hide(e_uid, flavor=HideFlavors.TRIGGERED_BY_AUTOHIDE | HideFlavors.IGNORE_TILED)
                except (KeyError, RuntimeError):
                    self.log.warning("Failed to hide excluded scratchpad %s, continuing", e_uid)
                if restore_excluded:
                    scratch.excluded_scratches.append(e_uid)

    async def _handle_multiwindow(self, scratch: Scratch, clients: list[ClientInfo]) -> bool:
        """Collect every matching client for the scratchpad and add them to extra_addr if needed.

        Args:
            scratch: The scratchpad object
            clients: The list of clients
        """
        if not scratch.conf.get_bool("multi"):
            return False
        try:
            match_by, match_value = scratch.get_match_props()
        except KeyError:
            return False
        match_fn = get_match_fn(match_by, match_value)
        hit = False
        for client in clients:
            if client["address"] == scratch.full_address:
                continue
            if match_fn(client[match_by], match_value):  # type: ignore[literal-required]
                address = client["address"]
                if address not in scratch.extra_addr:
                    scratch.extra_addr.add(address)
                    if scratch.conf.get("pinned"):
                        await self.backend.pin_window(address)
                    hit = True
        return hit

    async def run_hide(self, uid: str, flavor: HideFlavors = HideFlavors.NONE) -> None:
        """<name> hides scratchpad "name" (accepts "*").

        Args:
            uid: The scratchpad name, or "*" to hide all visible scratchpads
            flavor: Internal hide behavior flags (default: NONE)
        """
        if uid == "*":
            await asyncio.gather(*(self.run_hide(s.uid) for s in self.scratches.values() if s.visible))
            return

        scratch = self.scratches.get(uid)

        if not scratch:
            await self.backend.notify_error(f"Scratchpad '{uid}' not found, check your configuration or the hide parameter")
            self.log.warning("%s is not configured", uid)
            return

        if not await scratch.is_alive():
            scratch.visible = False  # self-correct stale state
            return

        if scratch.client_info is not None and flavor & HideFlavors.IGNORE_TILED and not scratch.client_info["floating"]:
            return

        active_window = self.state.active_window
        active_workspace = self.state.active_workspace

        if not scratch.visible and not flavor & HideFlavors.FORCED and not flavor & HideFlavors.TRIGGERED_BY_AUTOHIDE:
            await self.backend.notify_error(f"Scratchpad '{uid}' is not visible, will not hide.")
            self.log.warning("%s is already hidden", uid)
            return

        await self._hide_scratch(scratch, active_window, active_workspace)

    async def _hide_scratch(self, scratch: Scratch, active_window: str, active_workspace: str) -> None:
        """Perform the actual hide operation.

        Args:
            scratch: The scratchpad object
            active_window: The active window address
            active_workspace: The active workspace name
        """
        clients = await self.backend.execute_json("clients")
        try:
            await scratch.update_client_info(clients=clients)
        except KeyError:
            self.log.warning("Client window for %s vanished during hide, resetting state", scratch.uid)
            scratch.visible = False
            scratch.client_info = None
            return
        assert scratch.client_info is not None
        ref_position = scratch.client_info["at"]
        try:
            monitor_info = await self.backend.get_monitor_props(name=scratch.monitor, include_disabled=True)
            scratch.meta.monitor_info = monitor_info
        except RuntimeError:
            cached = scratch.meta.monitor_info
            if cached is None:
                self.log.exception("Cannot hide %s: no monitor_info available", scratch.uid)
                return
            monitor_info = cached

        configured_position = scratch.conf.get_str("position")
        if configured_position:
            pos_x, pos_y = convert_coords(configured_position, monitor_info)
            ref_position = (pos_x + monitor_info["x"], pos_y + monitor_info["y"])

        scratch.meta.extra_positions[scratch.address] = compute_offset(ref_position, (monitor_info["x"], monitor_info["y"]))
        # Store current window size per-monitor for preserve_aspect
        if scratch.conf.get_bool("preserve_aspect") and "size" in scratch.client_info:
            scratch.meta.saved_size[scratch.address] = (scratch.client_info["size"][0], scratch.client_info["size"][1])
        # collects window which have been created by the app
        if scratch.conf.get_bool("multi"):
            await self._save_multiwindow_state(scratch, clients, ref_position)
        scratch.visible = False
        scratch.meta.should_hide = False
        self.log.info("Hiding %s", scratch.uid)
        await self._pin_scratch(scratch)

        if scratch.conf.get_bool("close_on_hide"):
            await self.backend.close_window(scratch.full_address, silent=True)

            for addr in scratch.extra_addr:
                await self.backend.close_window(addr)
        else:
            await self._move_clients_out(scratch, monitor_info)

        for e_uid in scratch.excluded_scratches:
            await self.run_show(e_uid)
        scratch.excluded_scratches.clear()
        await self._handle_focus_tracking(scratch, active_window, active_workspace, clients)

    async def _save_multiwindow_state(self, scratch: Scratch, clients: list[ClientInfo], ref_position: tuple[int, int]) -> None:
        """Save positions (and sizes when preserve_aspect is on) for multi-window scratchpads.

        Args:
            scratch: The scratchpad object
            clients: Full list of Hyprland clients
            ref_position: Reference position used to compute offsets
        """
        await self._handle_multiwindow(scratch, clients)
        positions = {}
        for sub_client in clients:
            if sub_client["address"] in scratch.extra_addr:
                positions[sub_client["address"]] = compute_offset(sub_client["at"], ref_position)
        scratch.meta.extra_positions.update(positions)
        if scratch.conf.get_bool("preserve_aspect"):
            for sub_client in clients:
                if sub_client["address"] in scratch.extra_addr and "size" in sub_client:
                    scratch.meta.saved_size[sub_client["address"]] = (sub_client["size"][0], sub_client["size"][1])

    async def _move_clients_out(self, scratch: Scratch, monitor: MonitorInfo) -> None:
        """Move all clients of a scratchpad out of its workspace.

        Args:
            scratch: The scratchpad object
            monitor: The active monitor info
        """
        clients_addr = [scratch.full_address, *scratch.extra_addr]
        have_animation = bool(scratch.animation_type)
        if have_animation:
            await self._hide_transition(scratch, monitor)
            # Suppress animations, then move the windows far off-screen. This
            # prevents ghost frames when hide_delay is shorter than the actual
            # animation: even if the slide-off is still in progress, the window
            # jumps instantly to a position beyond any visible monitor, so no
            # flicker is visible.
            await self.backend.set_window_animations(clients_addr, enabled=False)
            if scratch.client_ready:
                assert scratch.client_info is not None
                off_x, off_y = Placement.get_offscreen(
                    scratch.animation_type,
                    monitor,
                    scratch.client_info,
                    scratch.conf.get_int("margin"),
                )
                await self.backend.move_windows([(addr, off_x, off_y) for addr in clients_addr])

        for addr in clients_addr:
            await self.backend.move_window_to_workspace(addr, self.backend.scratch_workspace(scratch.uid), silent=True)

        if have_animation:
            await asyncio.sleep(ONE_FRAME)  # Ensure the windows are on the new workspace before unsetting noanim
            await self.backend.set_window_animations(clients_addr, enabled=True)

    async def _handle_focus_tracking(self, scratch: Scratch, active_window: str, active_workspace: str, clients: ClientInfo | dict) -> None:
        """Handle focus tracking.

        Args:
            scratch: The scratchpad object
            active_window: The active window address
            active_workspace: The active workspace name
            clients: The list of clients
        """
        if not scratch.conf.get_bool("smart_focus"):
            return
        for track in self.focused_window_tracking.values():
            if scratch.have_address(track.prev_focused_window):
                track.clear()
        tracker = self.focused_window_tracking.get(scratch.uid)
        if tracker and not self.backend.is_hidden_workspace(tracker.prev_focused_window_wrkspc):
            same_workspace = tracker.prev_focused_window_wrkspc == active_workspace
            t_pfw = tracker.prev_focused_window
            client = next(filter(lambda d: d.get("address") == t_pfw, cast("list[dict]", clients)), None)
            if (
                client
                and scratch.have_address(active_window)
                and same_workspace
                and not scratch.have_address(tracker.prev_focused_window)
                and not self.backend.is_hidden_workspace(client["workspace"]["name"])
            ):
                self.log.debug("Previous scratch: %s", self.scratches.get(addr=tracker.prev_focused_window))
                await self.backend.focus_window(tracker.prev_focused_window)
