#!/usr/bin/env python3
"""
Re-records the two tutorial videos from the app's own guided tours.

  python tutorial/build_tutorial.py            # rebuild only if the screens changed
  python tutorial/build_tutorial.py --force    # always rebuild

Needs: playwright (+ chromium), numpy, Pillow-free; ffmpeg on PATH.
Set CHROME_PATH to use an installed Chrome instead of Playwright's Chromium.

Outputs (in tutorial/):
  how-to-play.mp4, extras.mp4, how-to-play.jpg, extras.jpg (posters), .frames.sha
"""
import asyncio
import base64
import datetime as dt
import functools
import hashlib
import http.server
import os
import shutil
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import wave
from pathlib import Path

import numpy as np
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tutorial"
W, H, FPS = 1080, 1920, 30
PHONE_W, PHONE_H, PHONE_DPR = 393, 852, 3
FADE = 0.25
BG = "0xFACC15"
SITE = "jagadishyerra-ops.github.io/pictionary-WordGenerator-"
RECIPE_VERSION = "1"

VIDEOS = [
    {"tour": "play", "file": "how-to-play", "title": "How to play", "sub": "A quick tour for the whole family"},
    {"tour": "extras", "file": "extras", "title": "Extras", "sub": "Word packs, your own words & pictures, backup, install"},
]


# ---------------------------------------------------------------- local web server
def serve(root: Path):
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a, **k):
            pass
    handler = functools.partial(Quiet, directory=str(root))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"


# ---------------------------------------------------------------- frame templates
STRIPES = "repeating-linear-gradient(-45deg,#FACC15 0 44px,#FDE047 44px 88px)"
BASE_CSS = f"""
*{{box-sizing:border-box;margin:0;padding:0}}
body{{width:{W}px;height:{H}px;background:{STRIPES};font-family:'Nunito','Arial Black',Arial,sans-serif;overflow:hidden;position:relative}}
.lid{{background:#DC2626;border:8px solid #18181B;border-radius:34px;box-shadow:10px 12px 0 #18181B;color:#fff;text-align:center;transform:rotate(-2deg)}}
.kick{{font-weight:900;letter-spacing:.14em;text-transform:uppercase;color:#FEF3C7}}
.big{{font-weight:900;letter-spacing:.02em;line-height:1;text-shadow:6px 6px 0 #18181B}}
.pill{{display:inline-block;background:#FACC15;color:#18181B;font-weight:900;letter-spacing:.12em;text-transform:uppercase;border-radius:999px}}
"""


def step_frame_html(shot_b64, title, idx, total):
    pw = int(1560 * PHONE_W / PHONE_H)
    return f"""<html><head><style>{BASE_CSS}
.head{{position:absolute;top:44px;left:0;right:0;display:flex;justify-content:center}}
.head .lid{{padding:18px 44px 20px}}
.head .kick{{font-size:30px}}
.head .big{{font-size:64px;margin-top:6px}}
.dots{{position:absolute;top:268px;left:0;right:0;display:flex;justify-content:center;gap:14px}}
.dot{{width:22px;height:22px;border-radius:50%;background:#fff;border:4px solid #18181B}}
.dot.on{{background:#DC2626}}
.phone{{position:absolute;left:{(W - pw - 36) // 2}px;top:318px;width:{pw + 36}px;height:{1560 + 36}px;background:#18181B;border-radius:76px;padding:18px;box-shadow:14px 16px 0 rgba(24,24,27,.35)}}
.phone img{{width:{pw}px;height:1560px;border-radius:60px;display:block;object-fit:cover}}
</style></head><body>
<div class="head"><div class="lid"><div class="kick">Pictionary Word Generator</div><div class="big">{title}</div></div></div>
<div class="dots">{''.join(f'<span class="dot{" on" if k <= idx else ""}"></span>' for k in range(total))}</div>
<div class="phone"><img src="data:image/jpeg;base64,{shot_b64}"></div>
</body></html>"""


