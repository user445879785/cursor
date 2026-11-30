"""
Screen Guide - talk to Claude about what's on your screen; it answers out loud
and draws circles + labels where you should click. You do the clicking.

Hotkeys (global, work while any app is focused):
  F9   HOLD while you talk, release to send (screenshot + your question)
  F6   do the current step for me (it clicks / types in your place)
  F10  wrong! (look again and try something else)
  F7   "what's next?" (new screenshot) - usually not needed: clicking the
       red circle moves on by itself
  F8   clear the circles / stop talking
In this CMD window you can also TYPE a question and press Enter.
Empty Enter = same as F7. Type  new  for a new task,  q  to quit.

Run:  run.bat   (or: .venv\\Scripts\\python screen_guide.py)
Test the overlay without the API:  run.bat --demo
"""

import base64
import ctypes
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk

# --------------------------------------------------------------------------
# Settings (override with environment variables if you like)
# --------------------------------------------------------------------------
GUIDE_MODE = os.environ.get("GUIDE_MODE", "").lower()     # "pro" (Claude Code, no API key) or "api"; auto if empty
CC_MODEL = os.environ.get("GUIDE_CC_MODEL", "opus")        # Pro mode model alias: opus / sonnet (faster)
MODEL = os.environ.get("GUIDE_MODEL", "claude-opus-5-5")   # API mode model
EFFORT = os.environ.get("GUIDE_EFFORT", "low")             # low = faster, medium/high = more careful
WHISPER_MODEL = os.environ.get("GUIDE_WHISPER", "base")    # tiny / base / small (small = better accents, slower)
VOICE_OUT = os.environ.get("GUIDE_VOICE", "1") != "0"      # 0 = no spoken answers
TTS_VOICE = os.environ.get("GUIDE_TTS_VOICE", "en-US-AndrewMultilingualNeural")  # or en-US-AvaMultilingualNeural, en-GB-RyanNeural
TTS_RATE = os.environ.get("GUIDE_TTS_RATE", "+5%")
KEY_TALK, KEY_NEXT, KEY_CLEAR, KEY_DO, KEY_WRONG = "f9", "f7", "f8", "f6", "f10"
CLICK_RADIUS = 45          # a click this close (px) to a circle counts as "clicked it"
ADVANCE_DELAY = 1.2        # seconds after your last circle click before it looks at the new screen
OVERLAY_SECONDS = 90        # circles disappear after this long
HISTORY_TURNS = 6           # how many earlier Q/A pairs Claude remembers (text only, no old images)

HERE = os.path.dirname(os.path.abspath(__file__))

# quiet the Hugging Face download warnings (speech model)
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_VERBOSITY", "error")
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

# Coordinates must be real pixels on high-DPI screens (125%, 150% scaling)
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def log(msg):
    print(msg, flush=True)


# --------------------------------------------------------------------------
# Screen capture
# --------------------------------------------------------------------------
class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cursor_pos():
    p = _POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def current_monitor():
    """The monitor the mouse is on: dict(left, top, width, height)."""
    import mss
    with (mss.MSS() if hasattr(mss, "MSS") else mss.mss()) as sct:
        mons = sct.monitors[1:]
        cx, cy = cursor_pos()
        for m in mons:
            if m["left"] <= cx < m["left"] + m["width"] and m["top"] <= cy < m["top"] + m["height"]:
                return dict(m)
        return dict(mons[0])


def capture(mon):
    """Screenshot of one monitor, downscaled for the model, with a light pixel ruler.
    Returns (png_bytes, scale) where real_px = model_px / scale."""
    import mss
    from PIL import Image, ImageDraw

    with (mss.MSS() if hasattr(mss, "MSS") else mss.mss()) as sct:
        raw = sct.grab(mon)
    img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")

    w, h = img.size
    scale = min(1.0, (1_150_000 / (w * h)) ** 0.5, 1568 / max(w, h))
    if scale < 1.0:
        img = img.resize((round(w * scale), round(h * scale)), Image.LANCZOS)

    # Ruler ticks on the edges every 100 model-pixels: helps the model give accurate coordinates
    d = ImageDraw.Draw(img)
    W, H = img.size
    for x in range(100, W, 100):
        d.line([(x, 0), (x, 8)], fill=(255, 0, 255), width=1)
        d.text((x + 2, 8), str(x), fill=(255, 0, 255))
    for y in range(100, H, 100):
        d.line([(0, y), (8, y)], fill=(255, 0, 255), width=1)
        d.text((10, y - 5), str(y), fill=(255, 0, 255))

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), scale, img.size


