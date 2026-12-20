"""Run a bounded, window-scoped DeskDive workflow over stdio MCP."""
import argparse
import base64
import csv
import json
import math
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import unicodedata

BIN = Path(__file__).resolve().parents[2] / "target/release"


class Stop(Exception):
    pass


def key(text):
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def validate(plan):
    def label(value):
        return isinstance(value, str) and 0 < len(key(value)) <= 128

    if not isinstance(plan, dict) or set(plan) != {"app", "steps"} or not label(plan["app"]):
        raise Stop("Expected app and steps")
    if not isinstance(plan["steps"], list) or not 1 <= len(plan["steps"]) <= 12:
        raise Stop("Expected 1 to 12 steps")
    for step in plan["steps"]:
        if (not isinstance(step, dict) or set(step) not in ({"wait"}, {"click", "expect"})
                or not all(label(s) for s in step.values())):
            raise Stop("Use wait or click with expect")
        if "click" in step and key(step["click"]) == key(step["expect"]):
            raise Stop("Expected label must differ from the target")


def recognize(jpeg, engine, lang):
    if engine == "vision":
        return json.loads(subprocess.check_output(
            [BIN / "deskdive-ocr"], input=jpeg, timeout=60))
    tsv = subprocess.check_output(
        ["tesseract", "stdin", "stdout", "-l", lang, "--psm", "11", "tsv"],
        input=jpeg, timeout=15, stderr=subprocess.DEVNULL)
    rows = csv.DictReader(tsv.decode().splitlines(), delimiter="\t", quoting=csv.QUOTE_NONE)
    page = next(rows)
    width, height = int(page["width"]), int(page["height"])
    groups = {}
    for row in rows:
        if row["level"] == "5" and row["text"].strip():
            index = tuple(row[k] for k in ("block_num", "par_num", "line_num"))
            groups.setdefault(index, []).append(row)
    lines = []
    for words in groups.values():
        x, y = (min(int(w[k]) for w in words) for k in ("left", "top"))
        right = max(int(w["left"]) + int(w["width"]) for w in words)
        bottom = max(int(w["top"]) + int(w["height"]) for w in words)
        lines.append(dict(text=" ".join(w["text"] for w in words),
                          confidence=min(float(w["conf"]) for w in words) / 100,
                          box=[x / width, y / height, (right-x) / width, (bottom-y) / height]))
    return lines


