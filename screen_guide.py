"""
Screen Guide - talk to Claude about what's on your screen; it plans the whole task,
answers out loud and points where to click, finding each next step on screen by itself.

Hotkeys (global, work while any app is focused):
  F9   HOLD while you talk, release to send (screenshot + your question)
  F6   do the current step for me (it clicks / types in your place)
  F10  wrong! (look again and try something else)
  F7   "what's next?" (new screenshot) - usually not needed: clicking the
       circle moves on by itself. When a task is done, F7 = do the suggested next task
  F8   clear the circles / stop talking
  F1   tutorial mode on/off: it explains each step AND clicks / types it for you
In this CMD window you can also TYPE a question and press Enter.
Empty Enter = same as F7. Type  new  for a new task,  q  to quit.
Change the AI:  model opus / model sonnet / model haiku     effort low / medium / high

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
import faulthandler
import traceback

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
KOKORO_SPEED = float(os.environ.get("GUIDE_KOKORO_SPEED", "1.3"))
EXPERT_MODEL = os.environ.get("GUIDE_EXPERT_MODEL", "opus")   # after F10 (wrong), a stronger model takes the retry
EXPERT_EFFORT = os.environ.get("GUIDE_EXPERT_EFFORT", "high")
CHECK_CLICKS = os.environ.get("GUIDE_CHECK", "1") != "0"   # 1 = look at the screen 1 s after each click, fix the plan if it went wrong
CHECK_EFFORT = os.environ.get("GUIDE_CHECK_EFFORT", "low")  # the after-click check is quick: low effort
CHECK_DELAY = float(os.environ.get("GUIDE_CHECK_DELAY", "1.0"))  # seconds after your click for the 2nd screenshot
WEB_LOOKUP = os.environ.get("GUIDE_WEB", "1") != "0"      # 1 = Claude may search the program's online help when unsure
ZOOM = os.environ.get("GUIDE_ZOOM", "1") != "0"           # 1 = also send sharp enlarged crops of the toolbar (small icons)
KEY_TALK, KEY_NEXT, KEY_CLEAR, KEY_DO, KEY_WRONG, KEY_TUTOR = "f9", "f7", "f8", "f6", "f10", "f1"
CLICK_RADIUS = 45          # a click this close (px) to a circle counts as "clicked it"
OVERLAY_SECONDS = 90        # circles disappear after this long
HISTORY_TURNS = 6           # how many earlier Q/A pairs Claude remembers (text only, no old images)

HERE = os.path.dirname(os.path.abspath(__file__))

# The model / effort you last chose with `model ...` / `effort ...` - used again on the next start
# (an environment variable like GUIDE_CC_MODEL still wins).
PREFS_FILE = os.path.join(HERE, "prefs.json")


def _load_prefs():
    try:
        with open(PREFS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_prefs():
    try:
        with open(PREFS_FILE, "w", encoding="utf-8") as f:
            json.dump({"cc_model": CC_MODEL, "model": MODEL, "effort": EFFORT}, f, indent=1)
    except OSError:
        pass


_prefs = _load_prefs()
for _env, _key in (("GUIDE_CC_MODEL", "cc_model"), ("GUIDE_MODEL", "model"), ("GUIDE_EFFORT", "effort")):
    if _env not in os.environ and _prefs.get(_key):
        globals()[{"cc_model": "CC_MODEL", "model": "MODEL", "effort": "EFFORT"}[_key]] = _prefs[_key]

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
    try:
        print(msg, flush=True)
    except UnicodeEncodeError:               # a console that can't show some character
        enc = sys.stdout.encoding or "ascii"
        print(str(msg).encode(enc, "replace").decode(enc), flush=True)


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


def grab(mon):
    """Raw screenshot of one monitor (fast, ~30 ms; encode later with encode())."""
    import mss
    from PIL import Image
    with (mss.MSS() if hasattr(mss, "MSS") else mss.mss()) as sct:
        raw = sct.grab(mon)
    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


def capture(mon):
    """Screenshot of one monitor, downscaled for the model, with a light pixel ruler.
    Returns (png_bytes, scale) where real_px = model_px / scale."""
    return encode(grab(mon))


def encode(img):
    from PIL import Image, ImageDraw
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


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def _zoom_crop(img, box, scale, mag=1.5):
    """Sharp crop of the full-resolution screenshot (box in monitor pixels), enlarged mag times.
    Its magenta ticks are labelled in the MAIN (downscaled) screenshot's coordinates, so Claude
    can read an icon's x,y straight off them."""
    from PIL import Image, ImageDraw
    l, t, r, b = box
    crop = img.crop(box).resize((round((r - l) * mag), round((b - t) * mag)), Image.LANCZOS)
    d = ImageDraw.Draw(crop)
    k = mag / scale                                   # zoom pixels per main-screenshot pixel
    for X in range((int(l * scale) // 25 + 1) * 25, int(r * scale), 25):
        x = round((X / scale - l) * mag)
        d.line([(x, 0), (x, 10 if X % 50 == 0 else 5)], fill=(255, 0, 255), width=1)
        if X % 50 == 0:
            d.text((x + 2, 10), str(X), fill=(255, 0, 255))
    for Y in range((int(t * scale) // 25 + 1) * 25, int(b * scale), 25):
        y = round((Y / scale - t) * mag)
        d.line([(0, y), (10 if Y % 50 == 0 else 5, y)], fill=(255, 0, 255), width=1)
        if Y % 50 == 0:
            d.text((12, y - 5), str(Y), fill=(255, 0, 255))
    del k
    buf = io.BytesIO()
    crop.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def zoom_crops(img, mon, scale, around_cursor=False):
    """Enlarged crops of the toolbar/ribbon strip of the window in front (where the small
    unnamed icons are), in pieces <= 1000 px wide; optionally also the area around the mouse."""
    if not ZOOM or scale > 0.9:
        return []
    W, H = img.size
    out = []
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        rc = _RECT()
        if hwnd and ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rc)):
            l, t = max(0, rc.left - mon["left"]), max(0, rc.top - mon["top"])
            r, b = min(W, rc.right - mon["left"]), min(H, rc.top - mon["top"] + 230)
            if r - l > 200 and b - t > 60:
                n = -(-(r - l) // 1000)
                step = -(-(r - l) // n)
                for x0 in range(l, r, step):
                    out.append(_zoom_crop(img, (x0, t, min(r, x0 + step), b), scale))
    except Exception as e:
        log(f"  (zoom crop skipped: {e!r})")
    if around_cursor:
        cx, cy = cursor_pos()
        cx, cy = cx - mon["left"], cy - mon["top"]
        if 0 <= cx < W and 0 <= cy < H:
            l, t = max(0, cx - 350), max(0, cy - 220)
            out.append(_zoom_crop(img, (l, t, min(W, l + 700), min(H, t + 440)), scale))
    return out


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
    Step labels are made ahead of time (prepare) while you're still on the step before, so
    they start the instant they're needed. If Kokoro isn't installed, uses the Microsoft
    online neural voice. Never a robotic voice."""

    def __init__(self):
        self.gen = 0          # bumps on every stop/say so stale audio never plays
        self.kokoro = None
        self._load_lock = threading.Lock()
        self._make_lock = threading.Lock()
        self.cache = {}       # text -> (audio, sample rate)
        self._tick = None
        self.idle = threading.Event()   # set when nothing is being said
        self.idle.set()

    # ---- control ----
    def stop(self):
        self.gen += 1
        self.idle.set()
        try:
            import sounddevice as sd
            sd.stop()
        except Exception:
            pass

    def say(self, text, on_done=None):
        """Speak text; on_done() runs when it has finished (or was cut off)."""
        if not VOICE_OUT or not text:
            if on_done:
                threading.Timer(0.6, on_done).start()
            return
        self.stop()
        gen = self.gen
        self.idle.clear()
        threading.Thread(target=self._speak, args=(text, gen, on_done), daemon=True).start()

    def warm_up(self):
        """Load the local voice at startup (takes ~2 s) so the first answer speaks at once."""
        if VOICE_OUT:
            threading.Thread(target=self._load_kokoro, daemon=True).start()

    def prepare(self, *texts):
        """Make these lines in the background so they play with no delay later."""
        if VOICE_OUT:
            threading.Thread(target=lambda: [self.make(t) for t in texts if t], daemon=True).start()

    def make(self, text):
        """Make every phrase of a line now (cached)."""
        for p in self._phrases(text):
            self.clip(p)

    def clip(self, text):
        """(audio, rate) for one phrase, from the cache or made now. None if no local voice."""
        if not VOICE_OUT or not text:
            return None
        if text in self.cache:
            return self.cache[text]
        k = self._load_kokoro()
        if k is None:
            return None
        try:
            with self._make_lock:
                if text in self.cache:
                    return self.cache[text]
                audio, sr = k.create(text, voice=KOKORO_VOICE, speed=KOKORO_SPEED, lang="en-us")
        except Exception as e:
            log(f"  (voice error: {e.__class__.__name__})")
            return None
        if len(self.cache) > 60:
            self.cache.clear()
        self.cache[text] = (audio, sr)
        return audio, sr

    def length(self, text):
        """Seconds the line takes, if it's already made; else None."""
        clips = [self.cache.get(p) for p in self._phrases(text or "")]
        if not clips or None in clips:
            return None
        return sum(len(a) / sr for a, sr in clips)

    def tick(self):
        """Short soft click sound: your click was accepted."""
        if not VOICE_OUT:
            return
        try:
            import numpy as np
            import sounddevice as sd
            if self._tick is None:
                t = np.arange(int(24000 * 0.07)) / 24000
                self._tick = (0.18 * np.sin(2 * np.pi * 1320 * t) * np.exp(-t * 60)).astype(np.float32)
            sd.play(self._tick, 24000)
        except Exception:
            pass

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
        # The local voice needs ~0.5 s for 4 words but ~1.5 s for a long phrase, so the FIRST
        # chunk is only a few words (sound starts fast) and the rest is cut so each chunk is
        # made while the one before it plays. Up to 6 words (step labels) stay whole.
        short = []
        for p in out:
            words, limit = p.split(), (4 if not short else 9)
            while len(words) > limit + 2:
                short.append(" ".join(words[:limit]))
                words, limit = words[limit:], 9
            short.append(" ".join(words))
        return [p for p in short if p]

    def _speak(self, text, gen, on_done):
        try:
            if self._load_kokoro() is None:
                return self._online(text, gen)
            import sounddevice as sd
            q = queue.Queue()

            def make():
                for p in self._phrases(text):
                    if gen != self.gen:
                        break
                    c = self.clip(p)
                    if c is None:
                        break
                    q.put(c)
                q.put(None)

            threading.Thread(target=make, daemon=True).start()
            while True:
                item = q.get()
                if item is None or gen != self.gen:
                    return
                sd.play(item[0], item[1])
                sd.wait()
        finally:
            if gen == self.gen:
                self.idle.set()
            if on_done:
                on_done()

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
            sd.wait()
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
- LOOK IT UP when unsure (only if you have the WebSearch / WebFetch tools): if you don't reliably know \
how THIS program does the task, search the vendor's official help / manual first, then plan. In \
specialist software (Advance Design, Robot, ETABS, Tekla, a Revit add-in...) this is REQUIRED whenever \
your plan has steps that are not visible on the screen yet (menus, dialogs, context menus) and neither \
SOFTWARE NOTES nor a path that WORKED before covers them: don't write hidden step names from memory. \
Don't search for \
things you know well (Windows, Excel basics, an obvious visible button). 1-3 quick lookups at most. \
If the docs confirmed a procedure, put one short reusable fact in "doc_note", like \
"Advance Design: levels are created as systems: right-click Structure > Create subsystem (source: <URL>)"; \
otherwise doc_note = "". Never put guesses in doc_note.
- ASK only when the request is truly ambiguous (two quite different tasks fit, or a choice you can't \
sensibly make yourself, like which of several files or elements): then ask_user = true, steps = [], and \
"say" = ONE short question. If a sensible default exists, don't ask: act. Otherwise ask_user = false. \
The user's answer arrives in the next message; the goal stays in CONTEXT.
- After the screenshot there may be ZOOM images: sharp, enlarged crops of the toolbar / ribbon (and \
sometimes the area around the mouse) so small icons are readable. Their magenta tick labels are in the \
MAIN screenshot's pixel coordinates: read an icon's x,y from those labels, never the zoom image's own pixels.
- After the CONTEXT block there may be a SCREEN ELEMENTS list: the real controls Windows reports \
for the app in front, as  text | kind | x,y  (x,y = center in THIS screenshot's pixels). It is exact, \
the picture is not: when a step's target is in that list, copy its text EXACTLY into "target" and use its \
x,y. Only use the screenshot for things not in the list (unnamed icons, the 3D/drawing view, canvas \
points). Never invent a control name that is in neither the list nor the picture. Rows of kind \
"icon (tooltip)" are icons without a caption, named by their tooltip / help text: use that text as target.
- GREYED OUT controls (marked so in the list, or drawn faded / grey in the picture) are disabled: \
clicking them does nothing. Never make a step that clicks one. First plan what enables it (select an \
element in the model or tree, switch mode, close a dialog, fill a required field, run the analysis...), \
then the control itself. If you can't tell what enables it, say so in "say" instead of guessing.
- Every message starts with a CONTEXT block written by the app: the user's current goal, the \
plan with the steps already done, and what happened recently (their questions, your answers, \
their clicks, F10 = "that was wrong"). TRUST IT: it is your memory, even if earlier turns of this \
conversation are missing. Never answer "I don't know what you wanted" when the goal is in CONTEXT.
- If the user says your last step was wrong, don't repeat it; look again and try another way \
toward the SAME goal from CONTEXT.
- If the task is finished, set done=true and steps=[].
- "next_task" = the logical next thing they will probably want after this task, as a short instruction in English (e.g. "Check the axial loads in the results table"), or "" if nothing obvious.
- For typing, make the field its own step with the label "Type <exact text>", the field's label as target, and "text" = the EXACT characters to type (it is typed for them). Never a placeholder or description like "combination name" or "value": if the user didn't say what to type, choose a sensible real value yourself (e.g. a combination name like "ULS 1.35G+1.5Q", a level name like "Level 1"). "text" = "" for non-typing steps. "x","y" of a typing step = the center of the input box itself (not its label); for a grid/table cell, the center of that cell.
- "why" = "" normally. Only when the message says TUTORIAL MODE: one short spoken sentence per step that teaches what this step does or why it is needed (e.g. "This opens the load case settings."), in English.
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
                    "why": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["label", "target", "kind", "changes_screen", "visible", "x", "y", "why", "text"],
                "additionalProperties": False,
            },
        },
        "done": {"type": "boolean"},
        "next_task": {"type": "string"},
        "ask_user": {"type": "boolean"},
        "doc_note": {"type": "string"},
    },
    "required": ["say", "steps", "done", "next_task", "ask_user", "doc_note"],
    "additionalProperties": False,
}


CHECK_SYSTEM = SYSTEM + """

YOUR JOB NOW IS DIFFERENT: you are the after-click checker. The user just clicked one step of \
the plan. You get TWO screenshots: image 1 = the screen at the moment of the click, image 2 = about \
one second later. Compare them and decide if the click did what that step was meant to do and the \
rest of the plan can still work.
- "ok" = true when everything is on track (the menu/dialog/selection appeared as expected, or the \
step simply needs no visible change, or the app is visibly still loading). Then say="" and steps=[]. \
Be quick; most clicks are fine.
- "ok" = false ONLY for a real problem you can SEE in image 2: an error or warning message, a \
different dialog than expected, the wrong item selected or opened, the click landed on the wrong \
thing, or the next planned step clearly can't work on this screen. Then "say" = one short spoken \
sentence naming the problem and the fix, and "steps" = the corrected REMAINING plan from the screen \
in image 2 (coordinates in image 2's pixels), toward the same goal from CONTEXT.
"""

CHECK_SCHEMA = json.loads(json.dumps(SCHEMA))
CHECK_SCHEMA["properties"]["ok"] = {"type": "boolean"}
for _k in ("ask_user", "doc_note"):                 # the checker never asks or looks things up
    del CHECK_SCHEMA["properties"][_k]
CHECK_SCHEMA["required"] = ["ok"] + [r for r in CHECK_SCHEMA["required"] if r not in ("ask_user", "doc_note")]
WEB_TOOLS = ("WebSearch", "WebFetch")


def _partial_plan(buf):
    """From the JSON Claude has written so far: the "say" text (once complete) and the
    steps that are already complete. Lets step 1 show before the whole plan is done."""
    import re
    say = None
    m = re.search(r'"say"\s*:\s*"((?:[^"\\]|\\.)*)"', buf)
    if m:
        try:
            say = json.loads('"' + m.group(1) + '"')
        except ValueError:
            pass
    steps = []
    k = buf.find('"steps"')
    k = buf.find("[", k) if k >= 0 else -1
    if k < 0:
        return say, steps
    depth, start, ins, esc = 0, None, False, False
    for idx in range(k + 1, len(buf)):
        ch = buf[idx]
        if ins:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                ins = False
        elif ch == '"':
            ins = True
        elif ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    steps.append(json.loads(buf[start:idx + 1]))
                except ValueError:
                    pass
                start = None
        elif ch == "]" and depth == 0:
            break
    return say, steps


def _images(png):
    """One screenshot (bytes) or several (list) -> image content blocks."""
    return [{"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                          "data": base64.standard_b64encode(p).decode()}}
            for p in (png if isinstance(png, (list, tuple)) else [png])]


class Brain:
    def __init__(self, system=None, schema=None, effort=None, model=None, web=False):
        self.system, self.schema, self.effort = system or SYSTEM, schema or SCHEMA, effort or EFFORT
        self.model, self.web = model, web
        import anthropic
        key_file = os.path.join(HERE, "api_key.txt")
        if not os.environ.get("ANTHROPIC_API_KEY") and os.path.exists(key_file):
            with open(key_file, encoding="utf-8") as f:
                self.client = anthropic.Anthropic(api_key=f.read().strip())
        else:
            self.client = anthropic.Anthropic()
        self.anthropic = anthropic
        self.history = []   # text-only past turns

    def ask(self, question, png, size, on_partial=None, on_tool=None):
        W, H = size
        messages = self.history + [{"role": "user", "content": _images(png) + [{"type": "text", "text": question}]}]
        a = self.anthropic
        extra = {}
        if self.web:                             # the program's online help, when Claude is unsure
            extra["tools"] = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 3},
                              {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 2}]
        try:
            for _ in range(4):                   # pause_turn = a long web lookup; let it continue
                resp = self.client.beta.messages.create(
                    model=self.model or MODEL,
                    max_tokens=16000,
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                    system=self.system.format(W=W, H=H),
                    output_config={"effort": self.effort,
                                   "format": {"type": "json_schema", "schema": self.schema}},
                    messages=messages,
                    **extra,
                )
                if on_tool and any(b.type == "server_tool_use" for b in resp.content):
                    on_tool("WebSearch")
                if resp.stop_reason != "pause_turn":
                    break
                messages = messages + [{"role": "assistant", "content": resp.content}]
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
        texts = [b.text for b in resp.content if b.type == "text"]
        text = texts[-1] if texts else ""        # after a web lookup, the JSON is the last text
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

    def __init__(self, system=None, schema=None, effort=None, max_turns=12, model=None, web=False):
        import shutil
        self.system, self.schema, self.effort = system or SYSTEM, schema or SCHEMA, effort or EFFORT
        self.model = model          # None = the global CC_MODEL (changed with `model ...`)
        self.web = web              # may search / read the program's online help
        # Restarted after this many answers so old screenshots don't pile up. Nothing is
        # forgotten: every question carries the app's CONTEXT block (goal, plan, recent events).
        self.MAX_TURNS_PER_TASK = max_turns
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
               "--verbose", "--include-partial-messages",
               "--system-prompt", self.system.format(W=W, H=H),
               "--tools", ",".join(WEB_TOOLS) if self.web else "",
               "--strict-mcp-config", "--disable-slash-commands",
               "--json-schema", json.dumps(self.schema),
               "--effort", self.effort]
        if self.web:
            cmd += ["--allowedTools", ",".join(WEB_TOOLS)]
        if self.model or CC_MODEL:
            cmd += ["--model", self.model or CC_MODEL]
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

    def ask(self, question, png, size, on_partial=None, on_tool=None):
        with self.lock:
            if self.turns >= self.MAX_TURNS_PER_TASK:
                self._kill(self.proc)
                self.proc = None
            p = self._take_process(size)
            msg = {"type": "user", "message": {"role": "user", "content":
                   _images(png) + [{"type": "text", "text": question}]}}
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
                buf, sent, said = "", 0, False
                for line in p.stdout:
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if ev.get("type") == "stream_event":     # the plan as it's being written
                        e = ev.get("event", {})
                        if e.get("type") == "content_block_start":
                            buf, sent, said = "", 0, False
                            name = (e.get("content_block") or {}).get("name", "")
                            if on_tool and name in WEB_TOOLS:
                                try:
                                    on_tool(name)
                                except Exception:
                                    pass
                        d = e.get("delta") or {}
                        if on_partial and d.get("type") == "input_json_delta":
                            buf += d.get("partial_json", "")
                            say, steps = _partial_plan(buf)
                            if say and (len(steps) > sent or not said):
                                said, sent = True, len(steps)     # sentence first (voice starts), then each step
                                try:
                                    on_partial(say, steps)
                                except Exception as ex:
                                    log(f"  (early step error: {ex!r})")
                        continue
                    if ev.get("type") == "result":
                        box["r"] = ev
                        return

            t = threading.Thread(target=read, daemon=True)
            t.start()
            t.join(240 if self.web else 120)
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
                    return self.ask(question, png, size, on_partial, on_tool)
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


