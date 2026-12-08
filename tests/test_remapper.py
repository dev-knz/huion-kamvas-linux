import asyncio
import os
import signal
import tempfile
import unittest
from unittest.mock import patch

from kamvas_bridge.actions import (
    ActionEmitter,
    ActionInvocation,
    DisabledAction,
    KeyboardShortcutAction,
    ScrollAction,
    parse_action,
)
from kamvas_bridge.config import parse_config
from kamvas_bridge.diagnostics import (
    VIRTUAL_KEYBOARD_NAME,
    VIRTUAL_KEYBOARD_PRODUCT_ID,
    VIRTUAL_POINTER_NAME,
    VIRTUAL_PRODUCT_ID,
)
from kamvas_bridge.remapper import (
    BTN_0,
    BTN_1,
    BTN_6,
    BTN_LEFT,
    EV_KEY,
    EV_REL,
    REL_HWHEEL,
    REL_HWHEEL_HI_RES,
    REL_WHEEL,
    REL_WHEEL_HI_RES,
    EventTranslator,
    RemapperError,
    _acquire_instance_lock,
    _create_virtual_devices,
    _format_dial_summary,
    _run_hotplug_session,
)


class FakeUInput:
    instances: list["FakeUInput"] = []

    def __init__(self, capabilities: dict[int, list[int]], **properties: object):
        self.capabilities = capabilities
        self.properties = properties
        self.device = f"/dev/input/event{len(self.instances)}"
        self.closed = False
        self.instances.append(self)

    def close(self) -> None:
        self.closed = True