class MCP:
    def __init__(self, binary):
        self.process = subprocess.Popen([binary, "mcp", "--headless"], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE)
        self.bind(self.process.stdout, self.process.stdin)

    def bind(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.replies = queue.Queue(maxsize=2)
        self.seq = 0
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.reader:
            self.replies.put(line)
        self.replies.put(None)

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(5)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(5)

    def rpc(self, method, params):
        self.seq += 1
        msg = dict(jsonrpc="2.0", method=method, params=params)
        if not method.startswith("notifications/"):
            msg["id"] = self.seq
        self.writer.write(json.dumps(msg).encode() + b"\n")
        self.writer.flush()
        if "id" not in msg:
            return
        try:
            line = self.replies.get(timeout=30)
        except queue.Empty:
            raise Stop("MCP timeout. Check desktop state before continuing.") from None
        if not line:
            raise Stop("MCP closed")
        reply = json.loads(line)
        if reply.get("id") != self.seq or "error" in reply or reply["result"].get("isError"):
            raise Stop("MCP rejected the request. Check session state and permissions.")
        return reply["result"]

    def start(self):
        self.rpc("initialize", dict(protocolVersion="2025-06-18", capabilities={},
                                   clientInfo=dict(name="deskdive-flows", version="1")))
        self.rpc("notifications/initialized", {})

    def observe(self):
        parts = self.rpc("tools/call", dict(name="desktop_observe", arguments={}))["content"]
        return json.loads(parts[0]["text"]), base64.b64decode(parts[1]["data"], validate=True)

    def click(self, envelope, point):
        # Recheck the raw image, pointer and window after potentially slow OCR.
        check = dict(since_observation_id=envelope["observation_id"])
        result = self.rpc("tools/call", dict(name="desktop_observe", arguments=check))
        fresh = result.get("structuredContent", {})
        if fresh.get("status") != "unchanged" or any(
                fresh["envelope"][k] != envelope[k] for k in ("session_id", "generation_id", "scene_revision", "seq")):
            raise Stop("Desktop changed during OCR. No click sent.")
        envelope = fresh["envelope"]
        action = dict(click=dict(target=dict(point=point), button="left", count=1))
        args = dict(envelope=envelope, action=action)
        result = self.rpc("tools/call", dict(name="desktop_act", arguments=args))["structuredContent"]
        status = result["status"]
        if status == "executed" or (status == "verified" and "confirmed" in result["verdict"]):
            return
        raise Stop(f"Action status {status}. Check the desktop. No automatic replay.")


def matches(lines, name, bounds, window):
    result = []
    for line in lines:
        if key(line["text"]) != key(name):
            continue
        x, y, w, h = line["box"]
        if not (0 <= x < x+w <= 1 and 0 <= y < y+h <= 1):
            raise Stop("Invalid OCR rectangle")
        left = bounds["x"] + x * bounds["width"]
        top = bounds["y"] + y * bounds["height"]
        if (window["x"] <= left and left+w*bounds["width"] <= window["x"]+window["width"]
                and window["y"] <= top and top+h*bounds["height"] <= window["y"]+window["height"]):
            result.append((line["confidence"], dict(x=x+w/2, y=y+h/2)))
    return result


class Runner:
    def __init__(self, host, ocr, pause=time.sleep):
        self.host, self.ocr, self.pause = host, ocr, pause
        self.window = None
        self.frames = 0
        self.clicks = 0

    def locate(self, app, name, absent=None):
        previous = None
        for attempt in range(6):
            if attempt:
                self.pause(0.25)
            meta, jpeg = self.host.observe()
            self.frames += 1
            win = meta.get("active_window")
            if not win or win.get("app") != app or not win.get("id") or not win.get("bounds"):
                raise Stop("Expected application is not focused or window information is missing")
            identity = (win["id"], meta["envelope"]["session_id"], meta["envelope"]["generation_id"])
            if self.window is None:
                self.window = identity
            if identity != self.window:
                raise Stop("Window or session changed")
            lines = self.ocr(jpeg)
            bounds = meta["bounds"]
            if absent and matches(lines, absent, bounds, win["bounds"]):
                raise Stop("Expected result already visible before click")
            hits = matches(lines, name, bounds, win["bounds"])
            if len(hits) > 1:
                raise Stop("Ambiguous label in active window")
            if not hits or not 0.8 <= hits[0][0] <= 1:
                previous = None
                continue
            point = hits[0][1]
            geometry = (bounds, win["bounds"])
            if previous and previous[0] == geometry and previous[1] != meta["observation_id"]:
                dx = (point["x"] - previous[2]["x"]) * bounds["width"]
                dy = (point["y"] - previous[2]["y"]) * bounds["height"]
                if math.hypot(dx, dy) <= 3:
                    return meta["envelope"], point
            previous = (geometry, meta["observation_id"], point)
        raise Stop("No stable match after six observations")

    def run(self, plan, execute=False):
        validate(plan)
        for i, step in enumerate(plan["steps"], 1):
            if "wait" in step:
                self.locate(plan["app"], step["wait"])
                continue
            envelope, point = self.locate(plan["app"], step["click"], step["expect"])
            if not execute:
                return dict(status="preview", step=i, point=point)
            self.clicks += 1
            self.host.click(envelope, point)
            self.locate(plan["app"], step["expect"])
        return dict(status="complete", steps=len(plan["steps"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--binary", type=Path, default=BIN / "deskdive")
    parser.add_argument("--engine", choices=["vision", "tesseract"],
                        default="vision" if sys.platform == "darwin" else "tesseract")
    parser.add_argument("--lang", default="eng", help="Tesseract language packs")
    parser.add_argument("--execute", action="store_true", help="Allow clicks through DeskDive")
    parser.add_argument("--delay", type=int, choices=range(11), default=3)
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    validate(plan)
    time.sleep(args.delay)
    host = MCP(args.binary)
    runner = Runner(host, lambda image: recognize(image, args.engine, args.lang))
    try:
        host.start()
        result = runner.run(plan, args.execute)
        print(json.dumps(dict(result, frames=runner.frames, clicks=runner.clicks)))
    finally:
        host.close()


if __name__ == "__main__":
    try:
        main()
    except (Stop, OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError,
            TypeError, StopIteration) as error:
        sys.exit(f"Stopped: {error}")