def make_brain(checker=False, expert=False):
    has_key = os.environ.get("ANTHROPIC_API_KEY") or os.path.exists(os.path.join(HERE, "api_key.txt"))
    mode = GUIDE_MODE or ("api" if has_key else "pro")
    if checker:      # second, separate Claude for the after-click check, so it never blocks the main one
        kw = dict(system=CHECK_SYSTEM, schema=CHECK_SCHEMA, effort=CHECK_EFFORT)
        return Brain(**kw) if mode == "api" else ProBrain(max_turns=6, **kw)
    if expert:       # the F10 retry: stronger model, thinks longer
        api_model = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5"}.get(EXPERT_MODEL, EXPERT_MODEL)
        return (Brain(effort=EXPERT_EFFORT, model=api_model, web=WEB_LOOKUP) if mode == "api"
                else ProBrain(effort=EXPERT_EFFORT, model=EXPERT_MODEL, max_turns=6, web=WEB_LOOKUP))
    log(f"Mode: {'API key' if mode == 'api' else 'Claude Pro subscription (via Claude Code)'}"
        f" - model: {MODEL if mode == 'api' else CC_MODEL}, effort: {EFFORT}")
    return Brain(web=WEB_LOOKUP) if mode == "api" else ProBrain(web=WEB_LOOKUP)


