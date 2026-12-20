import unittest
from unittest.mock import Mock
from run import MCP, Runner, Stop, validate

PLAN = {"app": "Safari", "steps": [{"click": "Continue", "expect": "Welcome"}]}


def line(text="Continue", x=.25, confidence=.99):
    return dict(text=text, confidence=confidence, box=[x, .4, .1, .1])


class Host:
    def __init__(self, frames):
        self.frames = iter(frames)
        self.n = 0
        self.actions = []
        self.id = "1"

    def observe(self):
        self.n += 1
        frame = next(self.frames)
        bounds = dict(x=-1200, y=-50, width=1200, height=800)
        window = dict(x=-1100, y=0, width=900, height=600)
        return dict(bounds=bounds, observation_id=self.n,
                    active_window=dict(app="Safari", id=self.id, bounds=window),
                    envelope=dict(session_id="test", generation_id=1, observation_id=self.n)), frame

    def click(self, envelope, point, *, source=None):
        self.actions.append((envelope["observation_id"], point))


def runner(frames):
    return Runner(Host(frames), lambda x: x, lambda _: None)


class Tests(unittest.TestCase):
    def test_motion_and_late_result(self):
        live = runner([[], [line(x=.2)], [line()], [line()], [], [line("Welcome")], [line("Welcome")]])
        self.assertEqual(live.run(PLAN, True)["status"], "complete")
        self.assertEqual(live.host.actions, [(4, {"x": .3, "y": .45})])

    def test_outside_window_and_preview(self):
        live = runner([[line(), line(x=.89)]]*2)
        self.assertEqual(live.run(PLAN)["status"], "preview")
        self.assertFalse(live.host.actions)

    def test_no_retry_after_input(self):
        live = runner([[line()]]*8)
        with self.assertRaises(Stop):
            live.run(PLAN, True)
        self.assertEqual(len(live.host.actions), 1)

    def test_ambiguous_missing_low_confidence_and_preexisting_result(self):
        for frame in ([line(), line(x=.5)], [], [line(confidence=.5)],
                      [line(), line("Welcome")], [line("Continue anyway")]):
            live = runner([frame]*6)
            with self.assertRaises(Stop):
                live.run(PLAN, True)
            self.assertFalse(live.host.actions)

    def test_window_changed(self):
        live = runner([[line()]]*2)
        live.pause = lambda _: setattr(live.host, "id", "2")
        with self.assertRaises(Stop):
            live.run(PLAN, True)
        self.assertFalse(live.host.actions)

    def test_bad_future_step_rejected_up_front(self):
        with self.assertRaises(Stop):
            validate(dict(PLAN, steps=PLAN["steps"] + [{"click": "Buy"}]))

    def test_changed_frame_blocks_input(self):
        host = Mock()
        host.rpc.return_value = {"content": []}
        with self.assertRaises(Stop):
            MCP.click(host, {"observation_id": 1}, {})
        self.assertEqual(host.rpc.call_count, 1)

    def test_fresh_envelope_and_no_replay_on_uncertain_status(self):
        old = dict(observation_id=1, generation_id=1, session_id="s", scene_revision=1, seq=4)
        for status in ("applied_unverified", "reviewing", "planned", "verified"):
            host = Mock()
            host.rpc.side_effect = [
                dict(structuredContent=dict(status="unchanged", envelope=dict(old, observation_id=2))),
                dict(structuredContent=dict(status=status, verdict={"uncertain": {}}))]
            with self.assertRaises(Stop):
                MCP.click(host, old, {"x": .3, "y": .4})
            self.assertEqual(host.rpc.call_count, 2)
            self.assertEqual(host.rpc.call_args.args[1]["arguments"]["envelope"]["observation_id"], 2)


if __name__ == "__main__":
    unittest.main()
