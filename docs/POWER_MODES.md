# Power modes: standby and focus

[Türkçe](POWER_MODES.tr.md)

Tell Jarvis on Telegram, in your own words, to make your PC quiet while you are away or to give it to what you are
working on.

| You might say | Jarvis |
|---|---|
| "I'm heading out, keep the PC quiet" | **Standby:** closes the listed programs, switches to the power saver plan, turns the display off. The PC stays on and reachable. |
| "focus on what I'm working on" | **Focus:** keeps **all** the programs you are working with, closes every other application, gives yours priority and switches to the high performance plan. It tells you what it kept and why. |
| "only Chrome, close everything else, Claude too" | Keeps exactly what you named. |
| "close Discord, keep the rest of what I use" | Your word comes before what Jarvis observed. |
| "I'm back" / "put everything back" | Restores your power plan and reopens what it closed. |
| "close Docker too" | Asks that one program to close. |
| "which mode are we in?" | Tells you the mode and the running programs. |

There are no command words. (The examples are only examples.) Claude reads the sentence; if it is unclear what you want, Jarvis asks.

## It remembers what you tell it

| You might say | Jarvis |
|---|---|
| "never close Discord again" / "you should not have closed that" | Keeps it open in every mode from now on. If it has just closed it, it opens it again. |
| "always close Epic" | Closes it in both modes even if you used it lately, but not while it is in front or in a call. |
| "forget what I said about Discord" | Judges by use again. |
| "save this as site work" | Remembers the programs in use as a layout. |
| "I'm switching to site work" | Opens what is missing from that layout and focuses on it. Programs that are working or in a call stay open. |
| "delete the site work layout" | Forgets it. |

What you say now comes first, then your rules, then what Jarvis observed.

## It makes suggestions, but only suggestions

- When memory has been at least 85% full for 3 minutes, Jarvis may name programs you have not used for an hour and ask
  whether to close them. At most once every 6 hours, only while you are at the PC.
- When you reopen a program twice after focus closed it, Jarvis asks whether to always keep it open.

Answer in your own words. Nothing closes before you say yes. "Stop suggesting that" turns the first one off.

After closing programs Jarvis also tells you how much memory became free.

## How it knows what you are working with

Jarvis watches quietly while it runs. A program counts as in use when at least one of these is true:

| Reason | How it is recognised |
|---|---|
| in front | its window is the one in front |
| you were using it | at least 1 minute in front during the last 30 minutes you were active |
| working in the background | it, or a program it started, is busy with the processor or moving data; or a Claude Code session is busy |
| in a call | it is using the microphone or camera |
| playing sound | it has been audible for at least 20 seconds lately (focus only; a notification sound does not count) |

So a program that has to keep running under other windows stays open. Standby also leaves programs that are working or
in a call alone, and then keeps your power plan so the work is not slowed down. Jarvis needs about 5 minutes of
observation; before that it asks which programs you are working with.

**Privacy:** only program names and seconds are kept, for two hours, in Jarvis's database on your PC. The names go to
Claude with your message so that it can understand you. Window titles, pages, files and keystrokes are never read, and sound is
never recorded: Jarvis only sees that a program is audible. Your rules and layouts stay until you delete them.

## Requirements

- Windows 10 or 11, and a working Jarvis (`python jarvis.py serve`) with Telegram set up: see the [README](../README.md).
- Nothing else to install. No administrator rights.

## Choose the programs

Focus decides by what you use, so there is nothing to choose. For standby, edit `config/power.json`, then restart Jarvis:

```json
{"name": "Discord", "exe": ["discord.exe"], "policy": "close", "tray": true}
```

- `exe`: the program's file names as Task Manager shows them, in lower case; the first one is used to reopen it.
- `policy`: `close` = standby closes it and reopens it afterwards; `focus` = standby leaves it open, only focus closes it.
- `tray`: set it when the X button only hides the program next to the clock.
- `tray_args`: arguments that start such a program in the tray; used when it had no window before.
- `reopen_args`: optional arguments for reopening, e.g. `--restore-last-session` for Chrome.

## What it will not do

- **It never forces a program to close.** One that asks about unsaved work stays open and is reported. A tray program
  that ignores the request stays in the background.
- **It never closes** Jarvis itself, parts of Windows or a terminal window (closing one cuts off what runs in it without
  asking), whatever the configuration says. Focus also leaves Telegram open: you talk to Jarvis there.
- It does not sleep, shut down or restart the PC. If it cannot keep the PC awake, it leaves the power plan alone.
- If your message could only be read more than 10 minutes later, it closes nothing and asks again.

## Limits

- A browser is kept or closed as a whole, not tab by tab.
- A program that only waits (a chat you expect a message in) may look unused. Name it, or make it a rule.
- A layout opens programs, not the documents or pages that were open in them.
- While focus keeps the Claude app closed, you cannot reach it from your phone, and work running in it stops. Jarvis
  uses Claude Code separately, so it still understands you.
- Understanding needs Claude. At a usage limit or without internet your message waits, "I'm back" included.
- Private browser windows and half-filled forms do not come back.
- Closing programs mostly frees memory. How much electricity is saved depends on the PC; measure it at the socket.

Code: the package [pcmodes](https://github.com/tatibabuz/pc-power-modes), connected in `core/pc.py`, and `core/chat.py` (intent
`power_mode`). Tests: `python -m unittest tests.test_pc`; the modes themselves are tested in pcmodes.