# --------------------------------------------------------------------------
# Overlay: transparent, always on top, clicks pass through it
# --------------------------------------------------------------------------
KEY_COLOR = "#ff00fe"   # this exact colour becomes see-through
GWL_EXSTYLE = -20
WS_EX_LAYERED, WS_EX_TRANSPARENT = 0x80000, 0x20
WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80, 0x8000000


class Overlay:
    """One step at a time. While the step is spoken, a pointer glides to it; when the voice
    stops, a circle appears there and only then does your click count. The step after it is
    shown faded if it's already on screen. Positions are REAL pixels relative to the monitor.
    The overlay is left out of screenshots, so it can stay up while Claude looks."""

    ARROW = [(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)]   # mouse-pointer shape
    STEP_COLORS = ["#e8457c", "#4f7cff", "#a855f7"]      # pink, blue, purple (never green: green = done)
    DONE_COLOR = "#22c55e"
    FADED = "#6b7280"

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
        # keep the overlay out of screenshots (Windows 10 2004+), so Claude never sees our pointers
        self.invisible_to_capture = bool(ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x11))
        self.hide_job = None
        self.anim_job = None
        self.visible = False
        self.mon = None
        self._reset()

    def _reset(self):
        self.cur = None             # {"x","y","label","color"} step being shown
        self.armed = False          # circle shown: your click counts now
        self.glide = (None, 0, 1.0)  # (from (x,y), start time, seconds)
        self.tip = None             # where the pointer is drawn now
        self.nxt = None             # faded next step {"x","y","label"} or None
        self.flash = None           # (x, y, t0): green check where you just clicked
        self.counter = ""           # "Step 3 of 9 · next: ..."
        self.status, self.status_t0 = None, 0
        self.thinking = False

    # ---- control (Tk thread only) ----
    def _open(self, mon):
        if self.mon != mon or not self.visible:
            self.win.geometry(f"{mon['width']}x{mon['height']}+{mon['left']}+{mon['top']}")
        self.mon = mon
        if not self.visible:
            self.win.deiconify()
            self.win.attributes("-topmost", True)
            self.visible = True
        if not self.anim_job:
            self._draw()
        if self.hide_job:
            self.root.after_cancel(self.hide_job)
        self.hide_job = self.root.after(OVERLAY_SECONDS * 1000, self.hide)

    def hide(self):
        if self.anim_job:
            self.root.after_cancel(self.anim_job)
            self.anim_job = None
        self.canvas.delete("all")
        self.win.withdraw()
        self.visible = False
        self._reset()

    def present(self, mon, cur, nxt, counter, glide_from, seconds):
        """Glide a pointer to cur over `seconds` (while it's spoken). No circle yet."""
        self._open(mon)
        self.cur, self.nxt, self.counter, self.armed = dict(cur), nxt, counter, False
        self.glide = (glide_from or (cur["x"], cur["y"]), time.time(), max(0.35, seconds))
        self.status, self.thinking = None, False

    def arm(self):
        self.armed = True

    def accepted(self):
        """Your click hit it: green check there; pointer stays to glide on to the next step."""
        if self.cur:
            self.flash = (self.cur["x"], self.cur["y"], time.time())
        self.cur, self.armed, self.nxt = None, False, None

    def set_next(self, nxt):
        self.nxt = nxt

    def status_only(self, mon, text, thinking=False):
        self._open(mon)
        self.cur, self.nxt, self.armed, self.counter = None, None, False, ""
        self.status, self.status_t0, self.thinking = text, time.time(), thinking

    def set_status(self, text, thinking=None):
        """Change the status line (keeps the step) and restart its seconds counter."""
        self.status, self.status_t0 = text, time.time()
        if thinking is not None:
            self.thinking = thinking

    # ---- drawing ----
    @staticmethod
    def _pill(c, x0, y0, x1, y1, fill):
        r = (y1 - y0) / 2
        pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1, x1 - r, y1,
               x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
        return c.create_polygon(pts, smooth=True, fill=fill, outline="")

    def _cursor(self, c, tip, col, k):
        pts = [v for (ax, ay) in self.ARROW for v in (tip[0] + ax * k, tip[1] + ay * k)]
        c.create_polygon(pts, fill=col, outline="white", width=2, joinstyle="round")

    def _tag(self, c, tip, text, col, size, k, W, H):
        t = c.create_text(0, 0, text=text, anchor="nw", fill="white", font=("Segoe UI", size, "bold"))
        x1, y1, x2, y2 = c.bbox(t)
        tw, th = x2 - x1, y2 - y1
        px = tip[0] + 14 * k
        if px + tw + 24 > W:
            px = tip[0] - tw - 30
        py = min(max(tip[1] + 20 * k, 4), H - th - 14)
        c.coords(t, px + 12, py + 5)
        c.tag_lower(self._pill(c, px, py, px + tw + 24, py + th + 10, col), t)

    def _draw(self):
        c = self.canvas
        c.delete("all")
        W, H = self.mon["width"], self.mon["height"]
        now = time.time()
        ph = abs(((now * 25) % 24) - 12) / 12                  # 0..1 pulse

        if self.nxt:                                            # faded: what comes after
            x, y = self.nxt["x"], self.nxt["y"]
            c.create_oval(x - 12, y - 12, x + 12, y + 12, outline=self.FADED, width=2, dash=(4, 4))
            self._tag(c, (x, y), "next: " + self.nxt["label"], self.FADED, 9, 1.0, W, H)

        if self.flash:                                          # you clicked it: green check
            x, y, t0 = self.flash
            a = (now - t0) / 0.5
            if a >= 1:
                self.flash = None
            else:
                r = 14 + 16 * a
                c.create_oval(x - r, y - r, x + r, y + r, outline=self.DONE_COLOR, width=3)
                c.create_text(x, y, text="✓", fill=self.DONE_COLOR, font=("Segoe UI", 16, "bold"))

        if self.cur:
            x, y, col = self.cur["x"], self.cur["y"], self.cur["color"]
            src, t0, dur = self.glide
            p = min(1.0, (now - t0) / dur)
            p = 1 - (1 - p) ** 3                                # ease out
            tip = (src[0] + (x - src[0]) * p, src[1] + (y - src[1]) * p)
            if p >= 1 and not self.armed:                       # arrived, still talking: small bob
                tip = (x, y - 4 * ph)
            if self.armed:                                      # done talking: click here
                r = 16 + 8 * ph
                c.create_oval(x - r, y - r, x + r, y + r, outline=col, width=4)
                c.create_oval(x - 4, y - 4, x + 4, y + 4, fill=col, outline="white")
            self.tip = tip
            self._cursor(c, tip, col, 2.0)
            self._tag(c, tip, self.cur["label"], col, 13, 2.0, W, H)
        elif self.thinking:                                     # thinking: pointer by your mouse
            mx, my = cursor_pos()
            tip = (mx - self.mon["left"] + 22, my - self.mon["top"] + 22)
            self.tip = tip
            self._cursor(c, tip, self.STEP_COLORS[0], 1.4)
            dots = "•" * (1 + int(now * 3) % 3)
            self._tag(c, tip, "thinking " + dots, self.STEP_COLORS[0], 10, 1.4, W, H)

        if self.counter:                                        # small: "Step 3 of 9 · next: ..."
            t = c.create_text(W - 24, H - 60, text=self.counter, anchor="se", fill="white",
                              font=("Segoe UI", 10, "bold"))
            x1, y1, x2, y2 = c.bbox(t)
            c.tag_lower(self._pill(c, x1 - 12, y1 - 4, x2 + 12, y2 + 4, "#1b1b1b"), t)

        if self.status:
            text = self.status
            if text.endswith("..."):
                text += f" {int(now - self.status_t0)}s"
            t = c.create_text(W // 2, H - 80, text=text, fill="white", font=("Segoe UI", 13, "bold"),
                              width=min(W - 200, 900), justify="center")
            x1, y1, x2, y2 = c.bbox(t)
            c.tag_lower(self._pill(c, x1 - 16, y1 - 7, x2 + 16, y2 + 7, "#1b1b1b"), t)
        self.anim_job = self.root.after(30, self._draw)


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
            done, box, fn = self.jobs.get()
            try:
                box["r"] = fn() if self.ok else None
            except Exception:
                box["r"] = None
            done.set()

    def _run(self, fn, timeout=4):
        done, box = threading.Event(), {}
        self.jobs.put((done, box, fn))
        done.wait(timeout)
        return box.get("r")

    def focus_editable(self):
        """True if keyboard focus is in a text box (so typing can't trigger buttons/shortcuts),
        False if it's somewhere else, None if unknown."""
        def job():
            import uiautomation as auto
            c = auto.GetFocusedControl()
            if c is None:
                return None
            ct = c.ControlType
            if ct in (auto.ControlType.EditControl, auto.ControlType.DocumentControl):
                try:
                    return not c.GetValuePattern().IsReadOnly
                except Exception:
                    return True
            if ct == auto.ControlType.ComboBoxControl:
                try:
                    return not c.GetValuePattern().IsReadOnly
                except Exception:
                    return False
            return False
        r = self._run(job, 2)
        if r is not None:
            return r
        return _win32_focus_is_edit()

    def snapshot(self):
        """All named, visible elements of the app in front (incl. its open menus/dialogs)."""
        return self._run(self._snapshot) or []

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
                for prop in (30005, 30001, 30003, 30022, 30013, 30010):  # name, rect, type, offscreen, help, enabled
                    cr.AddProperty(prop)
                tops = ia.GetRootElement().FindAllBuildCache(2, ia.CreatePropertyCondition(30002, pid.value), cr)
                labelled = ia.CreateOrCondition(ia.CreateNotCondition(ia.CreatePropertyCondition(30005, "")),
                                                ia.CreateNotCondition(ia.CreatePropertyCondition(30013, "")))
                every = ia.CreateAndCondition(labelled, ia.CreatePropertyCondition(30022, False))  # named/tooltip + on screen
                for i in range(tops.Length):
                    try:
                        arr = tops.GetElement(i).FindAllBuildCache(4, every, cr)
                    except Exception:
                        continue                  # a popup that just closed: skip it, keep the rest
                    for j in range(arr.Length):
                        try:
                            e = arr.GetElement(j)
                            if e.CachedIsOffscreen:
                                continue
                        except Exception:
                            continue              # one element that vanished: skip just it
                        name, tip = e.CachedName, ""
                        if not name:                      # an icon without a caption: use its tooltip
                            try:
                                name = tip = " ".join((e.CachedHelpText or "").split())[:80]
                            except Exception:
                                name = ""
                            if _junk_tip(name):
                                name = ""
                        if not name:
                            continue
                        r = e.CachedBoundingRectangle
                        if r.right - r.left < 6 or r.bottom - r.top < 6:
                            continue
                        try:
                            off = not e.CachedIsEnabled
                        except Exception:
                            off = False
                        flags = ("tip " if tip else "") + ("off" if off else "")
                        out.append((_norm(name), e.CachedControlType, (r.left, r.top, r.right, r.bottom), name,
                                    flags.strip()))
        except Exception as ex:
            log(f"  (screen reader error: {ex.__class__.__name__})")
        return out

    def element_at(self, x, y):
        """(name, kind, program) of the control under screen point x,y - for 'remember'."""
        def job():
            import uiautomation as auto
            c = auto.ControlFromPoint(x, y)
            for _ in range(3):                    # an unnamed inner part: use its named button/item
                if c is None:
                    return None
                name = (c.Name or "").strip()
                if not name and not _junk_tip((c.HelpText or "").strip()):
                    name = (c.HelpText or "").strip()
                if name:
                    return " ".join(name.split())[:80], c.ControlType, _proc_name(c.ProcessId)
                if c.ControlType in (auto.ControlType.PaneControl, auto.ControlType.WindowControl):
                    break
                c = c.GetParentControl()
            return "", (c.ControlType if c else 0), _proc_name(c.ProcessId) if c else ""
        return self._run(job, 2)

    def enabled_at(self, x, y):
        """True / False = the control under screen point x,y is clickable / greyed out; None = can't tell."""
        def job():
            import uiautomation as auto
            c = auto.ControlFromPoint(x, y)
            if c is None or c.ProcessId == os.getpid():
                return None                       # our own overlay is in the way
            return bool(c.IsEnabled)
        return self._run(job, 2)

    @staticmethod
    def find(elems, target, kind, mon, near=None, max_dist=None, info=None):
        """Center (monitor-relative) of the best element whose text matches target, or None.
        Greyed-out matches lose to clickable ones; info["off"] tells if the one chosen is greyed out."""
        want = _norm(target)
        if not want:
            return None
        types = UIA_KINDS.get(kind, ())
        best = None
        for n, ct, (l, t, r, b), *extra in elems:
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
            off = len(extra) > 1 and "off" in extra[1]
            if off:
                score -= 2.5                             # a clickable twin wins
            if best is None or score > best[0]:
                best = (score, round(cx), round(cy), off)
        if info is not None:
            info["off"] = bool(best and best[3])
        return (best[1], best[2]) if best else None


