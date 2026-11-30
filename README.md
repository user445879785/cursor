# Screen Guide

Ask Claude out loud (or type) how to do something in Revit, Advance Design, AutoCAD...
It takes ONE screenshot, answers out loud, and draws a red circle + label where you
should click. You click; the circles don't block your mouse.

## One-time setup

**Pro mode (default, uses your Claude Pro/Max subscription, no API key):**
1. Open CMD, type `claude`, press Enter, then type `/login` and sign in with your
   Claude account. Close it with `/exit`.
2. That's it. Screen Guide calls Claude Code in the background (`claude -p`) with only
   a short prompt and the file-reading tool, so each question uses little of your limit.
   Answers take about 5–15 s.

**API mode (optional, faster, pay-per-use):** put an API key from
https://console.anthropic.com in a file `api_key.txt` in this folder (it's in `.gitignore`).
If that file exists, API mode is used. Force a mode with `GUIDE_MODE=pro` or `GUIDE_MODE=api`.

## Use
Double-click `run.bat`.

| Key | What it does |
|---|---|
| **F9** | Start talking. Press **F9** again to send. |
| **F7** | "I did it, what's next?" (new screenshot, same task) |
| **F8** | Clear circles / stop the voice |
| Type in the black window + Enter | Ask by typing instead |
| Empty Enter | Same as F7 |
| `new` | Forget the current task, start a new one |
| `q` | Quit |

Red circle = click this first. Orange = next steps on the same screen.
Circles vanish after 25 s.

`run.bat --demo` draws test circles at your mouse without using the API.

## Settings (environment variables, optional)
- `GUIDE_CC_MODEL` = Pro mode model, e.g. `sonnet` (faster, lighter on limits) or `opus`
- `GUIDE_EFFORT` = `low` (faster) / `medium` (default) / `high` (more careful)
- `GUIDE_WHISPER` = `tiny` / `base` (default) / `small` (better with accents, slower)
- `GUIDE_VOICE` = `0` to turn spoken answers off
- `GUIDE_TTS_VOICE` = Microsoft neural voice name. Default `en-US-AndrewMultilingualNeural`;
  try `en-US-AvaMultilingualNeural`, `en-US-EmmaMultilingualNeural`, `en-GB-RyanNeural`
- `GUIDE_TTS_RATE` = speaking speed, e.g. `+0%`, `+15%` (default `+5%`)

## Voice
- Answers use a natural Microsoft neural voice (needs internet, about 1 s to start).
  If it's unreachable for 8 s, it falls back to the built-in Windows voice.
- It never talks over you: it only answers after you press F9 the second time,
  and pressing F9 (to talk again) or F8 cuts it off instantly.

## Cost
A screenshot is only sent when you press F9/F7 or type, never in the background.
Your token use for each answer is printed in the window. Old screenshots are not
re-sent; only the text of the last 6 exchanges is kept.

## Notes
- The speech model downloads once (~150 MB for `base`) the first time you press F9.
- Works on the monitor your mouse is on.
- Claude can point slightly off in dense ribbons; read the label too.
