"""
Screen Guide - talk to Claude about what's on your screen; it plans the whole task,
answers out loud and points where to click, finding each next step on screen by itself.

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
CC_MODEL = os.environ.get("GUIDE_CC_MODEL", "sonnet")        # Pro mode model alias: opus / sonnet (faster)
MODEL = os.environ.get("GUIDE_MODEL", "claude-opus-5-5")   # API mode model
EFFORT = os.environ.get("GUIDE_EFFORT", "medium")             # low = faster, medium/high = more careful
OWN_LOGIN = os.environ.get("GUIDE_OWN_LOGIN", "1") != "0"  # 1 = your own Claude sign-in, skipping any API proxy in Claude Code settings
WHISPER_MODEL = os.environ.get("GUIDE_WHISPER", "base")    # tiny / base / small (small = better accents, slower)
VOICE_OUT = os.environ.get("GUIDE_VOICE", "1") != "0"      # 0 = no spoken answers
TTS_VOICE = os.environ.get("GUIDE_TTS_VOICE", "en-US-AndrewMultilingualNeural")  # or en-US-AvaMultilingualNeural, en-GB-RyanNeural
TTS_RATE = os.environ.get("GUIDE_TTS_RATE", "+5%")
KOKORO_VOICE = os.environ.get("GUIDE_KOKORO_VOICE", "am_michael")  # local voice: am_michael, am_adam, af_heart, bm_george...
KOKORO_SPEED = float(os.environ.get("GUIDE_KOKORO_SPEED", "1.05"))
KEY_TALK, KEY_NEXT, KEY_CLEAR, KEY_DO, KEY_WRONG = "f9", "f7", "f8", "f6", "f10"
CLICK_RADIUS = 45          # a click this close (px) to a circle counts as "clicked it"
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
        self.tlock = threading.Lock()      # one transcription at a time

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
        with self.tlock:
            segments, _ = self.model.transcribe(audio, language="en", vad_filter=True)
            return " ".join(s.text.strip() for s in segments).strip()

    def partial(self):
        """Quick transcript of what you've said so far (while you still hold F9)."""
        import numpy as np
        chunks = list(self.chunks)
        if not chunks or self.model is None:
            return ""
        audio = np.concatenate(chunks)[:, 0]
        if len(audio) < self.RATE * 0.5:
            return ""
        with self.tlock:
            segments, _ = self.model.transcribe(audio, language="en", beam_size=1,
                                                condition_on_previous_text=False)
            return " ".join(s.text.strip() for s in segments).strip()