UIA_NAMES = {50000: "button", 50031: "split button", 50011: "menu item", 50010: "menu", 50024: "tree item",
             50019: "tab", 50004: "field", 50003: "dropdown", 50007: "list item", 50002: "checkbox",
             50013: "radio", 50020: "text", 50005: "link", 50029: "cell", 50034: "header item"}


def elements_text(elems, mon, scale, limit=220):
    """The SCREEN ELEMENTS block for Claude: real control names + centers in screenshot pixels."""
    seen, rows = set(), []
    for _n, ct, (l, t, r, b), *raw in elems:
        name = " ".join((raw[0] if raw else _n).split())[:60]
        cx, cy = (l + r) / 2 - mon["left"], (t + b) / 2 - mon["top"]
        if not name or not (0 <= cx < mon["width"] and 0 <= cy < mon["height"]):
            continue
        x, y = round(cx * scale), round(cy * scale)
        key = (name.lower(), x // 8, y // 8)
        if key in seen:
            continue
        seen.add(key)
        flags = raw[1] if len(raw) > 1 else ""
        kind = "icon (tooltip)" if "tip" in flags else UIA_NAMES.get(ct, "other")
        grey = " | GREYED OUT" if "off" in flags else ""
        rows.append((ct == 50020, y, x, f"{name} | {kind} | {x},{y}{grey}"))
    if not rows:
        return ""
    rows.sort(key=lambda r: (r[0], r[1], r[2]))     # controls first, plain text labels last
    rows = rows[:limit]
    rows.sort(key=lambda r: (r[1], r[2]))           # then top-to-bottom, left-to-right
    return "SCREEN ELEMENTS (text | kind | x,y in screenshot pixels):\n" + "\n".join(r[3] for r in rows) + "\n\n"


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


def _win32_focus_is_edit():
    """Fallback: is the focused window an edit control? None if unknown."""
    try:
        class GUITHREADINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("flags", ctypes.c_ulong),
                        ("hwndActive", ctypes.c_void_p), ("hwndFocus", ctypes.c_void_p),
                        ("hwndCapture", ctypes.c_void_p), ("hwndMenuOwner", ctypes.c_void_p),
                        ("hwndMoveSize", ctypes.c_void_p), ("hwndCaret", ctypes.c_void_p),
                        ("rcCaret", ctypes.c_long * 4)]
        gi = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
        if not ctypes.windll.user32.GetGUIThreadInfo(0, ctypes.byref(gi)):
            return None
        if gi.hwndCaret:                       # a blinking text cursor = a text box
            return True
        if not gi.hwndFocus:
            return None
        buf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetClassNameW(ctypes.c_void_p(gi.hwndFocus), buf, 256)
        return "edit" in buf.value.lower()
    except Exception:
        return None


def foreground_app():
    """File name of the program in front, e.g. 'advancedesign.exe' ('' if unknown)."""
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        pid = ctypes.c_ulong()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return _proc_name(pid.value)
    except Exception:
        return ""


# UIA control type -> the plan's "kind" words (for paths you teach with 'remember')
UIA_KINDS_BACK = {50000: "button", 50031: "button", 50011: "menu item", 50024: "tree item", 50019: "tab",
                  50004: "field", 50003: "field", 50007: "list item", 50002: "checkbox"}
CONSOLES = {"cmd.exe", "conhost.exe", "windowsterminal.exe", "openconsole.exe", "python.exe", "py.exe",
            "powershell.exe", "pwsh.exe", ""}


def _junk_tip(text):
    """Help text that is really an internal class name ('ControlPane'), not a tooltip."""
    import re
    return bool(re.fullmatch(r"[A-Za-z_.]*[a-z][A-Z][A-Za-z_.]*", text or ""))


