"""Run a bounded, window-scoped DeskDive workflow over stdio MCP."""
import argparse
import base64
import csv
import json
import math
import sqlite3
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import unicodedata

from history_store import History

BIN = Path(__file__).resolve().parents[2] / "target/release"


class Stop(Exception):
    pass


class StaleFrame(Stop):
    """Raised only before submitting input to MCP."""


def accessibility(window, name):
    payload = json.dumps(dict(id=window["id"], name=name)).encode()
    return json.loads(subprocess.check_output([BIN / "deskdive-ax"], input=payload, timeout=5))


def native_hit(result, bounds, window):
    status = result["status"]
    if status == "missing":
        return []
    if status != "found":
        raise Stop(f"Accessibility lookup stopped ({status})")
    x, y, w, h = result["box"]
    if not (0 <= x < x+w <= 1.000001 and 0 <= y < y+h <= 1.000001):
        raise Stop("Invalid Accessibility bounds")
    # AX uses points relative to the focused window. MCP uses full-screen pixels.
    point = {}
    for axis, length, center in (("x", "width", x+w/2), ("y", "height", y+h/2)):
        offset = window[axis] - bounds[axis] + center * window[length]
        if not 0 <= offset < bounds[length]:
            raise Stop("Accessibility target outside capture")
        point[axis] = min(1, offset / max(1, bounds[length]-1))
    return [(1, point)]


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


def same_context(latest, source):
    pointer = latest.get("pointer")
    return (pointer and not any(pointer.get(k) for k in ("left", "right", "scroll"))
            and all(latest.get(k) == source.get(k) for k in
                    ("active_window", "pointer", "bounds", "monitors"))
            and all(latest["envelope"][k] == source["envelope"][k] for k in
                    ("session_id", "generation_id", "scene_revision", "seq")))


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

    def click(self, envelope, point, *, source=None):
        # Recheck the raw image, pointer and window after potentially slow OCR.
        check = dict(since_observation_id=envelope["observation_id"])
        result = self.rpc("tools/call", dict(name="desktop_observe", arguments=check))
        fresh = result.get("structuredContent", {})
        if fresh.get("status") != "unchanged" and source and source.get("pointer"):
            # Never follow user input, an intervening command or a focus change.
            latest = json.loads(result["content"][0]["text"])
            if same_context(latest, source):
                raise StaleFrame("Screen changed before input")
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
    def __init__(self, host, ocr, pause=time.sleep, *, native=None, history=None, recover=False):
        self.native = native
        self.history = history
        self.recover = recover
        self.recoveries = 0
        self.last = None
        self.host, self.ocr, self.pause = host, ocr, pause
        self.window = None
        self.frames = 0
        self.clicks = 0

    def locate(self, app, name, absent=None, *, anchor=None, attempts=6):
        previous = None
        for attempt in range(attempts):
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
            if anchor and not same_context(meta, anchor):
                raise Stop("Desktop interaction during recovery")
            try:
                lines = self.ocr(jpeg)
            except subprocess.TimeoutExpired:
                if not self.recover or attempt + 1 == attempts or self.recoveries >= 2:
                    raise
                self.recoveries += 1
                previous = None
                continue
            bounds = meta["bounds"]
            if absent and matches(lines, absent, bounds, win["bounds"]):
                raise Stop("Expected result already visible before click")
            role = None
            if absent and self.native:
                result = self.native(win, name)
                hits = native_hit(result, bounds, win["bounds"])
                role = result.get("role")
            else:
                hits = matches(lines, name, bounds, win["bounds"])
            if len(hits) > 1:
                raise Stop("Ambiguous label in active window")
            if not hits or not 0.8 <= hits[0][0] <= 1:
                previous = None
                continue
            point = hits[0][1]
            geometry = (bounds, win["bounds"], role)
            if previous and previous[0] == geometry and previous[1] != meta["observation_id"]:
                dx = (point["x"] - previous[2]["x"]) * bounds["width"]
                dy = (point["y"] - previous[2]["y"]) * bounds["height"]
                if math.hypot(dx, dy) <= 3:
                    self.last = meta
                    return meta["envelope"], point
            previous = (geometry, meta["observation_id"], point)
        raise Stop(f"No stable match after {attempts} observations")

    def run(self, plan, execute=False):
        validate(plan)
        for i, step in enumerate(plan["steps"], 1):
            if "wait" in step:
                self.locate(plan["app"], step["wait"])
                continue
            delay = 0
            if self.history and execute:
                fingerprint = self.history.fingerprint(plan, i, "ax" if self.native else "ocr")
                delay = self.history.delay(fingerprint)
            anchor = None
            for retry in range(2):
                envelope, point = self.locate(plan["app"], step["click"], step["expect"], anchor=anchor)
                if not execute:
                    return dict(status="preview", step=i, point=point)
                try:
                    if self.recover:
                        self.host.click(envelope, point, source=self.last)
                    else:
                        self.host.click(envelope, point)
                except StaleFrame:
                    if retry or not self.recover:
                        raise
                    anchor = self.last
                    self.recoveries += 1
                    continue
                self.clicks += 1
                break
            if delay:
                self.pause(delay)
            start = self.frames
            self.locate(plan["app"], step["expect"], attempts=10 if self.recover else 6)
            if self.history:
                # Learn only from verified effects. Never use history to select a target.
                try:
                    self.history.record(fingerprint, (self.frames - start - 2) * 250)
                except sqlite3.Error:
                    print("Step verified but timing history could not be saved.", file=sys.stderr)
                    self.history = None
        return dict(status="complete", steps=len(plan["steps"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    parser.add_argument("--binary", type=Path, default=BIN / "deskdive")
    parser.add_argument("--engine", choices=["vision", "tesseract"],
                        default="vision" if sys.platform == "darwin" else "tesseract")
    parser.add_argument("--lang", default="eng", help="Tesseract language packs")
    parser.add_argument("--accessibility", action="store_true", help="Require a native macOS control for clicks")
    parser.add_argument("--recover", action="store_true", help="Allow bounded read-only retries")
    parser.add_argument("--memory", action="store_true", help="Learn local wait times from successful steps")
    parser.add_argument("--execute", action="store_true", help="Allow clicks through DeskDive")
    parser.add_argument("--delay", type=int, choices=range(11), default=3)
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    validate(plan)
    if args.accessibility and (sys.platform != "darwin" or not (BIN / "deskdive-ax").is_file()):
        parser.error("--accessibility requires the macOS deskdive-ax helper")
    if args.accessibility:
        check = subprocess.run([BIN / "deskdive-ax", "--check"], capture_output=True, timeout=5)
        if check.returncode:
            raise Stop("Accessibility unavailable. Check macOS Privacy & Security > Accessibility.")
    time.sleep(args.delay)
    host = MCP(args.binary)
    history = None
    try:
        if args.memory and args.execute:
            history = History()
        runner = Runner(host, lambda image: recognize(image, args.engine, args.lang),
                        native=accessibility if args.accessibility else None,
                        history=history, recover=args.recover)
        host.start()
        result = runner.run(plan, args.execute)
        print(json.dumps(dict(result, frames=runner.frames, clicks=runner.clicks, recoveries=runner.recoveries)))
    finally:
        host.close()
        if history:
            history.close()


if __name__ == "__main__":
    try:
        main()
    except (Stop, OSError, sqlite3.Error, subprocess.SubprocessError, ValueError, KeyError, IndexError,
            TypeError, StopIteration) as error:
        sys.exit(f"Stopped: {error}")
