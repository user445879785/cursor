"""
Screen Guide - talk to Claude about what's on your screen; it answers out loud
and draws circles + labels where you should click. You do the clicking.

Hotkeys (global, work while any app is focused):
  F9   press = start listening, press again = send (screenshot + your question)
  F7   "I did it, what's next?"  (new screenshot, same task)
  F8   clear the circles / stop talking
In this CMD window you can also TYPE a question and press Enter.
Empty Enter = same as F7. Type  q  to quit.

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
CC_MODEL = os.environ.get("GUIDE_CC_MODEL", "")            # Pro mode model alias, e.g. sonnet / opus; empty = your Claude Code default
MODEL = os.environ.get("GUIDE_MODEL", "claude-opus-5-5")   # API mode model
EFFORT = os.environ.get("GUIDE_EFFORT", "medium")          # low = faster, high = more careful
WHISPER_MODEL = os.environ.get("GUIDE_WHISPER", "base")    # tiny / base / small (small = better accents, slower)
VOICE_OUT = os.environ.get("GUIDE_VOICE", "1") != "0"      # 0 = no spoken answers
TTS_VOICE = os.environ.get("GUIDE_TTS_VOICE", "en-US-AndrewMultilingualNeural")  # or en-US-AvaMultilingualNeural, en-GB-RyanNeural
TTS_RATE = os.environ.get("GUIDE_TTS_RATE", "+5%")
KEY_TALK, KEY_NEXT, KEY_CLEAR = "f9", "f7", "f8"
OVERLAY_SECONDS = 25        # circles disappear after this long
HISTORY_TURNS = 6           # how many earlier Q/A pairs Claude remembers (text only, no old images)

HERE = os.path.dirname(os.path.abspath(__file__))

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
        if self.model is None:
            log(f"  (loading speech model '{WHISPER_MODEL}' - first time downloads it, ~1 min)")
            from faster_whisper import WhisperModel
            self.model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        segments, _ = self.model.transcribe(audio, vad_filter=True)
        return " ".join(s.text.strip() for s in segments).strip()


# --------------------------------------------------------------------------
# Voice out (Windows built-in speech, no install)
# --------------------------------------------------------------------------
class Speaker:
    """Natural Microsoft neural voice (edge-tts, needs internet).
    Falls back to the built-in Windows voice if that fails.
    It only ever speaks AFTER you've sent your question, and pressing F9/F8 cuts it off,
    so it never talks over you."""

    def __init__(self):
        self.proc = None
        self.gen = 0          # bumps on every stop/say so stale audio never plays

    def stop(self):
        self.gen += 1
        try:
            import sounddevice as sd
            sd.stop()
        except Exception:
            pass
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
        self.proc = None

    def say(self, text):
        if not VOICE_OUT or not text:
            return
        self.stop()
        gen = self.gen
        threading.Thread(target=self._neural, args=(text, gen), daemon=True).start()

    def _neural(self, text, gen):
        try:
            import asyncio
            import av
            import edge_tts
            import numpy as np
            import sounddevice as sd

            async def fetch():
                mp3 = bytearray()
                async for chunk in edge_tts.Communicate(text, TTS_VOICE, rate=TTS_RATE).stream():
                    if chunk["type"] == "audio":
                        mp3 += chunk["data"]
                return bytes(mp3)

            mp3 = asyncio.run(asyncio.wait_for(fetch(), 8))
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
                log(f"  (neural voice unavailable: {e.__class__.__name__}; using Windows voice)")
                self._windows(text)

    def warm_up(self):
        """First neural-voice request is slow (connection setup); do it silently at startup."""
        def run():
            try:
                import asyncio
                import edge_tts

                async def f():
                    async for _ in edge_tts.Communicate("ready", TTS_VOICE).stream():
                        pass
                asyncio.run(asyncio.wait_for(f(), 20))
            except Exception:
                pass
        if VOICE_OUT:
            threading.Thread(target=run, daemon=True).start()

    def _windows(self, text):
        ps = ("[Console]::InputEncoding=[Text.Encoding]::UTF8;"
              "Add-Type -AssemblyName System.Speech;"
              "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer;"
              "$s.Rate=1;$s.Speak([Console]::In.ReadToEnd())")
        self.proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-Command", ps],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            self.proc.stdin.write(text.encode("utf-8"))
            self.proc.stdin.close()
        except OSError:
            pass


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
- Give only the steps visible on THIS screen, in order, at most 3. After they act, they will \
send a new screenshot and you continue from there.
- If the thing they need is not visible, point at what reveals it (a tab, menu, scroll bar, \
expand arrow) and say so.
- "label" is a very short instruction shown next to the circle, e.g. "Click Levels" or \
"Double-click 1 - Grid". Max 6 words.
- "say" is spoken aloud: one or two short, natural sentences in the SAME language as the \
user's question text (English question = English answer; ignore the language of the screen or \
any other context). No coordinates, no markdown.
- If you are not sure which element it is, say so honestly and point to the most likely one.
- Never invent buttons that are not on the screen. If the software can't do what they ask, say so.
- If the task is finished, set done=true and steps=[].
- For typing, give the field as a step and put the exact text in the label, e.g. "Type 3.06".
"""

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

    def hide(self):
        if self.anim_job:
            self.root.after_cancel(self.anim_job)
            self.anim_job = None
        self.canvas.delete("all")
        self.win.withdraw()

    def show(self, mon, steps, status=None):
        """steps: list of (x, y, label) in REAL screen pixels relative to the monitor."""
        self.hide()
        self.win.geometry(f"{mon['width']}x{mon['height']}+{mon['left']}+{mon['top']}")
        self.mon, self.steps, self.status = mon, steps, status
        self.win.deiconify()
        self.win.attributes("-topmost", True)
        self._draw()
        if self.hide_job:
            self.root.after_cancel(self.hide_job)
        self.hide_job = self.root.after(OVERLAY_SECONDS * 1000, self.hide)

    def _draw(self):
        c = self.canvas
        c.delete("all")
        W, H = self.mon["width"], self.mon["height"]
        r = 26 + 5 * abs((self.pulse % 10) - 5) / 5        # gentle pulse
        for i, (x, y, label) in enumerate(self.steps, 1):
            first = i == 1
            col = "#ff2d2d" if first else "#ff9a1f"
            c.create_oval(x - r, y - r, x + r, y + r, outline=col, width=5 if first else 3)
            c.create_oval(x - 4, y - 4, x + 4, y + 4, fill=col, outline=col)
            # label box, kept inside the screen
            text = f"{i}. {label}" if len(self.steps) > 1 else label
            tx = x + 40 if x < W - 360 else x - 40
            anchor = "w" if x < W - 360 else "e"
            ty = min(max(y, 20), H - 20)
            t = c.create_text(tx, ty, text=text, anchor=anchor, fill="white",
                              font=("Segoe UI", 13, "bold"))
            x1, y1, x2, y2 = c.bbox(t)
            bg = c.create_rectangle(x1 - 8, y1 - 5, x2 + 8, y2 + 5, fill="#1b1b1b", outline=col, width=2)
            c.tag_lower(bg, t)
        if self.status:
            t = c.create_text(W // 2, H - 70, text=self.status, fill="white", font=("Segoe UI", 12))
            x1, y1, x2, y2 = c.bbox(t)
            bg = c.create_rectangle(x1 - 10, y1 - 6, x2 + 10, y2 + 6, fill="#1b1b1b", outline="#555")
            c.tag_lower(bg, t)
        self.pulse += 1
        self.anim_job = self.root.after(80, self._draw)

    def status_only(self, mon, text):
        self.show(mon, [], status=text)


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------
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

    # ---- actions ----
    def toggle_talk(self):
        if self.busy:
            return
        if not self.recording:
            self.speaker.stop()
            self.mon = current_monitor()
            try:
                self.recorder.start()
            except Exception as e:
                log(f"  Microphone error: {e}")
                return
            self.recording = True
            log("\n[listening... press F9 again to send]")
            self.on_ui(lambda: self.overlay.status_only(self.mon, "Listening... (F9 to send)"))
        else:
            self.recording = False
            self.on_ui(lambda: self.overlay.status_only(self.mon, "Thinking..."))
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
            log("  (didn't catch anything)")
            self.on_ui(self.overlay.hide)
            return
        log(f"You: {text}")
        self.ask(text)

    def next_step(self):
        self.ask("I did that. What's next? (new screenshot attached)")

    def clear(self):
        self.speaker.stop()
        self.on_ui(self.overlay.hide)

    def ask(self, question):
        if self.busy:
            log("  (still working on the last one)")
            return
        threading.Thread(target=self._ask, args=(question,), daemon=True).start()

    def _ask(self, question):
        self.busy = True
        try:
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
            steps = [(round(s["x"] / scale), round(s["y"] / scale), s["label"]) for s in data.get("steps", [])]
            say = data.get("say", "")
            log(f"Claude ({dt:.1f}s, {data.get('_usage', '')}): {say}")
            for i, (_, _, label) in enumerate(steps, 1):
                log(f"   {i}. {label}")
            if data.get("_err"):
                log(f"   detail: {data['_err']}")
            if data.get("done"):
                log("   (task done - type 'new' to start a fresh task)")
            self.on_ui(lambda: self.overlay.show(mon, steps) if steps else self.overlay.hide())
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
                log("  (fresh start - previous task forgotten)")
                continue
            if not line:
                self.next_step()
            else:
                self.ask(line)

    def run(self):
        import keyboard
        keyboard.add_hotkey(KEY_TALK, self.toggle_talk)
        keyboard.add_hotkey(KEY_NEXT, self.next_step)
        keyboard.add_hotkey(KEY_CLEAR, self.clear)
        log(__doc__.split("Run:")[0].strip())
        log(f"\nModel: {MODEL}  effort: {EFFORT}  voice: {'on' if VOICE_OUT else 'off'}\n")
        self.speaker.warm_up()
        threading.Thread(target=self.console_loop, daemon=True).start()
        self.root.mainloop()
        self.speaker.stop()
        os._exit(0)

    def demo(self):
        """Draw fake steps where the mouse is, so you can check the overlay without the API."""
        mon = current_monitor()
        cx, cy = cursor_pos()
        x, y = cx - mon["left"], cy - mon["top"]
        steps = [(x, y, "Click here (demo)"), (x + 160, y + 90, "Then this one")]
        log("Demo: circles at your mouse for 6 s. Try clicking through them.")
        self.overlay.show(mon, steps)
        self.speaker.say("This is a demo. Click through the circles.")
        self.root.after(6000, self.root.destroy)
        self.root.mainloop()
        self.speaker.stop()


if __name__ == "__main__":
    if "--demo" in sys.argv:
        App(demo=True).demo()
    else:
        App().run()
