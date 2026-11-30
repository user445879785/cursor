# Screen Guide

Ask Claude out loud (or type) how to do something in Revit, Advance Design, AutoCAD...
Claude looks at ONE screenshot and plans the whole task at once. A colored pointer with a
name tag shows where to click. When you click it, the next step appears right away:
the app finds the next button or menu item on screen by itself (Windows UI Automation),
without asking Claude again. Claude is only asked again if a step can't be found, or
when you ask something new.

## One-time setup

**Pro mode (default, uses your Claude Pro/Max subscription, no API key):**
1. Open CMD, type `claude`, press Enter, then type `/login` and sign in with your
   Claude account. Close it with `/exit`.
2. Download the local voice (two files, ~120 MB) into a `voices` folder here:
   ```
   mkdir voices
   curl -L -o voices/kokoro-v1.0.int8.onnx https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.int8.onnx
   curl -L -o voices/voices-v1.0.bin https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin
   ```
3. That's it. One Claude Code process stays running in the background and gets each
   screenshot directly, so answers take about 2–3 s. It's restarted every 8 answers
   (or when you type `new`) so old screenshots don't use up your limit.

**API mode (optional, faster, pay-per-use):** put an API key from
https://console.anthropic.com in a file `api_key.txt` in this folder (it's in `.gitignore`).
If that file exists, API mode is used. Force a mode with `GUIDE_MODE=pro` or `GUIDE_MODE=api`.

## Use
Double-click `run.bat`.

| Key | What it does |
|---|---|
| **Hold F9** | Talk while holding it (your words appear live on screen); release to send. |
| *(click the pointer)* | Ticks the step green and shows the next one at once (~1 s, no thinking). |
| **F6** | Do the current step for me (it clicks / double-clicks / right-clicks / types in your place). |
| **F10** | Wrong! Look again and try something else. |
| **F7** | "What's next?" by hand (rarely needed now) |
| **F8** | Clear circles / stop the voice |
| Type in the black window + Enter | Ask by typing instead |
| `new` | Forget the current task, start a new one |
| `q` | Quit |

Pointers are numbered 1, 2, 3 (max 3, only when they're all on screen at once):
pink = do this now, then blue, then purple; green ✓ = done. The current pointer glides
over from your mouse. The whole plan is listed bottom-right and ticks off as you go.
For a "Type ..." step, click the field, type, and press Enter to move on.

`run.bat --demo` draws two test circles near your mouse: click them to see them tick off.

## Software notes
Files in `knowledge/` are given to Claude with every question (verified procedures, so it
doesn't guess). `knowledge/advance_design.md` covers levels/systems, elements, loads and
analysis. Add your own notes there; plain text is fine.

## Settings (environment variables, optional)
- `GUIDE_CC_MODEL` = Pro mode model: `sonnet` (default, fastest) or `opus`
  (if a model isn't allowed on your login it switches to opus by itself)
- `GUIDE_EFFORT` = `medium` (default) / `low` (faster) / `high` (slower, more careful)
- `GUIDE_OWN_LOGIN` = `1` (default): use your own Claude sign-in from `/login`, even if
  Claude Code's settings point to another API address (faster, on your subscription).
  `0` = use whatever Claude Code's settings say.
- `GUIDE_WHISPER` = `tiny` / `base` (default) / `small` (better with accents, slower)
- `GUIDE_VOICE` = `0` to turn spoken answers off
- `GUIDE_KOKORO_VOICE` = local voice: `am_michael` (default), `am_adam`, `af_heart`, `bm_george`...
- `GUIDE_KOKORO_SPEED` = local voice speed (default `1.05`)
- `GUIDE_TTS_VOICE` = online voice (only used if the local voice files are missing). Default `en-US-AndrewMultilingualNeural`;
  try `en-US-AvaMultilingualNeural`, `en-US-EmmaMultilingualNeural`, `en-GB-RyanNeural`
- `GUIDE_TTS_RATE` = speaking speed, e.g. `+0%`, `+15%` (default `+5%`)

## Voice
- Answers use Kokoro, a natural neural voice that runs on your PC (offline, no server
  waits). It speaks phrase by phrase, so the first words come in about 1 s.
- If the voice files are missing it uses the Microsoft online neural voice instead.
  There is never a robotic fallback.
- Always English. It never talks over you: it only answers after you release F9,
  and pressing F9 (to talk again) or F8 cuts it off instantly.

## Cost
A screenshot is only sent when you press F9/F7 or type, never in the background.
Your token use for each answer is printed in the window. Old screenshots are not
re-sent; only the text of the last 6 exchanges is kept.

## Notes
- The speech model downloads once (~150 MB for `base`) the first time you press F9.
- Works on the monitor your mouse is on.
- Claude can point slightly off in dense ribbons; read the label too.
