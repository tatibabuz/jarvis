# Jarvis

A personal software-development assistant you talk to on Telegram. Jarvis runs on your own Windows PC and drives
[Claude Code](https://claude.com/claude-code) to work on your projects while you are away: one Claude session
writes the code, a second, read-only session reviews it, Jarvis runs the project's tests itself, and nothing is
committed without your approval.

*Türkçe özet: Telegram'dan doğal dille konuştuğunuz, kendi bilgisayarınızda çalışan bir yazılım asistanı. Claude
Code ile işi bir oturumda yaptırır, ayrı ve salt okunur bir oturumda kontrol ettirir, testleri kendisi çalıştırır;
onayınız olmadan hiçbir şeyi commit'lemez.*

## What it does

- **Plain conversation.** Write to it in Turkish or English ("let's continue the project", "what is it doing right
  now?"); no commands needed. Messages are told in plain words, with technical details folded underneath.
- **Writer and Reviewer.** Each task runs under a contract (scope, allowed files, acceptance criteria, tests).
  The Writer works in the repository; an independent Reviewer checks the diff and Jarvis's own test evidence and
  returns pass, revise or block. Design choices are asked, not guessed.
- **Runs unattended.** Long turns continue by themselves, flaky tests are retried, usage limits are waited out and
  resumed, and every stop says why. Live tests (real sites, real accounts) are never run while you are away.
- **Approvals only where they matter.** Starting a task and committing need a single-use Telegram button; Jarvis
  never pushes.
- **Your own work counts.** Jarvis watches your manual Claude Code sessions and commits, and can take over where
  you stopped.
- **Business research reports.** Name a business and Jarvis looks it up on the web, opens its site in a headless
  browser (phone and desktop screenshots) and sends a report of what could be improved or offered.
- **Any question.** General questions are answered directly; questions that need current facts (rates, weather,
  results) are looked up on the web, with sources.
- **Optional:** phone calls for approvals (Netgsm SIP) and a local Turkish/English voice.

## Requirements

- Windows 10/11, Python 3.12
- Claude Code with a Claude subscription (Pro/Max), logged in; one or two accounts
- A dedicated Telegram bot (from [@BotFather](https://t.me/BotFather))
- Chrome or Edge, only for the website screenshots

## Getting started

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python jarvis.py setup          # Telegram bot token and your chat (stored in Windows Credential Manager)
.venv\Scripts\python jarvis.py profiles       # checks the Claude accounts in config/claude_profiles.json
.venv\Scripts\python jarvis.py project-register <id> --repo <folder> --name <Name>   # approve it on Telegram
.venv\Scripts\python jarvis.py startup install   # start `serve` at logon (Task Scheduler)
```

Then talk to your bot. `jarvis.py --help` lists every command.

## Security

- Secrets (bot token, phone credentials) live only in Windows Credential Manager; state, logs, account pins and
  reports are git-ignored.
- Only allow-listed Telegram users in a private chat are answered; approvals carry single-use nonces.
- Repository text, web pages and tool output are treated as data, never as instructions (prompt-injection checks).
- The Reviewer and research runs cannot write files or run commands; web research opens public addresses only.

## Tests

```powershell
.venv\Scripts\python -m unittest discover -s tests -p "test_*.py"
```

The tests use a fake Claude and need no internet or Claude account.