def _proc_name(pid):
    """File name of a process id, e.g. 'advancedesign.exe' ('' if unknown)."""
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)   # query limited information
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(520)
            size = ctypes.c_ulong(520)
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        pass
    return ""


class Memory:
    """Paths that worked: when you finish a task, its steps are saved per program
    (learned.json, stays on this PC). Similar later questions get them as a hint, so
    Claude repeats what worked instead of guessing."""

    FILE = os.path.join(HERE, "learned.json")
    STOP = {"the", "and", "how", "what", "with", "for", "can", "you", "want", "need", "show", "where",
            "this", "that", "into", "from", "have", "make", "then", "them", "they", "your", "please"}

    def __init__(self):
        try:
            with open(self.FILE, encoding="utf-8") as f:
                self.items = json.load(f)
        except (OSError, ValueError):
            self.items = []

    @classmethod
    def _words(cls, text):
        import re
        return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in cls.STOP}

    def save_failure(self, app, task, step, note=""):
        """A step the user marked WRONG (F10) for this task: don't suggest it again."""
        if not task or not step:
            return
        self.items.append({"app": app, "task": task, "failed": True, "note": note,
                           "steps": [{"label": step["label"], "target": step.get("target", ""),
                                      "kind": step.get("kind", "other")}]})
        self._write()

    def _write(self):
        self.items = self.items[-300:]
        try:
            with open(self.FILE, "w", encoding="utf-8") as f:
                json.dump(self.items, f, indent=1)
        except OSError as e:
            log(f"  (couldn't save learned path: {e})")

    def save(self, app, task, plan, taught=False):
        if not task or not plan:
            return
        steps = [{"label": s["label"], "target": s["target"], "kind": s["kind"]} for s in plan]
        self.items = [i for i in self.items if not (i["app"] == app and i["task"] == task and not i.get("failed"))]
        item = {"app": app, "task": task, "steps": steps}
        if taught:
            item["taught"] = True            # the user showed this path themselves: fully trusted
        self.items.append(item)
        self._write()

    def hint(self, app, question, worked=True):
        """Earlier paths in this program for similar questions: up to 3 that WORKED (unless
        worked=False) and up to 6 steps the user marked WRONG."""
        want = self._words(question)
        good, bad = [], []
        for i in self.items:
            if i["app"] != app:
                continue
            common = len(want & self._words(i["task"]))
            if common >= 2 or (common and len(want) <= 2):
                (bad if i.get("failed") else good).append((common, i))
        good.sort(key=lambda t: -t[0])
        bad.sort(key=lambda t: -t[0])
        lines = []
        if worked and good:
            lines.append("\n\nPaths that WORKED before in this program (the user finished them; reuse if they fit):")
            good.sort(key=lambda c: (not c[1].get("taught"), -c[0]))   # taught paths first
            for _, i in good[:3]:
                path = " > ".join(f"{s['label']} [{s['target']}]" for s in i["steps"])
                who = " (SHOWN BY THE USER - follow it exactly)" if i.get("taught") else ""
                lines.append(f'- "{i["task"]}"{who}: {path}')
        if bad:
            lines.append("\n\nSteps that did NOT work before for similar goals (user pressed WRONG) - don't suggest them again:")
            for _, i in bad[:6]:
                st = i["steps"][0]
                lines.append(f'- "{i["task"]}": {st["label"]} [{st["target"]}]' + (f' ({i["note"]})' if i.get("note") else ""))
        return "\n".join(lines)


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
        self.checker = make_brain(checker=True) if (self.brain and CHECK_CLICKS) else None
        self.expert = make_brain(expert=True) if self.brain else None
        self.check_seq = 0             # newest after-click check (older ones give way)
        self.events = []               # recent happenings, sent to Claude as its memory
        self.lock = threading.Lock()
        self.finder = Finder()
        self.memory = Memory()
        self.plan = []                 # the whole task from Claude (step dicts)
        self.plan_gen = 0              # bumps when a plan is replaced / cleared
        self.streaming = False         # Claude is still writing the plan
        self.shot_valid = False        # Claude's coordinates still match the screen
        self.cur = None                # index of the step shown now
        self.armed = False             # its circle is up: clicks count
        self.token = 0                 # bumps on every new step shown
        self.prefound = {}             # step index -> position found ahead of time
        self.replan = None             # threading.Event while a background re-plan runs
        self.wait_enter = False        # a Type step was clicked: move on when you press Enter
        self.ignore_clicks_until = 0
        self.task, self.task_app = "", ""
        self.offer = ""                # next task Claude suggested when this one finished
        self.tutorial = "--tutorial" in sys.argv   # F1: explain + click for you
        self.pending_q = ""            # a question Claude asked you; your next words answer it
        self.greyed = {}               # target -> times found greyed out (this task)
        self.teach = None              # 'remember ...': recording your own clicks as a path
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

    # ---- memory: what Claude is reminded of in every message ----
    def _note(self, text):
        self.events.append(f"[{time.strftime('%H:%M:%S')}] {text}")
        self.events = self.events[-16:]

    def _context(self, plan=None):
        plan = self.plan if plan is None else plan
        lines = ["CONTEXT (kept by the app - this is your memory of the session):",
                 f"- User's current goal: {self.task or '(none yet)'}"]
        if plan:
            lines.append("- Current plan:")
            for k, p in enumerate(plan):
                mark = "done" if p.get("done") else ("SHOWN NOW" if k == self.cur else "todo")
                lines.append(f"    {k + 1}. [{mark}] {p['label']}" + (f"  (target: {p['target']})" if p.get("target") else ""))
        if self.events:
            lines.append("- Recent events (oldest first):")
            lines += [f"    {e}" for e in self.events]
        return "\n".join(lines) + "\n\n"

    def _stop_steps(self):
        with self.lock:
            self.plan_gen += 1
            self.token += 1
            self.cur, self.armed, self.wait_enter = None, False, False
            self.prefound = {}

    # ---- turning Claude's steps into plan entries ----
    def _mk_step(self, st, scale, elems, mon):
        xy = None
        if st.get("visible", True) and (st.get("x") or st.get("y")):
            xy = (round(st["x"] / scale), round(st["y"] / scale))
        s = {"label": st.get("label", ""), "target": st.get("target", ""), "kind": st.get("kind", "other"),
             "changes_screen": bool(st.get("changes_screen", True)), "xy": xy, "x": 0, "y": 0, "done": False,
             "why": (st.get("why") or "").strip()}
        if _verb(s["label"]) == "type":
            lab = s["label"][4:].strip()
            quoted = len(lab) >= 2 and lab[0] in "\"'“" and lab[-1] in "\"'”"
            s["text"] = (st.get("text") or "").strip() or (_type_text(s["label"]) if quoted else "")
        if xy:                                   # put Claude's guess exactly on the real button
            real = Finder.find(elems, s["target"], s["kind"], mon, near=xy, max_dist=120)
            if real:
                s["xy"] = real
        return s

    def _locate(self, i, elems=None):
        """Position of plan[i] on screen now, or None."""
        s = self.plan[i]
        if s["xy"] and (self.shot_valid or not _norm(s["target"])):
            return s["xy"]                       # no text to search for (e.g. a point in the model view)
        if elems is None:
            elems = self.finder.snapshot()
        return Finder.find(elems, s["target"], s["kind"], self.mon)

    def _counter(self, i):
        total = len(self.plan)
        more = "+" if self.streaming else ""
        text = ("Tutorial  ·  " if self.tutorial else "") + f"Step {i + 1} of {total}{more}"
        if i + 1 < total:
            text += "  ·  next: " + self.plan[i + 1]["label"]
        return text

    # ---- showing one step: glide while speaking, circle when done speaking ----
    def _present(self, i, pos, intro=None, spoken=False):
        with self.lock:
            self.token += 1
            token, gen = self.token, self.plan_gen
            self.cur, self.armed, self.wait_enter = i, False, False
            s = self.plan[i]
            s["x"], s["y"] = pos
        text = intro or self._line(s)
        seconds = 0.3                            # quick glide; you can click right away
        mon = self.mon
        start = self.overlay.tip
        if start is None:
            cx, cy = cursor_pos()
            start = (cx - mon["left"], cy - mon["top"])
        cur = {"x": pos[0], "y": pos[1], "label": s["label"], "color": Overlay.STEP_COLORS[i % 3]}
        counter = self._counter(i)
        with self.lock:
            if token == self.token:
                self.armed = True                # your click counts at once, even while it talks
        self.on_ui(lambda: (self.overlay.present(mon, cur, None, counter, start, seconds),
                            self.overlay.arm()))
        if spoken:                               # already talking (started as soon as Claude wrote it)
            threading.Thread(target=lambda: (self.speaker.idle.wait(30), self._arm(token)), daemon=True).start()
        else:
            self.speaker.say(text, on_done=lambda: self._arm(token))
        threading.Thread(target=self._look_ahead, args=(i, token, gen), daemon=True).start()
        threading.Thread(target=self._check_enabled, args=(i, token, pos), daemon=True).start()

    def _is_greyed(self, s, pos):
        """True only if Windows says the step's control is disabled (False if clickable / unknown)."""
        elems = self.finder.snapshot()
        info = {}
        if _norm(s["target"]) and Finder.find(elems, s["target"], s["kind"], self.mon,
                                              near=pos, max_dist=60, info=info):
            return info["off"]
        got = self.finder.enabled_at(pos[0] + self.mon["left"], pos[1] + self.mon["top"])
        return got is False

    def _check_enabled(self, i, token, pos):
        """Right after a circle appears: is that control greyed out? Then nothing would happen on
        click, so say so and ask Claude what has to be done first."""
        time.sleep(0.35)                          # the app may still be enabling it after your last click
        s = self.plan[i] if i < len(self.plan) else None
        if s is None or token != self.token or not self._is_greyed(s, pos):
            return
        time.sleep(0.6)                           # check again before saying anything
        if token != self.token or not self._is_greyed(s, pos):
            return
        key = _norm(s["target"]) or f"{pos}"
        tries = self.greyed.get(key, 0) + 1      # per task, so a re-plan can't loop on it
        self.greyed[key] = tries
        log(f'   ("{s["target"]}" is GREYED OUT - it can\'t be clicked yet)')
        self._note(f'step {i + 1} "{s["label"]}": "{s["target"]}" is greyed out (disabled)')
        with self.lock:
            if token != self.token:
                return
            self.armed = False                    # a click there would do nothing
        name = s["target"] or "That button"
        if tries > 1 or not self.brain:
            self.speaker.stop()
            self.on_ui(lambda: self.overlay.set_status(
                f"{name} is greyed out.\nDo what enables it, then press F7.", thinking=False))
            return self.speaker.say(f"{name} is still greyed out. Do what enables it, then press F7.")
        self.speaker.stop()
        self.on_ui(lambda: self.overlay.set_status(f"{name} is greyed out - finding what enables it...",
                                                   thinking=True))
        self.speaker.say(f"{name} is greyed out. Let me see what's needed first.")
        q = (f'Step "{s["label"]}" can\'t be done: "{s["target"]}" is GREYED OUT (disabled) on the screen now. '
             f'Look at the new screenshot: what has to be done first to enable it (select something, switch '
             f'mode, close a dialog, fill a field...)? Plan from there to the end of the task, '
             f'without clicking anything that is greyed out.')

        def later():
            for _ in range(100):                  # wait until the current answer is finished
                if not self.busy:
                    break
                time.sleep(0.1)
            if token == self.token:
                self.ask(q, keep_task=True)
        threading.Thread(target=later, daemon=True).start()

    def _line(self, s):
        """What is said for a step: just the label; in tutorial mode also why."""
        if self.tutorial and s.get("why"):
            return f"{s['label'].rstrip('.')}. {s['why']}"
        return s["label"]

    def _arm(self, token):
        with self.lock:
            if token != self.token:
                return
            self.armed = True
        self.on_ui(self.overlay.arm)
        if self.tutorial:                        # show the circle a moment, then do it for them
            threading.Timer(0.5, lambda: self.do_step() if token == self.token else None).start()

    def toggle_tutorial(self):
        self.tutorial = not self.tutorial
        log(f"  (tutorial mode {'ON: I explain and click for you' if self.tutorial else 'off'})")
        self.speaker.say("Tutorial mode on. I'll explain each step and do the clicking." if self.tutorial
                         else "Tutorial mode off. You click.")
        with self.lock:
            go = self.tutorial and self.armed and self.cur is not None
            token = self.token
        if go:
            threading.Timer(2.5, lambda: self.do_step() if token == self.token else None).start()

    def _look_ahead(self, i, token, gen):
        """While the step is spoken: make the next voice lines, find the next step on screen,
        and if it won't be there, ask Claude for a fixed plan before you even click."""
        nxt = [self._line(p) for p in self.plan[i + 1:i + 3]]
        self.speaker.prepare(*nxt)
        if i + 1 >= len(self.plan) or self.plan[i]["changes_screen"]:
            return                               # the next step only appears after this click
        pos = self._locate(i + 1)
        if token != self.token:
            return
        if pos:
            self.prefound[i + 1] = pos
            faded = {"x": pos[0], "y": pos[1], "label": self.plan[i + 1]["label"]}
            self.on_ui(lambda: self.overlay.set_next(faded) if token == self.token else None)
            return
        if gen == self.plan_gen and self.replan is None and self.brain and not self.streaming:
            self._replan_in_background(i, gen)

    def _replan_in_background(self, i, gen):
        s, n = self.plan[i], self.plan[i + 1]
        done = threading.Event()
        self.replan = done
        log(f"   (\"{n['target']}\" isn't on screen - re-planning in the background)")

        def run():
            try:
                png, scale, size = capture(self.mon)
                elems = self.finder.snapshot()
                q = (f"Step \"{s['label']}\" is being shown to me now. The step after it, \"{n['label']}\", "
                     f"can't be found on the current screen (\"{n['target']}\" isn't there). Look at this "
                     f"screenshot and return the plan from \"{s['label']}\" (as step 1) to the end of the task.")
                data = self.brain.ask(self._context() + elements_text(elems, self.mon, scale) + q, png, size)
                steps = data.get("steps") or []
                if gen != self.plan_gen or not steps:
                    return
                new = [self._mk_step(st, scale, elems, self.mon) for st in steps[:12]]
                with self.lock:
                    new[0].update(done=self.plan[i]["done"], x=self.plan[i]["x"], y=self.plan[i]["y"])
                    self.plan[i:] = new
                    self.prefound = {}
                    self.shot_valid = True
                log("   (new plan from here: " + "; ".join(p["label"] for p in new[1:]) + ")")
                self.speaker.prepare(*[self._line(p) for p in new[1:3]])
            except Exception as e:
                log(f"  (background re-plan failed: {e!r})")
            finally:
                self.replan = None
                done.set()

        threading.Thread(target=run, daemon=True).start()

    # ---- your click on the circle ----
    def on_click(self, x, y, button, pressed):
        if pressed and self.teach is not None:
            right = "right" in str(button).lower()
            threading.Thread(target=self._record_click, args=(x, y, right, time.time()), daemon=True).start()
            return
        if not pressed or time.time() < self.ignore_clicks_until:
            return
        with self.lock:
            if self.cur is None or not self.armed:
                return                           # no circle up yet: clicks don't count
            s = self.plan[self.cur]
            mx, my = x - self.mon["left"], y - self.mon["top"]
            if (s["x"] - mx) ** 2 + (s["y"] - my) ** 2 > CLICK_RADIUS ** 2:
                return                           # not there: ignore
            self._accept(self.cur, typed=False)

    # ---- 'remember': you show the path, it is saved as verified ----
    def start_teach(self, task):
        task = task.strip(" .:-")
        if not task:
            return log("  (say what you're about to show, e.g. 'remember how to create a level')")
        self.speaker.stop()
        self._stop_steps()
        self.pending_q = ""
        self.teach = {"task": task, "app": "", "steps": [], "last": None}
        self._note(f"user started teaching: {task}")
        log(f"  ● Recording your clicks for: {task}   (type or say 'stop' when finished)")
        mon = current_monitor()
        self.on_ui(lambda: self.overlay.status_only(
            mon, f"● Recording your clicks for:\n{task}\n(say or type 'stop' when finished)"))
        self.speaker.say("Okay, show me. Say stop when you're done.")

    def _record_click(self, x, y, right, t):
        try:
            got = self.finder.element_at(x, y)
        except Exception as e:
            return log(f"  (couldn't read that click: {e!r})")
        teach = self.teach
        if teach is None or not got:
            return
        name, ct, proc = got
        if proc.lower() in CONSOLES:
            return                                  # clicks in this window / terminals don't count
        if not name:
            return log("  (that click had no readable name - skipped; try clicking the text of the item)")
        kind = UIA_KINDS_BACK.get(ct, "other")
        with self.lock:
            last = teach["last"]
            teach["last"] = (name, t)
            if last and last[0] == name and t - last[1] < 0.45 and teach["steps"]:
                teach["steps"][-1]["label"] = f"Double-click {name}"
                return log(f"   ● (double-click) {name}")
            if not teach["app"]:
                teach["app"] = proc
            teach["steps"].append({"label": f"{'Right-click' if right else 'Click'} {name}",
                                   "target": name, "kind": kind})
            n = len(teach["steps"])
        log(f"   ● {n}. {'Right-click' if right else 'Click'} {name}   ({kind}, {proc})")
        mon = current_monitor()
        self.on_ui(lambda: self.overlay.status_only(
            mon, f"● Recording: {teach['task']}\n{n} step{'s' if n > 1 else ''} - last: {name}"))

    def stop_teach(self):
        teach, self.teach = self.teach, None
        if not teach:
            return
        steps = teach["steps"]
        if not steps:
            log("  (stopped - no clicks recorded)")
            self.on_ui(self.overlay.hide)
            return self.speaker.say("Stopped. I didn't record any clicks.")
        self.memory.save(teach["app"], teach["task"], steps, taught=True)
        self._note(f"user taught '{teach['task']}' in {teach['app']}: " + " > ".join(s["target"] for s in steps))
        log(f"  ✓ Saved {len(steps)} steps for '{teach['task']}' ({teach['app']}) - I'll use them next time.")
        mon = current_monitor()
        self.on_ui(lambda: self.overlay.status_only(mon, f"✓ Saved {len(steps)} steps"))
        self.speaker.say(f"Got it. Saved {len(steps)} steps.",
                         on_done=lambda: threading.Timer(2, lambda: self.on_ui(self.overlay.hide)).start())

    def _command(self, text):
        """'remember ...' / 'stop' - True if the words were a command, not a question."""
        low = text.lower().strip(" .!?")
        if self.teach is not None:
            if low in ("stop", "done", "finished", "stop recording", "that's it", "thats it", "i'm done", "im done"):
                self.stop_teach()
                return True
            return False
        if low.startswith("remember"):
            import re
            task = re.sub(r"^remember\s+(this\s*[:,-]?\s*)?(how\s+to\s+)?", "", text.strip(), flags=re.I)
            self.start_teach(task)
            return True
        return False

    def _accept(self, i, typed):
        """Called with the lock held: step i is done."""
        s = self.plan[i]
        s["done"], self.armed = True, False
        self.token += 1
        self.speaker.stop()                      # you clicked: stop talking, move on
        self.speaker.tick()
        self._note(f"user clicked step {i + 1}: {s['label']}")
        if self.checker and _verb(s["label"]) != "type":
            threading.Thread(target=self._check_after_click, args=(i, self.plan_gen, time.time()),
                             daemon=True).start()
        self.on_ui(self.overlay.accepted)
        if s["changes_screen"]:
            self.shot_valid = False
            self.prefound = {}
        if _verb(s["label"]) == "type" and not typed:
            self.wait_enter = True               # let them type; Enter moves on
            self.on_ui(lambda: self.overlay.set_status("Type it, then press Enter"))
            return
        threading.Thread(target=self._advance, args=(i, self.plan_gen), daemon=True).start()

    # ---- after each click: screenshot now + 1 s later, a second Claude checks it in the background ----
    def _check_after_click(self, i, gen, t_click):
        self.check_seq += 1
        seq, mon = self.check_seq, self.mon
        try:
            before = grab(mon)                   # the screen as you clicked
            time.sleep(max(0.0, t_click + CHECK_DELAY - time.time()))
            if gen != self.plan_gen or seq != self.check_seq:
                return                           # plan replaced, or you already clicked again
            after = grab(mon)                    # 1 s later
            png1 = encode(before)[0]
            png2, scale, size = encode(after)
            elems = self.finder.snapshot()
            s = self.plan[i]
            q = (self._context() + elements_text(elems, mon, scale) +
                 f"I just clicked step {i + 1}: \"{s['label']}\" (target: \"{s['target']}\"). "
                 f"Image 1 = screen when I clicked, image 2 = {CHECK_DELAY:g} s later. "
                 "Did it work, and can the rest of the plan still work from image 2?")
            t0 = time.time()
            data = self.checker.ask(q, [png1, png2], size)
            dt = time.time() - t0
            if data.get("_err") or "ok" not in data:
                log(f"   (after-click check didn't work: {data.get('say', '')})")
                return
            if data.get("ok"):
                log(f"   (checked \"{s['label']}\": fine, {dt:.1f}s)")
                return
            say = (data.get("say") or "").strip()
            log(f"   (after-click check, {dt:.1f}s: PROBLEM - {say})")
            self._note(f"after-click check found a problem after step {i + 1}: {say}")
            with self.lock:
                stale = gen != self.plan_gen or self.busy or (self.cur is not None and self.cur > i + 1)
            if stale:
                return                           # you moved on fine, or asked something new
            self._apply_fix(i, say, data.get("steps") or [], scale, elems, mon)
        except Exception as e:
            log(f"  (after-click check failed: {e!r})")

    def _apply_fix(self, i, say, steps, scale, elems, mon):
        """Replace the rest of the plan after step i with the checker's corrected steps."""
        self._stop_steps()                       # drops the step that was about to show
        self.speaker.stop()
        new = [self._mk_step(st, scale, elems, mon) for st in steps[:12]]
        with self.lock:
            self.plan = self.plan[:i + 1] + new
            self.shot_valid = True
        for k, p in enumerate(new):
            log(f"   {i + 2 + k}. {p['label']}")
        pos = self._locate(i + 1, elems) if new else None
        if pos:
            return self._present(i + 1, pos, intro=say)
        self.on_ui(lambda: self.overlay.status_only(mon, say or "Something went wrong - press F10"))
        self.speaker.say(say)

    def on_enter(self, _event=None):
        with self.lock:
            if not self.wait_enter or self.cur is None:
                return
            self.wait_enter = False
            i = self.cur
        self.on_ui(lambda: self.overlay.set_status(None))
        threading.Thread(target=self._advance, args=(i, self.plan_gen, 0.25), daemon=True).start()

    def _advance(self, i, gen, delay=None):
        s = self.plan[i]
        if delay is None:
            delay = (0.45 if _verb(s["label"]) == "double-click" else 0.3) if s["changes_screen"] else 0.05
        time.sleep(delay)                        # let the menu / dialog open
        j = i + 1
        t0 = time.time()
        while j >= len(self.plan) and self.streaming and gen == self.plan_gen and time.time() - t0 < 30:
            time.sleep(0.1)                      # Claude is still writing the rest of the plan
        if self.replan:
            self.on_ui(lambda: self.overlay.set_status("Thinking...", thinking=True))
            self.replan.wait(30)
            self.on_ui(lambda: self.overlay.set_status(None, thinking=False))
        if gen != self.plan_gen:
            return
        if j >= len(self.plan):
            return self._finish()
        pos = self.prefound.pop(j, None)
        t0 = time.time()
        while pos is None and time.time() - t0 < 1.6:
            if gen != self.plan_gen:
                return
            pos = self._locate(j)
            if pos is None:
                time.sleep(0.12)
        if gen != self.plan_gen:
            return
        if pos:
            log(f"   -> {self.plan[j]['label']}   (on screen {time.time() - t0 + delay:.1f}s after your click)")
            return self._present(j, pos)
        s = self.plan[j]
        log(f"   (couldn't find \"{s['target']}\" myself - asking Claude)")
        rest = "; ".join(p["label"] for p in self.plan[j:])
        self.ask(f"I did the steps so far. The next one is \"{s['label']}\" but \"{s['target']}\" couldn't "
                 f"be found on screen automatically. New screenshot attached. Continue from the current "
                 f"screen. Remaining plan was: {rest}", keep_task=True)

    def _finish(self):
        log("  All steps done.")
        self._note("all steps of the plan were clicked (task looked finished)")
        with self.lock:
            self.cur = None
        self.memory.save(self.task_app, self.task, self.plan)
        offer = self.offer
        say = "Done." + (f" Next, you could {offer[0].lower() + offer[1:]}" if offer else "")
        status = "Done ✓" + (f"   Next idea: {offer}  (F7 = yes)" if offer else "")
        mon = self.mon
        self.on_ui(lambda: self.overlay.status_only(mon, status))
        self.speaker.say(say)
        threading.Timer(12 if offer else 3, lambda: self.on_ui(
            lambda: self.overlay.hide() if self.cur is None and not self.busy else None)).start()

    # ---- F6: do the current step for me ----
    def do_step(self):
        with self.lock:
            if self.cur is None:
                return
            s = self.plan[self.cur]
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
            if not self._type_into_field(s, mouse, Button, Keys):
                return                           # left to the user (wait_enter is set)
        with self.lock:
            if self.cur is not None and self.plan[self.cur] is s and not s["done"]:
                self._accept(self.cur, typed=True)

    def _type_into_field(self, s, mouse, Button, Keys):
        """Type the step's text, but only if a text box has the focus: in a dialog, letters typed
        anywhere else press buttons (e.g. E = Export to Excel). True if it was typed."""
        text = s.get("text", "")
        ok = None
        if text:
            time.sleep(0.2)
            ok = self.finder.focus_editable()
            if not ok:                           # grid cells usually need a double-click to edit
                mouse.click(Button.left, 2)
                time.sleep(0.25)
                ok = self.finder.focus_editable()
        if text and ok:
            from pynput.keyboard import Key
            k = Keys()
            with k.pressed(Key.ctrl):            # replace what's there
                k.press("a")
                k.release("a")
            time.sleep(0.05)
            k.type(text)
            log(f"  (typed: {text})")
            return True
        what = f'"{text}"' if text else "the name / value you want"
        log(f"  (not typing by myself: {'no text box has the focus' if text else 'I was not told what to type'}"
            f" - type {what} yourself, then press Enter)")
        with self.lock:
            if self.cur is None or self.plan[self.cur] is not s or s["done"]:
                return False
            s["done"], self.armed, self.wait_enter = True, False, True
            self.token += 1
        self.on_ui(lambda: self.overlay.set_status(f"Click in the box, type {what}, then press Enter"))
        self.speaker.say(f"Please click in the box and type {text if text else 'the name you want'}, "
                         "then press Enter.")
        return False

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
        self._stop_steps()
        log("\n[listening... release F9 to send]")
        self.on_ui(lambda: self.overlay.status_only(self.mon, "● Listening (release F9 to send)"))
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
                self.on_ui(lambda t=text: self.overlay.set_status("● " + t))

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
        if self._command(text):
            return
        self.ask(text, shown=f"“{text}”")

    def next_step(self):
        if self.offer and self.cur is None:
            offer, self.offer = self.offer, ""
            log(f"You (F7): {offer}")
            return self.ask(offer, shown=f"“{offer}”")
        self.ask("What's next? New screenshot attached.", keep_task=True)

    def wrong(self):
        log("  (you pressed F10: that was wrong)")
        with self.lock:
            k = self.cur if self.cur is not None else max(
                [n for n, p in enumerate(self.plan) if p.get("done")], default=None)
            about = f' about step {k + 1} "{self.plan[k]["label"]}"' if k is not None and k < len(self.plan) else ""
            bad = dict(self.plan[k]) if k is not None and k < len(self.plan) else None
        self._note(f"user pressed F10 = WRONG{about}")
        if bad:
            self.memory.save_failure(self.task_app, self.task, bad)
        self.ask("That was WRONG - it didn't do what I wanted. Look at the new screenshot and "
                 "suggest a different way. Don't repeat the same step.", keep_task=True, expert=True)

    def clear(self):
        self.speaker.stop()
        self._stop_steps()
        self.on_ui(self.overlay.hide)

    def ask(self, question, shown=None, keep_task=False, expert=False):
        if self.busy:
            log("  (still working on the last one)")
            return
        self.busy = True
        threading.Thread(target=self._ask, args=(question, shown, keep_task, expert), daemon=True).start()

    def _ask(self, question, shown=None, keep_task=False, expert=False):
        try:
            if self.pending_q and not keep_task:      # this is the answer to Claude's question
                q, self.pending_q = self.pending_q, ""
                self._note(f"user answered: {question}")
                self.task = f"{self.task} ({question})" if self.task else question
                question, keep_task = f'My answer to your question "{q}": {question}. Now plan the task.', True
            # memory for Claude, built BEFORE the old steps are cleared
            if not keep_task:
                self.greyed = {}
                self.task, self.task_app, self.offer = question, foreground_app(), ""
                self._note(f"user asked (new goal): {question}")
            ctx = self._context(plan=None if keep_task else [])
            self._stop_steps()
            self.speaker.stop()
            mon = current_monitor()
            self.mon = mon
            if not self.overlay.invisible_to_capture:
                self.on_ui(self.overlay.hide, wait=True)   # don't photograph our own pointers
                time.sleep(0.12)
            img = grab(mon)
            png, scale, size = encode(img)
            snap, got = {}, threading.Event()       # read the buttons while Claude thinks
            threading.Thread(target=lambda: (snap.update(e=self.finder.snapshot()), got.set()), daemon=True).start()

            def elems():
                got.wait(4)
                return snap.get("e", [])
            hint = (self.memory.hint(self.task_app, question) if not keep_task
                    else self.memory.hint(self.task_app, self.task, worked=False))
            brain = self.expert if (expert and self.expert) else self.brain
            if brain is self.expert:
                log(f"   (asking {EXPERT_MODEL}, {EXPERT_EFFORT} effort, to think harder)")
            crops = zoom_crops(img, mon, scale, around_cursor=brain is self.expert)   # small icons, sharp
            del img
            status = (shown + "\n" if shown else "") + ("Thinking harder..." if brain is self.expert else "Thinking...")
            self.on_ui(lambda: self.overlay.status_only(mon, status, thinking=True))
            gen = self.plan_gen
            with self.lock:
                self.plan, self.streaming, self.shot_valid = [], True, True
            st = {"n": 0, "started": False, "spoke": False}
            t0 = time.time()

            def take(steps):
                if gen != self.plan_gen:
                    return
                for raw in steps[st["n"]:12]:
                    s = self._mk_step(raw, scale, elems(), mon)
                    with self.lock:
                        self.plan.append(s)
                st["n"] = max(st["n"], min(len(steps), 12))

            def start(say):
                if st["started"] or gen != self.plan_gen or not self.plan:
                    return
                st["started"] = True
                pos = self._locate(0, elems())
                if pos:
                    log(f"   (step 1 ready after {time.time() - t0:.1f}s - showing it while Claude finishes)")
                    threading.Thread(target=self._present, args=(0, pos, say, st["spoke"]), daemon=True).start()
                else:
                    self.on_ui(lambda: self.overlay.set_status(
                        "I can't see step 1 on screen - press F7 to look again", thinking=False))
                    if not st["spoke"]:
                        self.speaker.say(say)

            def speak_now(say):
                """Start talking the moment the sentence is written - don't wait for step 1."""
                if st["spoke"] or gen != self.plan_gen:
                    return
                st["spoke"] = True
                log(f"   (speaking after {time.time() - t0:.1f}s)")
                self.speaker.say(say)

            def on_partial(say, steps):
                if say:
                    speak_now(say)
                take(steps)
                if say and steps:
                    start(say)

            tutor = ("\n(TUTORIAL MODE: I want to learn. Fill \"why\" for every step; I'll watch you do it.)"
                     if self.tutorial else "")
            screen = elements_text(snap.get("e", []) if got.wait(1.5) else [], mon, scale)   # real control names
            looked = {"n": 0}

            def on_tool(name):
                looked["n"] += 1
                log(f"   (looking it up in the online help: {name})")
                if looked["n"] == 1:
                    self.on_ui(lambda: self.overlay.set_status("Checking the program's help...", thinking=True))
                    if not st["spoke"] and self.speaker.idle.is_set():
                        self.speaker.say("Let me check the manual.")

            zoom = (f"\n({len(crops)} ZOOM image(s) follow the screenshot.)" if crops else "")
            data = brain.ask(ctx + screen + "NOW: " + question + hint + tutor + zoom,
                             [png] + crops if crops else png, size, on_partial=on_partial, on_tool=on_tool)
            self._save_doc_note(data.get("doc_note", ""))
            dt = time.time() - t0
            take(data.get("steps", []))
            with self.lock:
                self.streaming = False
            say = data.get("say", "")
            self.offer = (data.get("next_task") or "").strip() or self.offer
            if say:
                self._note(f"Claude said: {say}")
            log(f"Claude ({dt:.1f}s, {data.get('_usage', '')}): {say}")
            for i, s in enumerate(self.plan, 1):
                log(f"   {i}. {s['label']}" + ("" if s["xy"] else "   (found later)"))
            if data.get("_err"):
                log(f"   detail: {data['_err']}")
            if gen != self.plan_gen:
                return
            if self.plan:
                start(say)
            elif data.get("done"):
                if st["spoke"]:
                    self.speaker.idle.wait(15)           # let the sentence finish before "Done"
                self._finish()
            elif data.get("ask_user") and say:
                self.pending_q = say                     # your next words answer it
                log("   (Claude asked you a question - answer with F9 or type it)")
                self.on_ui(lambda: self.overlay.status_only(mon, say + "\n(hold F9 to answer)"))
                if not st["spoke"]:
                    self.speaker.say(say)
            else:
                self.on_ui(lambda: self.overlay.status_only(mon, say) if say else self.overlay.hide())
                hide_later = lambda: threading.Timer(
                    4, lambda: self.on_ui(lambda: self.overlay.hide() if self.cur is None and not self.busy
                                          else None)).start()
                if st["spoke"]:
                    threading.Thread(target=lambda: (self.speaker.idle.wait(30), hide_later()), daemon=True).start()
                else:
                    self.speaker.say(say, on_done=hide_later)
        except Exception as e:
            log(f"  Error: {e!r}")
            self.on_ui(self.overlay.hide)
        finally:
            self.streaming = False
            self.busy = False

    def _save_doc_note(self, note):
        """A fact Claude confirmed in the program's online help -> knowledge/web_notes.md (used every time after)."""
        note = " ".join((note or "").split())
        if len(note) < 12:
            return
        path = os.path.join(HERE, "knowledge", "web_notes.md")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            old = open(path, encoding="utf-8").read() if os.path.exists(path) else \
                "# Looked up automatically in the programs' online help\n\n"
            if note.lower()[:60] in old.lower():
                return
            with open(path, "w", encoding="utf-8") as f:
                f.write(old.rstrip("\n") + f"\n- {note}\n")
            self._note(f"verified from the docs: {note}")
            log(f"   (saved to knowledge/web_notes.md: {note})")
        except OSError as e:
            log(f"  (couldn't save the doc note: {e})")

    def set_ai(self, what, value):
        """`model opus|sonnet|haiku|<full id>` or `effort low|medium|high` - takes effect at once."""
        global CC_MODEL, MODEL, EFFORT
        if what == "effort":
            if value not in ("low", "medium", "high", "xhigh", "max"):
                return log("  (effort must be low, medium or high)")
            EFFORT = value
            if self.brain:
                self.brain.effort = value
        else:
            if isinstance(self.brain, ProBrain):
                CC_MODEL = value
            else:
                MODEL = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5",
                         "haiku": "claude-haiku-5-5"}.get(value, value)
        for b in (self.brain, self.checker):     # restart Claude with the new setting (memory is kept by the app)
            if isinstance(b, ProBrain):
                with b.lock:
                    b._kill(b.proc)
                    b._kill(b.spare)
                    b.proc = b.spare = None
                if b.size:
                    threading.Thread(target=b.prepare, args=(b.size,), daemon=True).start()
        save_prefs()                             # remembered for the next start
        log(f"  (now using model: {CC_MODEL if isinstance(self.brain, ProBrain) else MODEL}, effort: {EFFORT}"
            " - saved for next time)")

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
            words = line.lower().split()
            if len(words) == 2 and words[0] in ("model", "effort"):
                self.set_ai(*words)
                continue
            if line and self._command(line):
                continue
            if line.lower() in ("new", "reset"):
                self.brain.reset()
                self.clear()
                self.events, self.task, self.plan, self.pending_q = [], "", [], ""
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
        keyboard.add_hotkey(KEY_TUTOR, self.toggle_tutorial, suppress=True)   # not the app's own F1 help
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
            for b in (self.checker, self.expert):     # warm them up too, so the first check / F10 is quick
                if hasattr(b, "prepare"):
                    threading.Thread(target=b.prepare, args=(size,), daemon=True).start()
        threading.Thread(target=self.console_loop, daemon=True).start()
        self.root.mainloop()
        self.speaker.stop()
        if hasattr(self.brain, "close"):
            self.brain.close()
        os._exit(0)

    def demo(self):
        """Fake 3-step task near the mouse, so you can try the flow without Claude:
        the pointer glides while it talks, then the circle appears - click it."""
        from pynput import mouse
        mon = current_monitor()
        self.mon = mon
        cx, cy = cursor_pos()
        x, y = cx - mon["left"], cy - mon["top"]
        self.plan = [
            {"label": "Click here first", "xy": (x + 140, y + 60), "changes_screen": False},
            {"label": "Then this one", "xy": (x + 320, y + 170), "changes_screen": False},
            {"label": "And the last one", "xy": (x + 120, y + 260), "changes_screen": True},
        ]
        for s in self.plan:
            s.update(target="", kind="other", x=0, y=0, done=False)
        self.shot_valid = True
        self.offer = "try a real question with F9"
        mouse.Listener(on_click=self.on_click, daemon=True).start()
        log("Demo: wait for the circle, then click it. 3 steps; closes after 40 s.")
        self.speaker.warm_up()
        threading.Thread(target=self._present, args=(0, self.plan[0]["xy"], "This is a demo. Click here first."),
                         daemon=True).start()
        self.root.after(40000, self.root.destroy)
        self.root.mainloop()
        self.speaker.stop()


def _crash_log():
    """Write any crash (Python or native) to crash.log so a silent exit can be explained."""
    path = os.path.join(HERE, "crash.log")
    f = open(path, "a", encoding="utf-8")
    f.write(f"\n==== start {time.strftime('%Y-%m-%d %H:%M:%S')} ====\n")
    f.flush()
    faulthandler.enable(file=f, all_threads=True)

    def hook(kind, tb_text):
        f.write(f"[{time.strftime('%H:%M:%S')}] {kind}\n{tb_text}\n")
        f.flush()
        print(f"\n  ERROR ({kind}) - details saved in crash.log:\n{tb_text}", flush=True)

    sys.excepthook = lambda t, v, tb: hook("main", "".join(traceback.format_exception(t, v, tb)))
    threading.excepthook = lambda a: hook(f"thread {a.thread.name if a.thread else '?'}", "".join(
        traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback)))


if __name__ == "__main__":
    _crash_log()
    if "--demo" in sys.argv:
        App(demo=True).demo()
    else:
        App().run()