# --------------------------------------------------------------------------
# Voice in (push-to-talk, local Whisper - free, offline after first download)
# --------------------------------------------------------------------------
class Recorder:
    RATE = 16000

    def __init__(self):
        self.stream = None
        self.chunks = []
        self.model = None
        self._load_lock = threading.Lock()

    def load(self):
        """Load the speech model (at startup, in the background, so F9 answers fast)."""
        with self._load_lock:
            if self.model is None:
                from faster_whisper import WhisperModel
                self.model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")

    def start(self):
        import sounddevice as sd
        self.chunks = []
        self.stream = sd.InputStream(samplerate=self.RATE, channels=1, dtype="float32",
                                     callback=lambda data, *_: self.chunks.append(data.copy()))
        self.stream.start()

    def stop_and_transcribe(self):
        import numpy as np
        if not self.stream:
            return ""
        self.stream.stop()
        self.stream.close()
        self.stream = None
        if not self.chunks:
            return ""
        audio = np.concatenate(self.chunks)[:, 0]
        if len(audio) < self.RATE * 0.4:      # under 0.4 s = accidental press
            return ""
        self.load()
        segments, _ = self.model.transcribe(audio, language="en", vad_filter=True)
        return " ".join(s.text.strip() for s in segments).strip()


# --------------------------------------------------------------------------
# Voice out (Windows built-in speech, no install)
# --------------------------------------------------------------------------
class Speaker:
    """Natural Microsoft neural voice (edge-tts, needs internet). No robotic fallback:
    if the voice service doesn't answer, the text is only shown.
    It only ever speaks AFTER you've sent your question, and pressing F9/F8 cuts it off,
    so it never talks over you."""

    def __init__(self):
        self.gen = 0          # bumps on every stop/say so stale audio never plays

    def stop(self):
        self.gen += 1
        try:
            import sounddevice as sd
            sd.stop()
        except Exception:
            pass

    def say(self, text):
        if not VOICE_OUT or not text:
            return
        self.stop()
        gen = self.gen
        threading.Thread(target=self._neural, args=(text, gen), daemon=True).start()

    @staticmethod
    async def _fetch(text):
        import edge_tts
        mp3 = bytearray()
        async for chunk in edge_tts.Communicate(text, TTS_VOICE, rate=TTS_RATE).stream():
            if chunk["type"] == "audio":
                mp3 += chunk["data"]
        if not mp3:
            raise RuntimeError("no audio")
        return bytes(mp3)

    async def _fetch_fastest(self, text):
        """The voice service sometimes takes 10 s+ to answer one request. If the first
        request hasn't finished after 1.5 s, send a second one and play whichever wins."""
        import asyncio
        tasks = [asyncio.ensure_future(self._fetch(text))]
        done, _ = await asyncio.wait(tasks, timeout=1.5)
        if not done:
            tasks.append(asyncio.ensure_future(self._fetch(text)))
        try:
            for fut in asyncio.as_completed(tasks, timeout=20):
                try:
                    return await fut
                except asyncio.TimeoutError:
                    raise
                except Exception:
                    continue
            raise RuntimeError("voice service failed")
        finally:
            for t in tasks:
                t.cancel()

    def _neural(self, text, gen):
        try:
            import asyncio
            import av
            import numpy as np
            import sounddevice as sd

            mp3 = asyncio.run(self._fetch_fastest(text))
            if gen != self.gen:
                return
            container = av.open(io.BytesIO(mp3))
            resampler = av.AudioResampler(format="flt", layout="mono", rate=24000)
            parts = []
            for frame in container.decode(audio=0):
                for f in resampler.resample(frame):
                    parts.append(f.to_ndarray().reshape(-1))
            container.close()
            if gen != self.gen or not parts:
                return
            sd.play(np.concatenate(parts), 24000)
        except Exception as e:
            if gen == self.gen:
                log(f"  (voice service didn't answer: {e.__class__.__name__} - read the text above)")

    def warm_up(self):
        """First neural-voice request is slow (connection setup); do it silently at startup."""
        def run():
            try:
                import asyncio
                asyncio.run(asyncio.wait_for(self._fetch("ready"), 20))
            except Exception:
                pass
        if VOICE_OUT:
            threading.Thread(target=run, daemon=True).start()


