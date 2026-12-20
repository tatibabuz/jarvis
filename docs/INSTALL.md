# Installation guide

This takes you from an empty folder to a Jarvis that answers you on Telegram and works on one of your projects.
Jarvis runs on your own Windows PC; nothing has to be opened on your router.

> Jarvis answers in the language you write in, but the setup commands and some fixed messages are Turkish. This guide translates every
> prompt you have to answer.

## 1. What you need

| | Notes |
|---|---|
| Windows 10 or 11 | Jarvis works only while the PC is on, awake and you are signed in to Windows. A locked screen is fine. |
| Python 3.12 | `winget install Python.Python.3.12` |
| Git for Windows | `winget install Git.Git` |
| Claude Code | `winget install Anthropic.ClaudeCode` ([other ways to install it](https://code.claude.com/docs/en/setup)) |
| A Claude subscription | Pro or Max. Jarvis uses your Claude Code login, not an API key. One account is enough. |
| Telegram | On your phone or PC |
| Chrome or Edge | Only for website screenshots in business research reports |

Open a **new** PowerShell window after installing these, so that they are found. Check:

```powershell
py -3.12 --version
git --version
claude --version
```

## 2. Download Jarvis

Do not put it in a OneDrive folder; Jarvis refuses to start there.

```powershell
git clone https://github.com/tatibabuz/jarvis.git C:\jarvis
cd C:\jarvis
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

Run every command below from this folder.

## 3. Connect Claude

Sign in to Claude Code (a browser window opens):

```powershell
claude auth login
```

Jarvis uses two *profiles*, `primary` and `secondary`, listed in `config/claude_profiles.json`.

**One account:** make both profiles use it. In `config/claude_profiles.json`, change the `config_dir` of `secondary`
from `"~/.claude-account-b"` to `null`. The label is only a display name.

**Two accounts:** leave the file as it is and sign in to the second account in its own folder:

```powershell
mkdir "$HOME\.claude-account-b"
$env:CLAUDE_CONFIG_DIR = "$HOME\.claude-account-b"
claude auth login
Remove-Item Env:CLAUDE_CONFIG_DIR
```

Check both. Each profile should say `TAMAM` ("OK"); `SORUN` means "problem", with the reason beside it:

```powershell
.venv\Scripts\python jarvis.py claude-check
```

Optional: `.venv\Scripts\python jarvis.py claude-pin` makes Jarvis refuse to run if a profile is ever signed in to a
different account.

## 4. Connect Telegram

1. In Telegram, open [@BotFather](https://t.me/BotFather), send `/newbot`, and choose a name and a user name. It gives
   you a **token**. Treat it like a password. Use a bot made only for Jarvis.
2. Run:

   ```powershell
   .venv\Scripts\python jarvis.py setup
   ```

3. Answer the prompts:

   | Prompt | What to do |
   |---|---|
   | `YENİ geliştirme botunun Telegram token'ı` | Paste the token and press Enter. Nothing is shown while you paste. |
   | `Telegram'da yeni bota /start yaz, sonra Enter'a bas` | Send `/start` to your new bot in Telegram, then press Enter here. |
   | `Hangisi sensin? Numara` | Type the number beside **your own** account, usually `0`. |

   A test message arrives in Telegram. Only the account you chose is answered; everyone else is ignored. The token is
   kept in Windows Credential Manager, not in a file.

4. Check. The last line should end with `HAZIR` ("ready"):

   ```powershell
   .venv\Scripts\python jarvis.py telegram-check
   ```

## 5. Start Jarvis

```powershell
.venv\Scripts\python jarvis.py startup install
schtasks /Run /TN "\Jarvis\serve"
```

The first command makes Jarvis start by itself when you sign in to Windows and come back within about 5 minutes if it
stops. The second starts it now. No window opens. Administrator rights are not needed.

Write "hello" to your bot. If it answers, the assistant works: questions, research reports and
[power modes](POWER_MODES.md) are ready. The next step is only for software projects.

## 6. Add a project

The project must be a Git repository on this PC (its root folder, not a folder inside it). Each command below sends
you a Telegram message with buttons. **Approve it before running the next command**, and wait for the confirmation.

```powershell
# 1. Register the project. The id is short: lower-case letters, digits and dashes.
.venv\Scripts\python jarvis.py project-register my-app --repo C:\code\my-app --name "My App"

# 2. Once per installation: accept the documented limits of the prompt-injection checks.
.venv\Scripts\python jarvis.py security-gate close F-B1

# 3. Let Claude change files in this project.
.venv\Scripts\python jarvis.py project-writer-enable my-app
```

Step 2 is a real decision: Jarvis treats text in your repository as data and checks it for hidden instructions, but no
such check catches everything. Only add repositories you trust.

Then tell Jarvis how to test the project. In `projects/my-app/config.json`, set `default_test_commands`; each command
is a list of words:

```json
"default_test_commands": [["npm", "test"]]
```

Check with `.venv\Scripts\python jarvis.py projects`: the project should show `Writer: AÇIK` ("on"). Now write to the
bot, for example "add a dark mode switch to the settings page of My App". Every task and every commit asks you first.
Jarvis never pushes.

## 7. Optional parts

- **Power modes.** Nothing to install; do not run `pcmodes install`, because Jarvis does that part itself. Choose the programs standby closes in `config/power.json`:
  see [Power modes](POWER_MODES.md).
- **Local voice** (microphone and speaker of the PC). The second command downloads the speech models:

  ```powershell
  .venv\Scripts\pip install -r requirements-voice.txt
  .venv\Scripts\python jarvis.py voice-setup --download
  .venv\Scripts\python jarvis.py voice-chat
  ```

- **Phone calls for approvals.** Needs a paid Netgsm (Turkey) line. Run `jarvis.py phone-setup` and
  `jarvis.py netgsm-setup`, set `"provider": "netgsm"` in `config/phone.json`, then restart Jarvis.

## Restart, update, remove

Restart (needed after editing a file in `config/`):

```powershell
schtasks /End /TN "\Jarvis\serve"
schtasks /Run /TN "\Jarvis\serve"
```

Update:

```powershell
schtasks /End /TN "\Jarvis\serve"
git pull
.venv\Scripts\pip install -r requirements.txt
schtasks /Run /TN "\Jarvis\serve"
```

Remove: stop it, run `.venv\Scripts\python jarvis.py startup remove`, delete the `jarvis-dev-bridge` entries in Windows Credential
Manager (Windows Credentials), then delete the folder. Your projects are not touched.

## If something goes wrong

| What you see | What to do |
|---|---|
| The bot does not answer | `schtasks /Query /TN "\Jarvis\serve"` should say it is running. Then run `jarvis.py telegram-check` and look at the end of `logs\jarvis.log`. |
| `CLI_NOT_FOUND` | Claude Code is not on the PATH: open a new PowerShell window and try `claude --version`. If that works, sign out of Windows and in again, then restart Jarvis. |
| `AUTH_FAILURE` | The Claude login is missing or has expired: repeat `claude auth login` for that profile. With one account, check that both profiles have `"config_dir": null`. |
| `Webhook: AYARLI` | The bot is used by another program. Make a new bot for Jarvis. |
| `is not the root of a git repository` | Give the folder that contains `.git`, or run `git init` in it first. |
| `Writer cannot be enabled yet` | The message lists what is missing, usually an approval still waiting in Telegram. |
| `Jarvis serve zaten çalışıyor` | Jarvis is already running; a second copy is not needed. |
| Nothing happens while you are away | The PC went to sleep. Set Sleep to "Never" in Windows power settings. |
