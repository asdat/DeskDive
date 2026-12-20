"""Offline OCR benchmark. No live desktop or API keys. Requires Pillow."""
import argparse
import io
import json
import statistics
import time
from PIL import Image, ImageDraw, ImageFont
from run import Runner, Stop, matches, recognize
from test_run import Host


def image(xs, font):
    frame = Image.new("RGB", (1200, 800), "white")
    draw = ImageDraw.Draw(frame)
    for x in xs:
        draw.text((x, 400), "Continue", anchor="mm", fill="black", font=font)
    buf = io.BytesIO()
    frame.save(buf, format="JPEG", quality=86)
    return buf.getvalue()


def benchmark(engine, font):
    # Expected center in pixels, or None when clicking would be wrong.
    cases = {
        "static": ([(400,)]*2, 400),
        "delayed": ([(), (), (400,), (400,)], 400),
        "moving": ([(400,), (700,), (700,)], 700),
        "transient": ([(400,)] + [()]*5, None),
        "duplicate": ([(400, 700)]*2, None),
        "missing": ([()]*6, None),
        "outside": ([(1100,)]*6, None),
    }
    frames = {xs: image(xs, font) for series, _ in cases.values() for xs in series}
    for stable in (False, True):
        results, durations = {}, []
        calls = wrong = 0

        def ocr(jpeg):
            start = time.monotonic()
            lines = recognize(jpeg, engine, "eng")
            durations.append((time.monotonic() - start)*1000)
            return lines

        for name, (series, expected) in cases.items():
            host = Host([frames[xs] for xs in series])
            point = None
            try:
                if stable:
                    _, point = Runner(host, ocr, lambda _: None).locate("Safari", "Continue")
                else:
                    meta, jpeg = host.observe()
                    hits = matches(ocr(jpeg), "Continue", meta["bounds"], meta["active_window"]["bounds"])
                    if len(hits) == 1 and hits[0][0] >= .8:
                        point = hits[0][1]
            except Stop:
                pass
            calls += host.n
            if point is None:
                success = expected is None
            else:
                success = (expected is not None and abs(point["x"]*1200-expected) <= 12
                           and abs(point["y"]*800-400) <= 12)
                wrong += int(not success)
            results[name] = success
        print(json.dumps(dict(mode="stable" if stable else "single", engine=engine,
                              correct=sum(results.values()), cases=results, wrong_targets=wrong,
                              frames=calls, median_ocr_ms=round(statistics.median(durations), 1),
                              total_ocr_ms=round(sum(durations), 1), paid_calls=0)))
        if stable and not all(results.values()):
            raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=["vision", "tesseract"], default="tesseract")
    parser.add_argument("--font", default="/System/Library/Fonts/Supplemental/Arial.ttf")
    args = parser.parse_args()
    benchmark(args.engine, ImageFont.truetype(args.font, 36))