# --------------------------------------------------------------------------
# Claude
# --------------------------------------------------------------------------
SYSTEM = """You are a screen guide sitting next to a structural engineer. They use desktop \
software such as Revit, Dynamo, AutoCAD, Advance Design, Robot, ETABS, Excel and Windows itself. \
They tell you what they want to do; you see a screenshot of their screen and point to exactly \
where they should click. They do the clicking, not you.

The screenshot is {W}x{H} pixels. Magenta ruler ticks on the top and left edges mark every 100 px; \
use them to give accurate coordinates. Coordinates are the CENTER of the element to click, in \
this screenshot's pixel space.

Rules:
- How many steps: if step 1 opens a menu, dialog, tab or otherwise changes the screen, give ONLY \
step 1 (you get a new screenshot right after they click). Only when 2 or 3 targets are all \
visible right now and clicking one won't change the screen (e.g. fields in an open dialog) give \
them all, in order, max 3. They are shown numbered 1, 2, 3.
- After they click your circle(s) you automatically get a new screenshot; continue from there.
- If the thing they need is not visible, point at what reveals it (a tab, menu, scroll bar, \
expand arrow) and say so.
- "label" is a very short instruction shown next to the circle and must START with the action \
verb: "Click ...", "Double-click ...", "Right-click ...", or "Type <exact text>". Max 6 words. \
The user can press a key to have the program do the step for them, so the verb must be right.
- "say" is spoken aloud: ONE short, natural sentence, two at most, ALWAYS in English \
(whatever language the screen or the question is in). Say briefly what the click does, \
e.g. "Right-click Structure to open the menu where you create a new level." \
No coordinates, no markdown.
- If you are not sure which element it is, say so honestly and point to the most likely one.
- Use the software notes below when they apply. Don't guess a procedure: if you don't really \
know how the software does it, say so instead of sending them to a random button.
- If the user says your last step was wrong, don't repeat it; look again and try another way.
- Never invent buttons that are not on the screen. If the software can't do what they ask, say so.
- If the task is finished, set done=true and steps=[].
- For typing, give the field as a step and put the exact text in the label, e.g. "Type 3.06".
"""


def _load_notes():
    folder = os.path.join(HERE, "knowledge")
    notes = []
    if os.path.isdir(folder):
        for name in sorted(os.listdir(folder)):
            if name.endswith((".md", ".txt")):
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    notes.append(f.read().strip())
    if not notes:
        return ""
    return "\n\nSOFTWARE NOTES (verified, trust these over your memory):\n\n" + "\n\n".join(notes)


SYSTEM += _load_notes().replace("{", "{{").replace("}", "}}")

SCHEMA = {
    "type": "object",
    "properties": {
        "say": {"type": "string"},
        "steps": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "label": {"type": "string"},
                },
                "required": ["x", "y", "label"],
                "additionalProperties": False,
            },
        },
        "done": {"type": "boolean"},
    },
    "required": ["say", "steps", "done"],
    "additionalProperties": False,
}


