# Nerveseed 0.1 — research preview (macOS only)

A local process that keeps its own agenda from your Hermes chats and decides when to prepare something or write to
you. It writes only to one Telegram group of its own. Install: [INSTALL.md](INSTALL.md). Safety and limits:
[SECURITY.md](SECURITY.md). License: Apache-2.0.

Supported: **Hermes 0.22.x**. On 0.23.x chat reading was adapted and tested against its database layout only, the
plugin and sending were checked by reading its source (not run), and web search is refused.

## What it does in 0.1
- Reads what **you** write in your Hermes chats (Telegram, CLI, desktop, TUI). Not cron sessions, cron deliveries or
  your replies to them, not other profiles, not group messages your bot only observed, and not the rows Hermes writes
  into a chat under your name (background-task, delegation and webhook reports, its system notes).
- Leaves out what looks private or work-related (word lists, a heuristic): a **message** that matches, every message
  of that chat session in the 30 minutes after it, and, when an answer matches, the messages it answers. A chat whose
  **title or name** matches is left out completely. Memories and an inbox folder are off unless you switch them on.
- Keeps an agenda; makes a reminder when your message asks for one and names a date like 17.12. ("erinnere mich am
  17.12.", "remind me 17.12."). Other dates are left to the model.
- Wakes your configured model through your Hermes (plain completions; **the model has no tool**), prepares short
  results as files, and sends you messages.
- **Read-only tools** for a result it prepares (nothing is changed anywhere):
  - *on by default:* it reads the chat session(s) the task came from, including older messages and the answers, with
    the same filters and with secrets masked;
  - *off by default:* up to two web searches per task. **Search queries leave your machine and go to the search
    provider configured in your Hermes.** How to switch it on: [INSTALL.md](INSTALL.md).
- Adapts when it writes to you, based on what happens after a message (reply, later use, silence), using a small
  local bandit. **Whether this helps a person is open; we are measuring it.**
- Cannot send to anyone else, delete, pay, deploy or change your settings: there is no code path for it. Such a step
  becomes a draft file and a question; a "yes" starts nothing in this version.

## Limits per day
| What | Limit |
|---|---|
| model calls (enforced inside Hermes by the plugin) | 36 calls, 400,000 tokens. There is no limit in money: Hermes 0.22 / 0.23 report no cost to plugins; your provider's own spending limit applies, where it has one |
| web searches, if switched on (enforced by the plugin) | 10 |
| messages | 6; in the first 14 days at most 4 of its own choosing (asked reminders and answers to you not counted) |
| courier hard limit | 10 |
| quiet hours | 01:00–08:00 by default; they only hold messages back |

Waiting reports and notices leave together as one short list (`"digest": false` sends them one by one).

If your Hermes gateway restarts while a result is being prepared, that result can be missing; more limits:
[SECURITY.md](SECURITY.md).

## Not in 0.1
A neural learner (0.1 decides with a small local bandit), Linux and Windows, other agents, opening web pages, tools
for the model, a hosted service, uploads of your data to a Nerveseed service (the code that would build upload frames
ships unused and nothing can send them).