# --------------------------------------------------------------------------
# Voice out (Windows built-in speech, no install)
# --------------------------------------------------------------------------
class Speaker:
    """Voice out. Main voice: Kokoro, a natural neural voice that runs on this PC (offline,
    no waiting on a server). It speaks phrase by phrase so the first words come in ~1 s.
    If Kokoro isn't installed, uses the Microsoft online neural voice. Never a robotic voice.
    It only speaks AFTER you've sent your question, and pressing F9/F8 cuts it off."""

    def __init__(self):
        self.gen = 0          # bumps on every stop/say so stale audio never plays
        self.kokoro = None
        self._load_lock = threading.Lock()

    # ---- control ----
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
        threading.Thread(target=self._speak, args=(text, gen), daemon=True).start()

    def warm_up(self):
        """Load the local voice at startup (takes ~2 s) so the first answer speaks at once."""
        if VOICE_OUT:
            threading.Thread(target=self._load_kokoro, daemon=True).start()

    # ---- local voice (Kokoro) ----
    def _load_kokoro(self):
        with self._load_lock:
            if self.kokoro is not None:
                return self.kokoro or None
            model = os.path.join(HERE, "voices", "kokoro-v1.0.int8.onnx")
            voices = os.path.join(HERE, "voices", "voices-v1.0.bin")
            try:
                from kokoro_onnx import Kokoro
                k = Kokoro(model, voices)
                k.create("ready", voice=KOKORO_VOICE, lang="en-us")      # first run is slow; do it now
                self.kokoro = k
            except Exception as e:
                log(f"  (local voice not available: {e.__class__.__name__}; using the online voice)")
                self.kokoro = False
            return self.kokoro or None

    @staticmethod
    def _phrases(text):
        """Split into short phrases at sentence ends and commas, so speaking can start early."""
        import re
        parts, out = re.split(r"(?<=[.!?;:,])\s+", text.strip()), []
        for p in parts:
            if out and len(out[-1]) < 18:          # don't speak tiny fragments on their own
                out[-1] += " " + p
            else:
                out.append(p)
        return [p for p in out if p]

    def _speak(self, text, gen):
        k = self._load_kokoro()
        if k is None:
            return self._online(text, gen)
        import sounddevice as sd
        q = queue.Queue()

        def make():
            for p in self._phrases(text):
                if gen != self.gen:
                    break
                try:
                    audio, sr = k.create(p, voice=KOKORO_VOICE, speed=KOKORO_SPEED, lang="en-us")
                    q.put((audio, sr))
                except Exception as e:
                    log(f"  (voice error: {e.__class__.__name__})")
                    break
            q.put(None)

        threading.Thread(target=make, daemon=True).start()
        while True:
            item = q.get()
            if item is None or gen != self.gen:
                return
            sd.play(item[0], item[1])
            sd.wait()

    # ---- online voice (Microsoft edge-tts), only if Kokoro is missing ----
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

    def _online(self, text, gen):
        try:
            import asyncio
            import av
            import numpy as np
            import sounddevice as sd

            mp3 = asyncio.run(asyncio.wait_for(self._fetch(text), 20))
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
- Think through the WHOLE task first, then return the complete plan: every click and typing \
step from the current screen to the finished result, in order (max 12 steps). Use the software \
notes. Don't stop at the first menu: include the menu items, dialog fields and OK buttons after it.
- Each step: "label" = short instruction that STARTS with the verb: "Click ...", "Double-click ...", \
"Right-click ...", or "Type <exact text>". Max 6 words. \
"target" = the exact text of the thing to click as written on screen (button caption, menu item, \
tree item, tab, or the field's label). The app uses it to find the element by itself, so copy the \
wording exactly; "" if it has no text (an icon). \
"kind" = button / menu item / tree item / tab / field / list item / checkbox / other. \
"changes_screen" = true if clicking it opens a menu, dialog, tab or panel or otherwise changes what is shown. \
"visible" = true only if it is visible in THIS screenshot; then x,y = its center in screenshot pixels, \
otherwise x=0 and y=0.
- Step 1 must be visible now. If what they need is hidden, step 1 is what reveals it (a tab, menu, \
expand arrow, scroll bar).
- The user's clicks are followed automatically and the next steps are found on screen without you. \
You are asked again only if a step can't be found, or the user asks something or says a step was \
wrong. Then return the REMAINING plan from the current screen (don't repeat finished steps).
- "say" is spoken aloud: ONE short natural sentence, ALWAYS in English (whatever language the \
screen or the question is in): the overall idea and the first action, e.g. "To add a level, \
right-click Structure and create a subsystem." No coordinates, no markdown.
- If you are not sure which element it is, say so honestly and point to the most likely one.
- Don't guess a procedure: if you don't really know how the software does it, say so instead of \
sending them to a random button. Never invent buttons. If the software can't do it, say so.
- If the user says your last step was wrong, don't repeat it; look again and try another way.
- If the task is finished, set done=true and steps=[].
- For typing, make the field its own step with the label "Type <exact text>" and the field's label as target.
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
                    "label": {"type": "string"},
                    "target": {"type": "string"},
                    "kind": {"type": "string", "enum": ["button", "menu item", "tree item", "tab", "field",
                                                         "list item", "checkbox", "other"]},
                    "changes_screen": {"type": "boolean"},
                    "visible": {"type": "boolean"},
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                },
                "required": ["label", "target", "kind", "changes_screen", "visible", "x", "y"],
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
    """Uses your Claude Pro/Max subscription through Claude Code (no API key).
    One Claude Code process stays running in the background and gets each screenshot
    directly (no file reading, no start-up per question), so answers take ~2-3 s.
    The process is replaced after MAX_TURNS_PER_TASK answers or when you type `new`,
    so old screenshots don't pile up. A spare process is started ahead of time."""

    MAX_TURNS_PER_TASK = 8

    def __init__(self):
        import shutil
        self.exe = shutil.which("claude")
        if not self.exe:
            raise SystemExit("Claude Code ('claude') isn't installed or not on PATH.")
        self.size = None
        self.proc = None
        self.spare = None
        self.turns = 0
        self.lock = threading.Lock()
        # Use your own Claude Pro/Max sign-in (saved by /login), even if Claude Code's settings
        # send it through another API address. That's both faster and on your subscription.
        self.env, self.extra, self.login = None, [], "Claude Code settings"
        cred = os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json")
        if OWN_LOGIN and os.path.exists(cred):
            try:
                with open(cred, encoding="utf-8") as f:
                    oauth = json.load(f).get("claudeAiOauth") or {}
            except (OSError, ValueError):
                oauth = {}
            if oauth:
                self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("ANTHROPIC", "CLAUDE"))}
                self.extra = ["--setting-sources", "project,local"]
                self.login = f"your Claude {oauth.get('subscriptionType') or ''} sign-in".replace("  ", " ")

    def _start(self, size):
        W, H = size
        cmd = [self.exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
               "--verbose",
               "--system-prompt", SYSTEM.format(W=W, H=H),
               "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
               "--json-schema", json.dumps(SCHEMA),
               "--effort", EFFORT]
        if CC_MODEL:
            cmd += ["--model", CC_MODEL]
        cmd += self.extra
        return subprocess.Popen(cmd, cwd=HERE, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                creationflags=subprocess.CREATE_NO_WINDOW)

    @staticmethod
    def _kill(p):
        if p and p.poll() is None:
            try:
                p.kill()
            except OSError:
                pass

    def prepare(self, size):
        """Start a process ahead of time (call at startup) so the first question is fast."""
        with self.lock:
            if self.spare is None or self.spare.poll() is not None or self.size != size:
                self._kill(self.spare)
                self.size = size
                self.spare = self._start(size)

    def _take_process(self, size):
        if self.proc and self.proc.poll() is None and self.size == size:
            return self.proc
        self._kill(self.proc)
        if self.spare and self.spare.poll() is None and self.size == size:
            self.proc, self.spare = self.spare, None
        else:
            self._kill(self.spare)
            self.spare = None
            self.size = size
            self.proc = self._start(size)
        self.turns = 0
        return self.proc

    def ask(self, question, png, size):
        with self.lock:
            if self.turns >= self.MAX_TURNS_PER_TASK:
                self._kill(self.proc)
                self.proc = None
            p = self._take_process(size)
            msg = {"type": "user", "message": {"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                             "data": base64.standard_b64encode(png).decode()}},
                {"type": "text", "text": question}]}}
            try:
                p.stdin.write(json.dumps(msg) + "\n")
                p.stdin.flush()
            except OSError:
                self._kill(p)
                self.proc = None
                return {"say": "Claude Code stopped unexpectedly. Ask again.", "steps": [], "done": False,
                        "_err": (p.stderr.read() if p.stderr else "")[-400:]}

            result, box = None, {}

            def read():
                for line in p.stdout:
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("type") == "result":
                        box["r"] = ev
                        return

            t = threading.Thread(target=read, daemon=True)
            t.start()
            t.join(120)
            result = box.get("r")
            if result is None:
                self._kill(p)
                self.proc = None
                err = ""
                if p.poll() is not None and p.stderr:
                    err = p.stderr.read()[-400:]
                if "login" in err.lower():
                    return {"say": "Claude Code isn't logged in. Open a command window, type claude, then slash login.",
                            "steps": [], "done": False, "_err": err}
                return {"say": "Claude didn't answer. Try again.", "steps": [], "done": False, "_err": err}

            # spare for the next task, started while you read the answer
            if self.turns + 1 >= self.MAX_TURNS_PER_TASK and (self.spare is None or self.spare.poll() is not None):
                self.spare = self._start(size)

        if result.get("is_error"):
            msg = str(result.get("result", ""))
            global CC_MODEL
            if "access to model" in msg.lower() and CC_MODEL != "opus" and not getattr(self, "_retried", False):
                log(f"  ({CC_MODEL} isn't allowed on this login - switching to opus)")
                CC_MODEL = "opus"
                with self.lock:
                    self._kill(self.proc)
                    self._kill(self.spare)
                    self.proc = self.spare = None
                self._retried = True
                try:
                    return self.ask(question, png, size)
                finally:
                    self._retried = False
            self.reset()
            if "login" in msg.lower():
                return {"say": "Claude Code isn't logged in. Open a command window, type claude, then slash login.",
                        "steps": [], "done": False, "_err": msg}
            if "limit" in msg.lower():
                return {"say": "You've hit your Claude usage limit for now.", "steps": [], "done": False, "_err": msg}
            return {"say": "Claude Code reported an error.", "steps": [], "done": False, "_err": msg}

        data = result.get("structured_output")
        if not isinstance(data, dict):
            try:
                data = json.loads(result.get("result", ""))
            except (json.JSONDecodeError, TypeError):
                return {"say": str(result.get("result", ""))[:300], "steps": [], "done": False}
        self.turns += 1
        u = result.get("usage") or {}
        data["_usage"] = (f"Pro: in {u.get('input_tokens', 0)} + cached {u.get('cache_read_input_tokens', 0)}"
                          f" / out {u.get('output_tokens', 0)} tokens, turn {self.turns}")
        return data

    def reset(self):
        """Forget the task: drop the current process; the spare (or a new one) takes over."""
        with self.lock:
            self._kill(self.proc)
            self.proc = None
            self.turns = 0
        if self.size:
            threading.Thread(target=self.prepare, args=(self.size,), daemon=True).start()

    def close(self):
        self._kill(self.proc)
        self._kill(self.spare)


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
        self.plan = []                 # whole task as [(label, "done"/"now"/"todo")]
        self.status_t0 = 0
        self.arrow_from, self.arrow_t0, self.arrow_tip = None, 0, None

    def hide(self):
        if self.anim_job:
            self.root.after_cancel(self.anim_job)
            self.anim_job = None
        self.canvas.delete("all")
        self.win.withdraw()
        self.steps, self.status, self.plan = [], None, []

    def show(self, mon, steps, status=None, arrow_from=None, plan=None):
        self.hide()
        self.plan = plan or []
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

    def set_plan(self, plan):
        self.plan = plan

    def set_status(self, text):
        """Change the status line (keeps the circles) and restart its seconds counter."""
        self.status, self.status_t0 = text, time.time()

    STEP_COLORS = ["#e8457c", "#4f7cff", "#a855f7"]      # 1 pink, 2 blue, 3 purple (never green: green = done)
    DONE_COLOR = "#22c55e"

    @staticmethod
    def _pill(c, x0, y0, x1, y1, fill):
        r = (y1 - y0) / 2
        pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1, x1 - r, y1,
               x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
        return c.create_polygon(pts, smooth=True, fill=fill, outline="")

    def _cursor(self, c, tip, col, k):
        pts = [v for (ax, ay) in self.ARROW for v in (tip[0] + ax * k, tip[1] + ay * k)]
        c.create_polygon(pts, fill=col, outline="white", width=2, joinstyle="round")

    def _draw(self):
        c = self.canvas
        c.delete("all")
        W, H = self.mon["width"], self.mon["height"]
        ph = abs((self.pulse % 24) - 12) / 12                 # 0..1 pulse
        current = next((i for i, s in enumerate(self.steps) if not s.get("done")), None)
        for i, s in enumerate(self.steps):
            x, y, label, done = s["x"], s["y"], s["label"], s.get("done")
            col = self.DONE_COLOR if done else self.STEP_COLORS[i % 3]
            is_cur = i == current
            # target ring + dot: exactly where to click
            r = 16 + (8 * ph if is_cur else 0)
            c.create_oval(x - r, y - r, x + r, y + r, outline=col, width=4 if is_cur else 2)
            c.create_oval(x - 4, y - 4, x + 4, y + 4, fill=col, outline="white")
            # pointer: the current one glides in from your mouse / the previous step
            tip = (x, y)
            if is_cur and self.arrow_from:
                p = min(1.0, (time.time() - self.arrow_t0) / 0.6)
                p = 1 - (1 - p) ** 3
                tip = (self.arrow_from[0] + (x - self.arrow_from[0]) * p,
                       self.arrow_from[1] + (y - self.arrow_from[1]) * p)
            if is_cur:
                self.arrow_tip = tip
            k = 2.0 if is_cur else 1.5
            self._cursor(c, tip, col, k)
            # name-tag pill next to the pointer
            text = ("✓ " if done else f"{i + 1}  ") + label
            t = c.create_text(0, 0, text=text, anchor="nw", fill="white",
                              font=("Segoe UI", 13 if is_cur else 11, "bold"))
            x1, y1, x2, y2 = c.bbox(t)
            tw, th = x2 - x1, y2 - y1
            px = tip[0] + 14 * k
            if px + tw + 24 > W:
                px = tip[0] - tw - 30
            py = min(max(tip[1] + 20 * k, 4), H - th - 14)
            c.coords(t, px + 12, py + 5)
            bg = self._pill(c, px, py, px + tw + 24, py + th + 10, col)
            c.tag_lower(bg, t)

        if self.plan:                                         # the whole plan, bottom-right
            y = H - 130 - 27 * len(self.plan)
            for k, (label, state) in enumerate(self.plan):
                col = {"done": self.DONE_COLOR, "now": self.STEP_COLORS[0]}.get(state, "#3a3a3a")
                txt = ("\u2713 " if state == "done" else f"{k + 1}.  ") + label
                t = c.create_text(W - 330, y + 4, text=txt, anchor="nw", fill="white",
                                  font=("Segoe UI", 10, "bold" if state == "now" else "normal"))
                bx = c.bbox(t)
                bg = self._pill(c, W - 342, y, bx[2] + 12, bx[3] + 4, col)
                c.tag_lower(bg, t)
                y += 27

        if self.status:
            text = self.status
            if text.endswith("..."):
                text += f" {int(time.time() - self.status_t0)}s"
            t = c.create_text(W // 2, H - 80, text=text, fill="white", font=("Segoe UI", 13, "bold"),
                              width=min(W - 200, 900), justify="center")
            x1, y1, x2, y2 = c.bbox(t)
            bg = self._pill(c, x1 - 16, y1 - 7, x2 + 16, y2 + 7, "#1b1b1b")
            c.tag_lower(bg, t)
        self.pulse += 1
        self.anim_job = self.root.after(40, self._draw)

# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# Finder: locate a button / menu item by its text through Windows UI Automation.
# No screenshot, no Claude: ~0.3 s. This is what makes the next step appear right
# after your click.
# --------------------------------------------------------------------------
UIA_KINDS = {"button": (50000, 50031, 50011), "menu item": (50011, 50000), "tree item": (50024,),
             "tab": (50019,), "field": (50004, 50003, 50007, 50020), "list item": (50007, 50024),
             "checkbox": (50002,), "other": ()}


def _norm(t):
    import re
    t = (t or "").replace("&", "").replace("\u2026", "").replace("...", "").lower()
    t = re.sub(r"[:\s]+$", "", t)
    return re.sub(r"\s+", " ", t).strip()


class Finder:
    """All UI Automation work runs on one thread of its own (COM objects can't be shared)."""

    def __init__(self):
        self.ok = True
        self.jobs = queue.Queue()
        threading.Thread(target=self._worker, daemon=True).start()
        self.snapshot()                            # warm up (first call is slow)

    def _worker(self):
        try:
            import uiautomation as auto
            init = auto.UIAutomationInitializerInThread()
            init.__enter__()
            self.ia = auto.uiautomation._AutomationClient.instance().IUIAutomation
        except Exception:
            self.ok = False
        while True:
            done, box = self.jobs.get()
            box["r"] = self._snapshot() if self.ok else []
            done.set()

    def snapshot(self):
        """All named, visible elements of the app in front (incl. its open menus/dialogs)."""
        done, box = threading.Event(), {}
        self.jobs.put((done, box))
        done.wait(4)
        return box.get("r", [])

    def _snapshot(self):
        out = []
        try:
            if True:
                ia = self.ia
                hwnd = ctypes.windll.user32.GetForegroundWindow()
                pid = ctypes.c_ulong()
                ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if not pid.value or pid.value == os.getpid():
                    return []
                cr = ia.CreateCacheRequest()
                for prop in (30005, 30001, 30003, 30022):     # name, rectangle, type, offscreen
                    cr.AddProperty(prop)
                tops = ia.GetRootElement().FindAllBuildCache(2, ia.CreatePropertyCondition(30002, pid.value), cr)
                every = ia.CreateAndCondition(ia.CreateNotCondition(ia.CreatePropertyCondition(30005, "")),
                                              ia.CreatePropertyCondition(30022, False))   # named + on screen
                for i in range(tops.Length):
                    arr = tops.GetElement(i).FindAllBuildCache(4, every, cr)
                    for j in range(arr.Length):
                        e = arr.GetElement(j)
                        name = e.CachedName
                        if not name or e.CachedIsOffscreen:
                            continue
                        r = e.CachedBoundingRectangle
                        if r.right - r.left < 6 or r.bottom - r.top < 6:
                            continue
                        out.append((_norm(name), e.CachedControlType, (r.left, r.top, r.right, r.bottom)))
        except Exception as ex:
            log(f"  (screen reader error: {ex.__class__.__name__})")
        return out

    @staticmethod
    def find(elems, target, kind, mon, near=None, max_dist=None):
        """Center (monitor-relative) of the best element whose text matches target, or None."""
        want = _norm(target)
        if not want:
            return None
        types = UIA_KINDS.get(kind, ())
        best = None
        for n, ct, (l, t, r, b) in elems:
            if n == want:
                score = 10
            elif n.startswith(want) or (len(want) >= 4 and want in n):
                score = 5
            else:
                continue
            cx, cy = (l + r) / 2 - mon["left"], (t + b) / 2 - mon["top"]
            if not (0 <= cx < mon["width"] and 0 <= cy < mon["height"]):
                continue
            if ct in types:
                score += 3
            elif kind in ("tree item", "tab"):
                continue                               # e.g. ribbon "Structure" is not the tree's "Structure"
            if near:
                d = ((cx - near[0]) ** 2 + (cy - near[1]) ** 2) ** 0.5
                if max_dist and d > max_dist:
                    continue
                score -= d / 100
            else:
                score -= (r - l) * (b - t) / 1e5        # prefer the specific (small) element
            if best is None or score > best[0]:
                best = (score, round(cx), round(cy))
        return (best[1], best[2]) if best else None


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
        self.finder = Finder()
        self.plan = []                 # the whole task from Claude (step dicts)
        self.plan_gen = 0              # bumps when a new plan arrives
        self.shot_valid = False        # Claude's coordinates still match the screen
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

    # ---- the plan: Claude thinks once, the next steps are found on screen ----
    def _plan_view(self):
        cur = next((i for i, s in enumerate(self.plan) if not s["done"]), None)
        return [(s["label"], "done" if s["done"] else ("now" if i == cur else "todo"))
                for i, s in enumerate(self.plan)]

    def _group(self, start, elems):
        """Steps to show now from plan[start]: found on screen, max 3, ending at one that changes the screen."""
        group = []
        for s in self.plan[start:]:
            pos = s["xy"] if (self.shot_valid and s["xy"]) else None
            if pos is None:
                pos = Finder.find(elems, s["target"], s["kind"], self.mon)
            if pos is None:
                break
            s["x"], s["y"] = pos
            group.append(s)
            if s["changes_screen"] or len(group) == 3:
                break
        return group

    def _show_group(self, group, arrow_from=None):
        mon = self.mon
        with self.lock:
            self.steps = group
            self.wait_enter = False
        view = self._plan_view()
        if arrow_from is None:
            cx, cy = cursor_pos()
            arrow_from = (cx - mon["left"], cy - mon["top"])
        shown = [dict(s) for s in group]
        self.on_ui(lambda: self.overlay.show(mon, shown, arrow_from=arrow_from, plan=view))

    def _next_from_plan(self, delay):
        gen = self.plan_gen
        time.sleep(delay)                        # let the menu / dialog open
        i = next((k for k, s in enumerate(self.plan) if not s["done"]), None)
        if gen != self.plan_gen:
            return
        if i is None:
            log("  All steps done.")
            self._set_steps([])
            self.speaker.say("Done. That's everything.")
            view = self._plan_view()
            mon = self.mon
            self.on_ui(lambda: self.overlay.show(mon, [], status="Done \u2713", plan=view))
            threading.Timer(3, lambda: self.on_ui(self.overlay.hide)).start()
            return
        t0, group = time.time(), []
        while time.time() - t0 < 1.6:
            if gen != self.plan_gen:
                return
            need_screen = not (self.shot_valid and self.plan[i]["xy"])
            group = self._group(i, self.finder.snapshot() if need_screen else [])
            if group:
                break
            time.sleep(0.15)
        if gen != self.plan_gen:
            return
        if group:
            log(f"   -> {group[0]['label']}   (found on screen in {time.time() - t0:.1f}s, no thinking)")
            self._show_group(group, arrow_from=self.overlay.arrow_tip)
            self.speaker.say(group[0]["label"])
            return
        s = self.plan[i]
        log(f"   (couldn't find \"{s['target']}\" myself - asking Claude)")
        rest = "; ".join(p["label"] for p in self.plan if not p["done"])
        self.ask(f"I did the steps so far. The next one is \"{s['label']}\" but \"{s['target']}\" couldn't "
                 f"be found on screen automatically. New screenshot attached. Continue from the current "
                 f"screen. Remaining plan was: {rest}")

    # ---- following your clicks ----
    def on_click(self, x, y, button, pressed):
        if not pressed or time.time() < self.ignore_clicks_until:
            return
        with self.lock:
            if not self.steps:
                return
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
        view = self._plan_view()
        self.on_ui(lambda: (self.overlay.update_steps(steps), self.overlay.set_plan(view)))
        last_done = max(i for i, s in enumerate(self.steps) if s["done"])
        if _verb(self.steps[last_done]["label"]) == "type" and not typed:
            self.wait_enter = True               # let them type; Enter moves on
            return
        if all(s["done"] for s in self.steps):
            if any(s["changes_screen"] for s in self.steps):
                self.shot_valid = False
            dbl = any(_verb(s["label"]) == "double-click" for s in self.steps)
            self.steps = []
            threading.Thread(target=self._next_from_plan, args=(0.45 if dbl else 0.25,), daemon=True).start()

    def on_enter(self, _event=None):
        with self.lock:
            if self.wait_enter and self.steps and all(s["done"] for s in self.steps):
                self.wait_enter = False
                self.steps = []
                threading.Thread(target=self._next_from_plan, args=(0.2,), daemon=True).start()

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
        self.on_ui(lambda: self.overlay.status_only(self.mon, "\u25cf Listening (release F9 to send)"))
        threading.Thread(target=self._live_words, daemon=True).start()

    def _live_words(self):
        """Show what you're saying, live, while you hold F9."""
        last = ""
        while self.recording:
            time.sleep(0.45)
            try:
                text = self.recorder.partial() if self.recording else ""
            except Exception:
                text = ""
            if text and text != last and self.recording:
                last = text
                self.on_ui(lambda t=text: self.overlay.set_status("\u25cf " + t))

    def talk_up(self, _event=None):
        if not self.recording:
            return
        self.recording = False
        self.on_ui(lambda: self.overlay.set_status("Hearing you..."))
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
        self.ask(text, shown=f"\u201c{text}\u201d")

    def next_step(self):
        self.ask("What's next? New screenshot attached.")

    def wrong(self):
        log("  (you pressed F10: that was wrong)")
        self.ask("That was WRONG - it didn't do what I wanted. Look at the new screenshot and "
                 "suggest a different way. Don't repeat the same step.")

    def clear(self):
        self.speaker.stop()
        self.plan_gen += 1
        self._set_steps([])
        self.on_ui(self.overlay.hide)

    def ask(self, question, shown=None):
        if self.busy:
            log("  (still working on the last one)")
            return
        self.busy = True
        threading.Thread(target=self._ask, args=(question, shown), daemon=True).start()

    def _ask(self, question, shown=None):
        try:
            self.plan_gen += 1
            self._set_steps([])
            self.speaker.stop()
            mon = current_monitor()
            self.mon = mon
            self.on_ui(self.overlay.hide, wait=True)   # don't photograph our own circles
            time.sleep(0.12)
            png, scale, size = capture(mon)
            elems = self.finder.snapshot()
            status = (shown + "\n" if shown else "") + "Thinking..."
            self.on_ui(lambda: self.overlay.status_only(mon, status))
            t0 = time.time()
            data = self.brain.ask(question, png, size)
            dt = time.time() - t0
            plan = []
            for st in data.get("steps", [])[:12]:
                xy = None
                if st.get("visible", True) and (st.get("x") or st.get("y")):
                    xy = (round(st["x"] / scale), round(st["y"] / scale))
                plan.append({"label": st["label"], "target": st.get("target", ""), "kind": st.get("kind", "other"),
                             "changes_screen": bool(st.get("changes_screen", True)), "xy": xy,
                             "x": 0, "y": 0, "done": False})
            snapped = 0
            for st in plan:                      # put Claude's guess exactly on the real button
                if st["xy"]:
                    real = Finder.find(elems, st["target"], st["kind"], mon, near=st["xy"], max_dist=120)
                    if real:
                        st["xy"], snapped = real, snapped + 1
            say = data.get("say", "")
            log(f"Claude ({dt:.1f}s, {data.get('_usage', '')}): {say}")
            for i, st in enumerate(plan, 1):
                log(f"   {i}. {st['label']}" + ("" if st["xy"] else "   (found later)"))
            if snapped:
                log(f"   ({snapped} snapped onto the exact button)")
            if data.get("_err"):
                log(f"   detail: {data['_err']}")
            if data.get("done"):
                log("   (task done - type 'new' to start a fresh task)")
            with self.lock:
                self.plan = plan
                self.plan_gen += 1
                self.shot_valid = True
            group = self._group(0, elems) if plan else []
            if group:
                self._show_group(group)
            elif plan:
                self.on_ui(lambda: self.overlay.show(mon, [], status="I can't see step 1 on screen - press F7 to look again",
                                                     plan=self._plan_view()))
            else:
                self.on_ui(self.overlay.hide)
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
        login = getattr(self.brain, "login", "API key")
        log(f"\nModel: {CC_MODEL or MODEL}  effort: {EFFORT}  login: {login}  voice: {'on' if VOICE_OUT else 'off'}\n")
        self.speaker.warm_up()
        threading.Thread(target=self.recorder.load, daemon=True).start()
        if hasattr(self.brain, "prepare"):
            mon = current_monitor()
            size = capture(mon)[2]
            threading.Thread(target=self.brain.prepare, args=(size,), daemon=True).start()
        threading.Thread(target=self.console_loop, daemon=True).start()
        self.root.mainloop()
        self.speaker.stop()
        if hasattr(self.brain, "close"):
            self.brain.close()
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
        for st in steps:
            st.update(target="", kind="other", changes_screen=False, xy=(st["x"], st["y"]))
        self.plan, self.shot_valid = steps, True
        self._set_steps(list(steps))
        mouse.Listener(on_click=self.on_click, daemon=True).start()
        log("Demo: circles near your mouse for 20 s. Click circle 1, then circle 2.")
        self.overlay.show(mon, steps, arrow_from=(x, y), plan=self._plan_view())
        self.speaker.say("This is a demo. Click the red circle.")
        self.root.after(20000, self.root.destroy)
        self.root.mainloop()
        self.speaker.stop()

if __name__ == "__main__":
    if "--demo" in sys.argv:
        App(demo=True).demo()
    else:
        App().run()