class Brain:
    def __init__(self):
        import anthropic
        key_file = os.path.join(HERE, "api_key.txt")
        if not os.environ.get("ANTHROPIC_API_KEY") and os.path.exists(key_file):
            with open(key_file, encoding="utf-8") as f:
                self.client = anthropic.Anthropic(api_key=f.read().strip())
        else:
            self.client = anthropic.Anthropic()
        self.anthropic = anthropic
        self.history = []   # text-only past turns

    def ask(self, question, png, size):
        W, H = size
        img = {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                            "data": base64.standard_b64encode(png).decode()}}
        messages = self.history + [{"role": "user", "content": [img, {"type": "text", "text": question}]}]
        a = self.anthropic
        try:
            resp = self.client.beta.messages.create(
                model=MODEL,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                system=SYSTEM.format(W=W, H=H),
                output_config={"effort": EFFORT,
                               "format": {"type": "json_schema", "schema": SCHEMA}},
                messages=messages,
            )
        except a.AuthenticationError:
            return {"say": "My API key is missing or wrong. Check api_key.txt.", "steps": [], "done": False}
        except a.RateLimitError:
            return {"say": "Rate limited. Wait a few seconds and try again.", "steps": [], "done": False}
        except a.APIStatusError as e:
            return {"say": f"API error {e.status_code}.", "steps": [], "done": False, "_err": e.message}
        except a.APIConnectionError:
            return {"say": "No internet connection to Claude.", "steps": [], "done": False}

        if resp.stop_reason == "refusal":
            return {"say": "Claude declined that request.", "steps": [], "done": False}
        text = next((b.text for b in resp.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return {"say": "I got a garbled answer, please ask again.", "steps": [], "done": False}

        # remember the exchange as text only (cheap)
        self.history += [
            {"role": "user", "content": f"[screenshot omitted] {question}"},
            {"role": "assistant", "content": text},
        ]
        self.history = self.history[-HISTORY_TURNS * 2:]
        u = resp.usage
        data["_usage"] = f"in {u.input_tokens} / out {u.output_tokens} tokens"
        return data

    def reset(self):
        self.history = []


class ProBrain:
    """Uses your Claude Pro/Max subscription through Claude Code's print mode (`claude -p`).
    No API key. Claude Code gets only the Read tool and a short system prompt, so each
    question stays small. One Claude Code session per task (F7 continues it, `new` resets)."""

    MAX_TURNS_PER_TASK = 8      # start a fresh session after this, so old screenshots don't pile up

    def __init__(self):
        import shutil
        self.exe = shutil.which("claude")
        if not self.exe:
            raise SystemExit("Claude Code ('claude') isn't installed or not on PATH.")
        self.shots = os.path.join(HERE, "_shots")
        os.makedirs(self.shots, exist_ok=True)
        self.session = None
        self.turns = 0
        self.n = 0

    def ask(self, question, png, size):
        import uuid
        W, H = size
        # fresh file each time (old ones deleted) so Claude never re-reads a stale image
        for f in os.listdir(self.shots):
            try:
                os.remove(os.path.join(self.shots, f))
            except OSError:
                pass
        self.n += 1
        path = os.path.join(self.shots, f"screen_{self.n}.png").replace("\\", "/")
        with open(path, "wb") as f:
            f.write(png)

        if self.turns >= self.MAX_TURNS_PER_TASK:
            self.reset()
        cmd = [self.exe, "-p",
               f"Current screenshot: {path} ({W}x{H} px). Read it first.\n\nUser: {question}",
               "--system-prompt", SYSTEM.format(W=W, H=H) +
               "\nAlways Read the screenshot file named in the message before answering.",
               "--tools", "Read", "--allowedTools", "Read",
               "--strict-mcp-config", "--disable-slash-commands",
               "--json-schema", json.dumps(SCHEMA),
               "--output-format", "json",
               "--effort", EFFORT]
        if CC_MODEL:
            cmd += ["--model", CC_MODEL]
        if self.session:
            cmd += ["--resume", self.session]
        else:
            self.session = str(uuid.uuid4())
            cmd += ["--session-id", self.session]

        try:
            p = subprocess.run(cmd, cwd=HERE, capture_output=True, text=True, encoding="utf-8",
                               stdin=subprocess.DEVNULL,
                               errors="replace", timeout=180, creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            self.reset()
            return {"say": "Claude took too long. Try again.", "steps": [], "done": False}
        try:
            out = json.loads(p.stdout)
        except json.JSONDecodeError:
            self.reset()
            return {"say": "Claude Code gave an unexpected answer.", "steps": [], "done": False,
                    "_err": (p.stdout or p.stderr)[-400:]}

        if out.get("is_error"):
            msg = str(out.get("result", ""))
            self.reset()
            if "login" in msg.lower():
                return {"say": "Claude Code isn't logged in. Open a command window, type claude, then slash login.",
                        "steps": [], "done": False, "_err": msg}
            if "limit" in msg.lower():
                return {"say": "You've hit your Claude usage limit for now.", "steps": [], "done": False, "_err": msg}
            return {"say": "Claude Code reported an error.", "steps": [], "done": False, "_err": msg}

        data = out.get("structured_output")
        if not isinstance(data, dict):
            try:
                data = json.loads(out.get("result", ""))
            except (json.JSONDecodeError, TypeError):
                return {"say": str(out.get("result", ""))[:300], "steps": [], "done": False}
        self.turns += 1
        u = out.get("usage") or {}
        data["_usage"] = (f"Pro: in {u.get('input_tokens', 0)} + cached {u.get('cache_read_input_tokens', 0)}"
                          f" / out {u.get('output_tokens', 0)} tokens, turn {self.turns}")
        return data

    def reset(self):
        self.session = None
        self.turns = 0


def make_brain():
    has_key = os.environ.get("ANTHROPIC_API_KEY") or os.path.exists(os.path.join(HERE, "api_key.txt"))
    mode = GUIDE_MODE or ("api" if has_key else "pro")
    log(f"Mode: {'API key' if mode == 'api' else 'Claude Pro subscription (via Claude Code)'}")
    return Brain() if mode == "api" else ProBrain()


# --------------------------------------------------------------------------
# Overlay: transparent, always on top, clicks pass through it
# --------------------------------------------------------------------------
KEY_COLOR = "#ff00fe"   # this exact colour becomes see-through
GWL_EXSTYLE = -20
WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x80000, 0x20
WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80, 0x8000000


class Overlay:
    """Steps are dicts {x, y, label, done} in REAL pixels relative to the monitor."""

    ARROW = [(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)]   # mouse-pointer shape

    def __init__(self, root):
        self.root = root
        self.win = tk.Toplevel(root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=KEY_COLOR)
        self.win.attributes("-transparentcolor", KEY_COLOR)
        self.canvas = tk.Canvas(self.win, bg=KEY_COLOR, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.win.withdraw()
        self.win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(self.win.winfo_id())
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(
            hwnd, GWL_EXSTYLE, style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
        self.hide_job = None
        self.anim_job = None
        self.pulse = 0
        self.mon, self.steps, self.status = None, [], None
        self.status_t0 = 0
        self.arrow_from, self.arrow_t0, self.arrow_tip = None, 0, None

    def hide(self):
        if self.anim_job:
            self.root.after_cancel(self.anim_job)
            self.anim_job = None
        self.canvas.delete("all")
        self.win.withdraw()
        self.steps, self.status = [], None

    def show(self, mon, steps, status=None, arrow_from=None):
        self.hide()
        self.win.geometry(f"{mon['width']}x{mon['height']}+{mon['left']}+{mon['top']}")
        self.mon, self.steps, self.status = mon, [dict(s) for s in steps], status
        self.status_t0 = time.time()
        self.arrow_from, self.arrow_t0, self.arrow_tip = arrow_from, time.time(), None
        self.win.deiconify()
        self.win.attributes("-topmost", True)
        self._draw()
        if self.hide_job:
            self.root.after_cancel(self.hide_job)
        self.hide_job = self.root.after(OVERLAY_SECONDS * 1000, self.hide)

    def update_steps(self, steps):
        """Steps got ticked off: redraw, and glide the arrow on to the next circle."""
        if not self.mon:
            return
        self.arrow_from, self.arrow_t0 = self.arrow_tip, time.time()
        self.steps = [dict(s) for s in steps]

    def status_only(self, mon, text):
        self.show(mon, [], status=text)

    def _draw(self):
        c = self.canvas
        c.delete("all")
        W, H = self.mon["width"], self.mon["height"]
        r = 26 + 5 * abs((self.pulse % 10) - 5) / 5        # gentle pulse
        target = None
        for i, s in enumerate(self.steps, 1):
            x, y, label, done = s["x"], s["y"], s["label"], s.get("done")
            if done:
                col = "#2ecc71"
            elif target is None:
                col, target = "#ff2d2d", (x, y)
            else:
                col = "#ff9a1f"
            c.create_oval(x - r, y - r, x + r, y + r, outline=col, width=5 if col == "#ff2d2d" else 3)
            c.create_oval(x - 4, y - 4, x + 4, y + 4, fill=col, outline=col)
            # number badge on the circle's top-left
            bx, by = x - r * 0.75, y - r * 0.75
            c.create_oval(bx - 12, by - 12, bx + 12, by + 12, fill=col, outline="white", width=2)
            c.create_text(bx, by, text="✓" if done else str(i), fill="white", font=("Segoe UI", 11, "bold"))
            # label box, kept inside the screen
            tx = x + 40 if x < W - 360 else x - 40
            anchor = "w" if x < W - 360 else "e"
            ty = min(max(y, 20), H - 20)
            t = c.create_text(tx, ty, text=f"{i}. {label}", anchor=anchor, fill="white",
                              font=("Segoe UI", 13, "bold"))
            x1, y1, x2, y2 = c.bbox(t)
            bg = c.create_rectangle(x1 - 8, y1 - 5, x2 + 8, y2 + 5, fill="#1b1b1b", outline=col, width=2)
            c.tag_lower(bg, t)

        # big yellow pointer gliding to the current circle
        if target:
            tip = (target[0] + 18, target[1] + 18)
            if self.arrow_from:
                p = min(1.0, (time.time() - self.arrow_t0) / 0.7)
                p = 1 - (1 - p) ** 3                                  # ease-out
                tip = (self.arrow_from[0] + (tip[0] - self.arrow_from[0]) * p,
                       self.arrow_from[1] + (tip[1] - self.arrow_from[1]) * p)
            self.arrow_tip = tip
            k = 2.4
            pts = [v for (ax, ay) in self.ARROW for v in (tip[0] + ax * k, tip[1] + ay * k)]
            c.create_polygon(pts, fill="#ffd400", outline="black", width=2)

        if self.status:
            text = self.status
            if text.endswith("..."):
                text += f" {int(time.time() - self.status_t0)}s"
            t = c.create_text(W // 2, H - 70, text=text, fill="white", font=("Segoe UI", 12))
            x1, y1, x2, y2 = c.bbox(t)
            bg = c.create_rectangle(x1 - 10, y1 - 6, x2 + 10, y2 + 6, fill="#1b1b1b", outline="#555")
            c.tag_lower(bg, t)
        self.pulse += 1
        self.anim_job = self.root.after(40, self._draw)


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------
def _verb(label):
    l = label.strip().lower()
    for v in ("double-click", "double click", "right-click", "right click", "type"):
        if l.startswith(v):
            return v.replace(" ", "-")
    return "click"


def _type_text(label):
    t = label.strip()[4:].strip()
    if len(t) >= 2 and t[0] in "\"'“" and t[-1] in "\"'”":
        t = t[1:-1]
    return t


class App:
    def __init__(self, demo=False):
        self.root = tk.Tk()
        self.root.withdraw()
        self.overlay = Overlay(self.root)
        self.ui = queue.Queue()        # functions to run on the Tk thread
        self.speaker = Speaker()
        self.recorder = Recorder()
        self.recording = False
        self.busy = False
        self.mon = current_monitor()
        self.brain = None if demo else make_brain()
        self.lock = threading.Lock()
        self.steps = []                # current steps, real px relative to self.mon
        self.timer = None              # pending "look at the new screen" after you clicked
        self.wait_enter = False        # a Type step was clicked: move on when you press Enter
        self.ignore_clicks_until = 0
        self.root.after(50, self._pump)

    # ---- thread helpers ----
    def on_ui(self, fn, wait=False):
        done = threading.Event()
        self.ui.put((fn, done))
        if wait:
            done.wait(2)

    def _pump(self):
        try:
            while True:
                fn, done = self.ui.get_nowait()
                try:
                    fn()
                finally:
                    done.set()
        except queue.Empty:
            pass
        self.root.after(30, self._pump)

    def _set_steps(self, steps):
        with self.lock:
            self.steps = steps
            self.wait_enter = False
            self._cancel_timer()

    def _cancel_timer(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def _schedule_advance(self):
        self._cancel_timer()
        self.timer = threading.Timer(ADVANCE_DELAY, self._auto_next)
        self.timer.daemon = True
        self.timer.start()

    def _auto_next(self):
        with self.lock:
            self.timer = None
            if not self.steps or not all(s["done"] for s in self.steps):
                return
            self.steps = []
        self.ask("I did that (clicked the circle). New screenshot attached - what's next?")

    # ---- following your clicks ----
    def on_click(self, x, y, button, pressed):
        if not pressed or time.time() < self.ignore_clicks_until:
            return
        with self.lock:
            if not self.steps:
                return
            if self.timer:                       # e.g. 2nd click of a double-click: wait a bit longer
                self._schedule_advance()
            mx, my = x - self.mon["left"], y - self.mon["top"]
            hit = None
            for i, s in enumerate(self.steps):
                if not s["done"] and (s["x"] - mx) ** 2 + (s["y"] - my) ** 2 <= CLICK_RADIUS ** 2:
                    hit = i
                    break
            if hit is None:
                return
            for s in self.steps[:hit + 1]:
                s["done"] = True
            self._after_progress(typed=False)

    def _after_progress(self, typed):
        """Called with the lock held after one or more steps were ticked off."""
        steps = [dict(s) for s in self.steps]
        self.on_ui(lambda: self.overlay.update_steps(steps))
        last_done = max(i for i, s in enumerate(self.steps) if s["done"])
        if _verb(self.steps[last_done]["label"]) == "type" and not typed:
            self.wait_enter = True               # let them type; Enter moves on
            return
        if all(s["done"] for s in self.steps):
            self._schedule_advance()

    def on_enter(self, _event=None):
        with self.lock:
            if self.wait_enter and self.steps and all(s["done"] for s in self.steps):
                self.wait_enter = False
                self._schedule_advance()

    # ---- F6: do the current step for me ----
    def do_step(self):
        with self.lock:
            todo = [s for s in self.steps if not s["done"]]
            if not todo or self.busy:
                return
            s = todo[0]
            self.ignore_clicks_until = time.time() + 0.8
        from pynput.keyboard import Controller as Keys
        from pynput.mouse import Button, Controller as Mouse
        mouse = Mouse()
        mouse.position = (self.mon["left"] + s["x"], self.mon["top"] + s["y"])
        time.sleep(0.05)
        verb = _verb(s["label"])
        log(f"  (doing it: {s['label']})")
        if verb == "double-click":
            mouse.click(Button.left, 2)
        elif verb == "right-click":
            mouse.click(Button.right, 1)
        else:
            mouse.click(Button.left, 1)
        if verb == "type":
            time.sleep(0.15)
            Keys().type(_type_text(s["label"]))
        with self.lock:
            s["done"] = True
            self._after_progress(typed=True)

    # ---- talking: hold F9 ----
    def talk_down(self, _event=None):
        if self.recording:
            return                               # key auto-repeat while held
        if self.busy:
            log("  (still thinking about the last one)")
            return
        self.speaker.stop()
        self.mon = current_monitor()
        try:
            self.recorder.start()
        except Exception as e:
            log(f"  Microphone error: {e}")
            return
        self.recording = True
        log("\n[listening... release F9 to send]")
        self.on_ui(lambda: self.overlay.status_only(self.mon, "Listening... (release F9 to send)"))

    def talk_up(self, _event=None):
        if not self.recording:
            return
        self.recording = False
        self.on_ui(lambda: self.overlay.status_only(self.mon, "Hearing you..."))
        threading.Thread(target=self._voice_then_ask, daemon=True).start()

    def _voice_then_ask(self):
        self.busy = True
        try:
            text = self.recorder.stop_and_transcribe()
        except Exception as e:
            log(f"  Speech recognition error: {e}")
            text = ""
        self.busy = False
        if not text:
            log("  (didn't catch anything - hold F9 while you talk)")
            self.on_ui(self.overlay.hide)
            return
        log(f"You: {text}")
        self.ask(text)

    def next_step(self):
        self.ask("I did that. New screenshot attached - what's next?")

    def wrong(self):
        log("  (you pressed F10: that was wrong)")
        self.ask("That was WRONG - it didn't do what I wanted. Look at the new screenshot and "
                 "suggest a different way. Don't repeat the same step.")

    def clear(self):
        self.speaker.stop()
        self._set_steps([])
        self.on_ui(self.overlay.hide)

    def ask(self, question):
        if self.busy:
            log("  (still working on the last one)")
            return
        self.busy = True
        threading.Thread(target=self._ask, args=(question,), daemon=True).start()

    def _ask(self, question):
        try:
            self._set_steps([])
            self.speaker.stop()
            mon = current_monitor()
            self.mon = mon
            self.on_ui(self.overlay.hide, wait=True)   # don't photograph our own circles
            time.sleep(0.12)
            png, scale, size = capture(mon)
            self.on_ui(lambda: self.overlay.status_only(mon, "Thinking..."))
            t0 = time.time()
            data = self.brain.ask(question, png, size)
            dt = time.time() - t0
            steps = [{"x": round(s["x"] / scale), "y": round(s["y"] / scale), "label": s["label"], "done": False}
                     for s in data.get("steps", [])][:3]
            say = data.get("say", "")
            log(f"Claude ({dt:.1f}s, {data.get('_usage', '')}): {say}")
            for i, s in enumerate(steps, 1):
                log(f"   {i}. {s['label']}")
            if data.get("_err"):
                log(f"   detail: {data['_err']}")
            if data.get("done"):
                log("   (task done - type 'new' to start a fresh task)")
            cx, cy = cursor_pos()
            start = (cx - mon["left"], cy - mon["top"])
            self._set_steps([dict(s) for s in steps])
            self.on_ui(lambda: self.overlay.show(mon, steps, arrow_from=start) if steps else self.overlay.hide())
            self.speaker.say(say)
        except Exception as e:
            log(f"  Error: {e!r}")
            self.on_ui(self.overlay.hide)
        finally:
            self.busy = False

    # ---- typed input ----
    def console_loop(self):
        while True:
            try:
                line = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                line = "q"
            if line.lower() in ("q", "quit", "exit"):
                self.on_ui(self.root.destroy)
                return
            if line.lower() in ("new", "reset"):
                self.brain.reset()
                self.clear()
                log("  (fresh start - previous task forgotten)")
                continue
            if not line:
                self.next_step()
            else:
                self.ask(line)

    def run(self):
        import keyboard
        from pynput import mouse
        keyboard.on_press_key(KEY_TALK, self.talk_down)
        keyboard.on_release_key(KEY_TALK, self.talk_up)
        keyboard.on_press_key("enter", self.on_enter)
        keyboard.add_hotkey(KEY_NEXT, self.next_step)
        keyboard.add_hotkey(KEY_CLEAR, self.clear)
        keyboard.add_hotkey(KEY_WRONG, self.wrong)
        keyboard.add_hotkey(KEY_DO, lambda: threading.Thread(target=self.do_step, daemon=True).start())
        mouse.Listener(on_click=self.on_click, daemon=True).start()
        log(__doc__.split("Run:")[0].strip())
        log(f"\nModel: {CC_MODEL or MODEL}  effort: {EFFORT}  voice: {'on' if VOICE_OUT else 'off'}\n")
        self.speaker.warm_up()
        threading.Thread(target=self.recorder.load, daemon=True).start()
        threading.Thread(target=self.console_loop, daemon=True).start()
        self.root.mainloop()
        self.speaker.stop()
        os._exit(0)

    def demo(self):
        """Draw fake steps near the mouse, so you can check the overlay without Claude.
        Click circle 1 and watch it tick off and the arrow move on."""
        from pynput import mouse
        mon = current_monitor()
        self.mon = mon
        cx, cy = cursor_pos()
        x, y = cx - mon["left"], cy - mon["top"]
        steps = [{"x": x + 120, "y": y + 60, "label": "Click here (demo)", "done": False},
                 {"x": x + 300, "y": y + 160, "label": "Then this one", "done": False}]
        self._set_steps([dict(s) for s in steps])
        self._auto_next = lambda: log("  (demo: all clicked - would look at the new screen now)")
        mouse.Listener(on_click=self.on_click, daemon=True).start()
        log("Demo: circles near your mouse for 20 s. Click circle 1, then circle 2.")
        self.overlay.show(mon, steps, arrow_from=(x, y))
        self.speaker.say("This is a demo. Click the red circle.")
        self.root.after(20000, self.root.destroy)
        self.root.mainloop()
        self.speaker.stop()

if __name__ == "__main__":
    if "--demo" in sys.argv:
        App(demo=True).demo()
    else:
        App().run()