def card_frame_html(kind, title, sub):
    if kind == "title":
        inner = f"""<div class="lid" style="padding:30px 50px 36px;max-width:920px"><div class="kick" style="font-size:36px">The family drawing game</div>
<div class="big" style="font-size:122px;margin:10px 0 14px">PICTIONARY</div><span class="pill" style="font-size:38px;padding:8px 30px">Word Generator</span></div>
<div class="t1">{title}</div><div class="t2">{sub}</div>"""
    else:
        inner = f"""<div class="t1" style="margin-top:0">Your turn!</div>
<div class="t2">Open the game and tap <b>&#9654; Tour</b><br>for this walkthrough in the app</div>
<div class="url">{SITE}</div>"""
    return f"""<html><head><style>{BASE_CSS}
.wrap{{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:0 70px;text-align:center}}
.t1{{margin-top:110px;font-size:110px;font-weight:900;color:#18181B;line-height:1.05}}
.t2{{margin-top:30px;font-size:50px;font-weight:800;color:#18181B;line-height:1.3;background:rgba(255,255,255,.9);border:6px solid #18181B;border-radius:34px;padding:26px 40px}}
.url{{margin-top:50px;font-size:40px;font-weight:900;color:#fff;background:#18181B;border-radius:24px;padding:22px 30px;word-break:break-all}}
</style></head><body><div class="wrap">{inner}</div></body></html>"""


# ---------------------------------------------------------------- soft background music
def make_music(path: Path, seconds: float, sr: int = 44100):
    t_total = int(seconds * sr)
    out = np.zeros(t_total, dtype=np.float64)
    bpm = 84
    beat = 60 / bpm
    bar = beat * 4
    midi = lambda n: 440.0 * 2 ** ((n - 69) / 12)
    chords = [[60, 64, 67, 72], [55, 62, 67, 71], [57, 60, 64, 69], [53, 57, 60, 65]]  # C G Am F
    bars = int(np.ceil(seconds / bar))
    for b in range(bars):
        notes = chords[b % 4]
        start = int(b * bar * sr)
        n = min(int(bar * sr * 1.15), t_total - start)
        if n <= 0:
            break
        tt = np.arange(n) / sr
        env = np.minimum(1, tt / 0.6) * np.exp(-tt / 6.0)
        env *= np.clip((bar * 1.15 - tt) / 0.5, 0, 1)
        pad = sum(np.sin(2 * np.pi * midi(m - 12) * tt) + 0.5 * np.sin(2 * np.pi * midi(m - 12) * 1.003 * tt) for m in notes[:3])
        out[start:start + n] += 0.05 * env * pad
        bass = np.sin(2 * np.pi * midi(notes[0] - 24) * tt) * np.exp(-tt / 1.6)
        out[start:start + n] += 0.07 * bass * np.clip((bar - tt) / 0.2, 0, 1)
        pattern = [0, 1, 2, 3, 2, 1, 2, 3]
        for k, p in enumerate(pattern):
            ps = start + int(k * beat / 2 * sr)
            pn = min(int(1.2 * sr), t_total - ps)
            if pn <= 0:
                continue
            pt = np.arange(pn) / sr
            f = midi(notes[p] + 12)
            pluck = (np.sin(2 * np.pi * f * pt) + 0.3 * np.sin(4 * np.pi * f * pt)) * np.exp(-pt / 0.35) * np.minimum(1, pt / 0.005)
            out[ps:ps + pn] += 0.045 * pluck
    fade_in, fade_out = int(1.0 * sr), int(2.0 * sr)
    out[:fade_in] *= np.linspace(0, 1, fade_in)
    out[-fade_out:] *= np.linspace(1, 0, fade_out)
    out = out / max(1e-9, np.max(np.abs(out))) * 0.32
    left = out
    right = np.concatenate([np.zeros(int(0.012 * sr)), out])[:t_total]
    stereo = np.stack([left, right], axis=1)
    pcm = (stereo * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


# ---------------------------------------------------------------- capture
async def wait_ready(pg):
    for _ in range(100):
        st = await pg.evaluate("window.pictionaryTour.state()")
        if st["ready"]:
            return st
        await pg.wait_for_timeout(100)
    raise RuntimeError("tour step did not become ready")


SEED_EXTRAS = """(() => {
  localStorage.setItem('pictionary_tour_seen_v1', '1');
  localStorage.setItem('pictionary_word_mode_v1', JSON.stringify('mix'));
  const sel = {}; ['christmas','halloween','thanksgiving','diwali','holi','desi','summer'].forEach(k => sel[k] = {easy:false, medium:false, hard:false});
  sel.diwali = {easy:true, medium:true, hard:false}; sel.holi = {easy:false, medium:false, hard:true};
  localStorage.setItem('pictionary_packs_v2', JSON.stringify(sel));
  localStorage.setItem('pictionary_custom_words_v2', JSON.stringify([
    {w:"Grandma's Hug", easy:true, medium:true, hard:false},
    {w:"Uncle Snoring", easy:false, medium:true, hard:true},
    {w:"Dad's Dosa", easy:true, medium:false, hard:false}]));
})()"""


async def draw_demo_picture(pg):
    """Draw a heart for Grandma's Hug with the real drawing pad."""
    import math
    await pg.evaluate("openDrawPad(\"Grandma's Hug\")")
    await pg.wait_for_timeout(300)
    box = await pg.locator("#padCanvas").bounding_box()
    cx, cy, s = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, box["width"] * 0.028
    await pg.locator(".pad-color").nth(1).click()
    pts = []
    for k in range(0, 101):
        t = 2 * math.pi * k / 100
        x = 16 * math.sin(t) ** 3
        y = -(13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t))
        pts.append((cx + x * s, cy + y * s))
    await pg.mouse.move(*pts[0])
    await pg.mouse.down()
    for p in pts[1:]:
        await pg.mouse.move(*p)
    await pg.mouse.up()
    await pg.locator(".pad-color").nth(0).click()
    for dx in (-0.18, 0.18):
        await pg.mouse.move(cx + dx * box["width"], cy - 0.02 * box["height"])
        await pg.mouse.down()
        await pg.mouse.move(cx + dx * box["width"] + 1, cy - 0.02 * box["height"] + 1)
        await pg.mouse.up()
    await pg.click("#padSave")
    await pg.wait_for_timeout(300)