class RemapperTests(unittest.TestCase):
    def test_maps_positive_and_negative_top_dial_without_reversing_sign(self) -> None:
        translator = EventTranslator()

        positive = translator.translate(EV_REL, REL_WHEEL, 1)
        negative = translator.translate(EV_REL, REL_WHEEL, -1)

        self.assertEqual(positive, ActionInvocation(ScrollAction(REL_WHEEL, 1)))
        self.assertEqual(negative, ActionInvocation(ScrollAction(REL_WHEEL, -1)))

    def test_maps_bottom_dial_to_zoom(self) -> None:
        translator = EventTranslator()

        positive = translator.translate(EV_REL, REL_HWHEEL, 1)
        negative = translator.translate(EV_REL, REL_HWHEEL, -1)

        self.assertEqual(positive, ActionInvocation(parse_action("zoom_in")))
        self.assertEqual(negative, ActionInvocation(parse_action("zoom_out")))

    def test_ignores_high_resolution_companion_events(self) -> None:
        translator = EventTranslator()

        self.assertIsNone(translator.translate(EV_REL, REL_WHEEL_HI_RES, 120))
        self.assertIsNone(translator.translate(EV_REL, REL_HWHEEL_HI_RES, -120))

    def test_btn_zero_runs_default_ctrl_z_only_on_press(self) -> None:
        translator = EventTranslator()

        pressed = translator.translate(EV_KEY, BTN_0, 1)

        self.assertEqual(pressed, ActionInvocation(parse_action("ctrl+z")))
        self.assertIsInstance(pressed.action, KeyboardShortcutAction)
        self.assertIsNone(translator.translate(EV_KEY, BTN_0, 0))
        self.assertIsNone(translator.translate(EV_KEY, BTN_0, 2))

    def test_disabled_buttons_are_consumed_without_output_action(self) -> None:
        invocation = EventTranslator().translate(EV_KEY, BTN_6, 1)

        self.assertIsNotNone(invocation)
        assert invocation is not None
        self.assertIsInstance(invocation.action, DisabledAction)

    def test_btn_zero_through_six_are_available(self) -> None:
        translator = EventTranslator()

        for code in range(BTN_0, BTN_6 + 1):
            with self.subTest(code=code):
                self.assertIsNotNone(translator.translate(EV_KEY, code, 1))

    def test_custom_button_mapping_is_used(self) -> None:
        config = parse_config('[buttons]\nBTN_1 = "alt+tab"\n')

        invocation = EventTranslator(config).translate(EV_KEY, BTN_1, 1)

        self.assertEqual(invocation, ActionInvocation(parse_action("alt+tab")))

    def test_unmapped_key_codes_are_ignored_including_btn_stylus(self) -> None:
        translator = EventTranslator()

        self.assertIsNone(translator.translate(EV_KEY, 0x14B, 1))
        self.assertIsNone(translator.translate(EV_KEY, 999, 1))

    def test_relative_event_magnitude_repeats_configured_action(self) -> None:
        invocation = EventTranslator().translate(EV_REL, REL_HWHEEL, 3)

        self.assertEqual(invocation, ActionInvocation(parse_action("zoom_in"), repeat=3))

    def test_creates_separate_pointer_and_keyboard_devices(self) -> None:
        FakeUInput.instances = []

        pointer, keyboard = _create_virtual_devices(FakeUInput)

        self.assertIs(pointer, FakeUInput.instances[0])
        self.assertIs(keyboard, FakeUInput.instances[1])
        self.assertEqual(pointer.properties["name"], VIRTUAL_POINTER_NAME)
        self.assertEqual(pointer.properties["product"], VIRTUAL_PRODUCT_ID)
        self.assertEqual(keyboard.properties["name"], VIRTUAL_KEYBOARD_NAME)
        self.assertEqual(
            keyboard.properties["product"], VIRTUAL_KEYBOARD_PRODUCT_ID
        )
        self.assertNotEqual(
            pointer.properties["product"], keyboard.properties["product"]
        )
        self.assertEqual(pointer.capabilities[EV_KEY], [BTN_LEFT])
        self.assertNotIn(EV_REL, keyboard.capabilities)

    def test_formats_dial_summary_from_configured_actions(self) -> None:
        config = parse_config(
            '[top_dial]\nclockwise = "scroll_down"\ncounterclockwise = "scroll_up"\n'
            '[bottom_dial]\nclockwise = "ctrl+s"\ncounterclockwise = "disabled"\n'
        )

        self.assertEqual(
            _format_dial_summary(config),
            "top dial -> scroll_down/scroll_up; bottom dial -> ctrl+s/disabled",
        )

    def test_instance_lock_closes_file_when_lock_is_already_held(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            opened_handles: list[object] = []
            real_open = open

            def tracking_open(*args: object, **kwargs: object) -> object:
                handle = real_open(*args, **kwargs)
                opened_handles.append(handle)
                return handle

            with patch.dict(os.environ, {"XDG_RUNTIME_DIR": directory}):
                first = _acquire_instance_lock()
                assert first is not None
                try:
                    with (
                        patch("builtins.open", side_effect=tracking_open),
                        self.assertRaisesRegex(RemapperError, "already running"),
                    ):
                        _acquire_instance_lock()
                    self.assertEqual(len(opened_handles), 1)
                    self.assertTrue(getattr(opened_handles[0], "closed"))
                finally:
                    first.close()

    def test_instance_lock_skips_when_xdg_runtime_dir_is_empty(self) -> None:
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}):
            self.assertIsNone(_acquire_instance_lock())

    def test_hotplug_session_exits_cleanly_on_sigterm(self) -> None:
        class DummyOutput:
            def write(self, event_type: int, code: int, value: int) -> None:
                pass

            def syn(self) -> None:
                pass

        async def run_and_terminate() -> int:
            loop = asyncio.get_running_loop()
            loop.call_later(0.02, os.kill, os.getpid(), signal.SIGTERM)
            return await _run_hotplug_session(
                ActionEmitter(DummyOutput(), DummyOutput()),
                EventTranslator(),
                object,
                scan_interval=1.0,
            )

        with patch("kamvas_bridge.remapper._keypad_devices", return_value=[]):
            status = asyncio.run(run_and_terminate())

        self.assertEqual(status, 0)


if __name__ == "__main__":
    unittest.main()
