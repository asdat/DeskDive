import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock

from history_store import History
from run import MCP, Runner, Stop
from test_run import Host, PLAN, line


class Screen(Host):
    """Emulate MCP's raw-frame comparison, including the fresh observation ID."""
    def __init__(self, frames):
        super().__init__(frames)
        self.changed = 1
        self.moves = False
        self.pointer = dict(point=dict(x=.1, y=.1), left=False, right=False, scroll=0)

    def observe(self):
        meta, frame = super().observe()
        meta["pointer"] = self.pointer
        meta["envelope"].update(scene_revision=0, seq=1)
        self.current = meta
        return meta, frame

    click = MCP.click

    def rpc(self, method, params):
        if params["name"] == "desktop_act":
            self.actions.append(params["arguments"])
            return dict(structuredContent=dict(status="executed"))
        if self.changed:
            self.changed -= 1
            changed = dict(self.current)
            if self.moves:
                changed["pointer"] = dict(self.pointer, point=dict(x=.2, y=.1))
            return dict(content=[dict(text=json.dumps(changed))])
        return dict(structuredContent=dict(status="unchanged",
                    envelope=dict(self.current["envelope"], observation_id=100)))


def flow(host, **kwargs):
    return Runner(host, lambda x: x, lambda _: None, recover=True, **kwargs)


class AdaptiveTests(unittest.TestCase):
    def test_native_target_without_visible_label_and_negative_desktop(self):
        host = Host([[], [], [line("Welcome")], [line("Welcome")]])
        ax = Mock(return_value=dict(status="found", role="AXButton", box=[.1, .2, .2, .1]))
        live = flow(host, native=ax)
        live.run(PLAN, True)
        self.assertEqual(len(host.actions), 1)
        self.assertAlmostEqual(host.actions[0][1]["x"], 280 / 1199)
        self.assertAlmostEqual(host.actions[0][1]["y"], 200 / 799)
        self.assertEqual(ax.call_count, 2)

    def test_no_ocr_fallback_for_blocked_or_missing_control(self):
        for status in ("blocked", "permission", "ambiguous", "missing", "focus", "limit"):
            host = Host([[line()]]*6)
            with self.assertRaises(Stop):
                flow(host, native=Mock(return_value=dict(status=status))).run(PLAN, True)
            self.assertFalse(host.actions)

    def test_refreshes_coordinates_only_before_input(self):
        host = Screen([[line()]]*2 + [[line(x=.5)]]*2 + [[line("Welcome")]]*2)
        live = flow(host)
        live.run(PLAN, True)
        self.assertEqual((live.recoveries, len(host.actions)), (1, 1))
        self.assertEqual(host.actions[0]["action"]["click"]["target"]["point"]["x"], .55)
        self.assertEqual(host.actions[0]["envelope"]["observation_id"], 100)

    def test_pointer_change_or_second_stale_frame_stops(self):
        for moves in (True, False):
            host = Screen([[line()]]*4)
            host.changed = 2
            host.moves = moves
            with self.assertRaises(Stop):
                flow(host).run(PLAN, True)
            self.assertFalse(host.actions)
            self.assertEqual(host.n, 2 if moves else 4)

    def test_recover_timeout_and_late_result(self):
        host = Screen([[line()]]*3 + [[]]*7 + [[line("Welcome")]]*2)
        host.changed = 0
        live = flow(host)
        live.ocr = Mock(side_effect=[subprocess.TimeoutExpired("ocr", 1)] +
                        [[line()]]*2 + [[]]*7 + [[line("Welcome")]]*2)
        live.run(PLAN, True)
        self.assertEqual(len(host.actions), 1)

    def test_no_memory_for_failed_step_or_repeat_after_click(self):
        host = Screen([[line()]]*2 + [[]]*10)
        host.changed = 0
        store = Mock()
        store.delay.return_value = 0
        with self.assertRaises(Stop):
            flow(host, history=store).run(PLAN, True)
        self.assertEqual(len(host.actions), 1)
        store.record.assert_not_called()

    def test_history_persists_only_verified_timings_and_reduces_polls(self):
        class Timed(Host):
            clock = 0
            def observe(self):
                meta, _ = super().observe()
                if not self.actions:
                    return meta, [line()]
                return meta, [line("Welcome")] if self.clock >= .75 else []

            def pause(self, seconds):
                self.clock += seconds

        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            for expected in [6, 4]:
                history = History(directory)
                host = Timed([[]]*6)
                Runner(host, lambda x: x, host.pause, history=history).run(PLAN, True)
                self.assertEqual(host.n, expected)
                self.assertEqual(len(host.actions), 1)
                history.close()
            raw = (directory / "timings.sqlite3").read_bytes()
            for word in (b"Safari", b"Continue", b"Welcome"):
                self.assertNotIn(word, raw)

    def test_limit_and_clamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = History(Path(tmp))
            for i in range(257):
                history.record(str(i), 5000)
            self.assertEqual(history.delay("0"), 0)
            self.assertEqual(history.delay("256"), 1.5)
            history.close()


if __name__ == "__main__":
    unittest.main()