async def capture(base_url, work: Path, chrome_path=None):
    shots = {}
    async with async_playwright() as p:
        launch = {"executable_path": chrome_path} if chrome_path else {}
        browser = await p.chromium.launch(**launch)
        fixed = dt.datetime(2026, 12, 1, 18, 30, 0)
        for v in VIDEOS:
            ctx = await browser.new_context(viewport={"width": PHONE_W, "height": PHONE_H}, device_scale_factor=PHONE_DPR,
                                            service_workers="block", locale="en-US", reduced_motion="reduce")
            # deterministic "randomness" so an unchanged app produces identical frames
            await ctx.add_init_script("(() => { let s = 20261201; Math.random = () => { s = (s * 1664525 + 1013904223) >>> 0; return s / 4294967296; }; })()")
            pg = await ctx.new_page()
            await pg.clock.set_fixed_time(fixed)
            await pg.goto(base_url + "/index.html")
            await pg.evaluate("localStorage.setItem('pictionary_tour_seen_v1','1')")
            if v["tour"] == "extras":
                await pg.evaluate(SEED_EXTRAS)
            await pg.reload()
            await pg.wait_for_timeout(600)
            if v["tour"] == "extras":
                await draw_demo_picture(pg)
            await pg.evaluate(f"window.pictionaryTour.start('{v['tour']}')")
            total = await pg.evaluate(f"window.pictionaryTour.count('{v['tour']}')")
            files = []
            for i in range(total):
                await wait_ready(pg)
                await pg.wait_for_timeout(450)
                f = work / f"{v['file']}_{i:02d}.jpg"
                await pg.screenshot(path=str(f), type="jpeg", quality=92)
                text = await pg.inner_text("#tourText")
                files.append((f, text))
                if i < total - 1:
                    await pg.evaluate("window.pictionaryTour.next()")
            shots[v["file"]] = files
            await ctx.close()

        # compose 1080x1920 frames
        page = await browser.new_page(viewport={"width": W, "height": H}, device_scale_factor=1)
        frames = {}
        for v in VIDEOS:
            seq = []
            out = work / f"{v['file']}_title.png"
            await page.set_content(card_frame_html("title", v["title"], v["sub"]))
            await page.wait_for_timeout(100)
            await page.screenshot(path=str(out))
            seq.append((out, 2.2))
            items = shots[v["file"]]
            for i, (shot, text) in enumerate(items):
                b64 = base64.b64encode(shot.read_bytes()).decode()
                out = work / f"{v['file']}_{i:02d}.png"
                await page.set_content(step_frame_html(b64, v["title"], i, len(items)))
                await page.wait_for_timeout(100)
                await page.screenshot(path=str(out))
                seq.append((out, max(2.6, min(4.2, 1.3 + len(text) / 28))))
            out = work / f"{v['file']}_end.png"
            await page.set_content(card_frame_html("end", "", ""))
            await page.wait_for_timeout(100)
            await page.screenshot(path=str(out))
            seq.append((out, 2.8))
            frames[v["file"]] = seq
        await browser.close()
    return frames


