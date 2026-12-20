"""Client side of the optional Rust FakeDesktop integration test."""
import sys
from pathlib import Path
import json
from run import MCP, Runner
from test_run import line


class Pipe(MCP):
    def __init__(self):
        self.bind(sys.stdin.buffer.raw, sys.stdout.buffer)


host = Pipe()
host.start()
labels = iter(["Continue"]*2 + ["Welcome"]*2 + ["Back"]*2 + ["Continue"]*2)


def scripted_ocr(jpeg):
    assert jpeg.startswith(b"\xff\xd8")
    return [line(next(labels))]


runner = Runner(host, scripted_ocr, lambda _: None, recover=True)
plan = json.loads(Path(__file__).with_name("example.json").read_text())
outcome = runner.run(plan, execute=True)
assert outcome["status"] == "complete"
assert runner.clicks == 2