# ---------------------------------------------------------------- render
def run(cmd):
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0:
        sys.stderr.write(r.stderr[-3000:])
        raise SystemExit(f"command failed: {' '.join(cmd[:4])} ...")


def render(frames, work: Path):
    for name, seq in frames.items():
        parts = []
        for k, (png, dur) in enumerate(seq):
            tmp = work / f"{name}_scene{k:02d}.tmp.mp4"
            final = work / f"{name}_scene{k:02d}.mp4"
            vf = (f"format=yuv420p,loop=-1:1,trim=duration={dur:.2f},"
                  f"fade=t=in:st=0:d={FADE}:color={BG},fade=t=out:st={dur - FADE:.2f}:d={FADE}:color={BG}")
            run(["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(FPS), "-i", str(png), "-vf", vf,
                 "-c:v", "libx264", "-crf", "20", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-r", str(FPS),
                 "-threads", "2", str(tmp)])
            tmp.rename(final)
            parts.append(final)
        lst = work / f"{name}_list.txt"
        lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
        silent = work / f"{name}_silent.mp4"
        run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(silent)])
        total = sum(d for _, d in seq)
        music = work / f"{name}_music.wav"
        make_music(music, total + 0.5)
        tmp = work / f"{name}.tmp.mp4"
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(silent), "-i", str(music), "-map", "0:v", "-map", "1:a",
             "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-shortest", "-movflags", "+faststart", str(tmp)])
        dest = OUT / f"{name}.mp4"
        shutil.move(str(tmp), dest)
        # poster = first step frame
        poster_src = seq[1][0]
        run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(poster_src), "-vf", "scale=540:-1", "-q:v", "4", str(OUT / f"{name}.jpg")])
        print(f"  wrote {dest.relative_to(ROOT)} ({total:.1f}s)")


def frames_hash(frames):
    h = hashlib.sha256(RECIPE_VERSION.encode())
    h.update(Path(__file__).read_bytes())
    for name, seq in frames.items():
        for png, dur in seq:
            h.update(name.encode())
            h.update(f"{dur:.2f}".encode())
            h.update(png.read_bytes())
    return h.hexdigest()


def main():
    force = "--force" in sys.argv
    OUT.mkdir(exist_ok=True)
    httpd, base = serve(ROOT)
    work = Path(tempfile.mkdtemp(prefix="tutorial_"))
    try:
        print("Capturing the in-app tours...")
        frames = asyncio.run(capture(base, work, os.environ.get("CHROME_PATH")))
        digest = frames_hash(frames)
        sha_file = OUT / ".frames.sha"
        have = all((OUT / f"{v['file']}.mp4").exists() for v in VIDEOS)
        if not force and have and sha_file.exists() and sha_file.read_text().strip() == digest:
            print("Screens unchanged - videos are already up to date.")
            return
        print("Rendering videos...")
        render(frames, work)
        sha_file.write_text(digest + "\n")
    finally:
        httpd.shutdown()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
