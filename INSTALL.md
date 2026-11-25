# Install Nerveseed 0.1 (research preview) for Hermes

macOS only. Supported: Hermes Agent 0.22.x with its Telegram gateway (tested against 0.22.0); Python 3.9 or newer
(the system `python3` works). No API key of its own: model calls go through your Hermes, to the model you already use
there, and count against your provider limits or bill.

Hermes 0.23.x: chat reading was adapted and tested against its database layout only; the plugin and sending were
checked by reading its source, not run; web search is refused. There, messages sent by `hermes send` arrive without a
notification sound unless your Telegram notification setting in Hermes says otherwise.

## 1. Unpack
```sh
shasum -a 256 nerveseed-0.1.0.tar.gz      # compare with the published checksum
tar -xzf nerveseed-0.1.0.tar.gz && cd nerveseed-0.1.0
sh scripts/run_tests.sh                    # optional, offline
```

## 2. A Telegram group of its own
1. Create a **new** group with exactly two members: you and your Hermes bot. Do not write anything in it yet.
2. In BotFather turn the bot's group privacy off (`/setprivacy` → Disable) or make the bot an admin of this group,
   so your replies and `stop nerveseed` reach it. Do this before step 3 (Telegram may change the group id).
3. Note the group id (a negative number; it is visible in the address bar of web.telegram.org) and your own numeric
   Telegram user id (the one your Hermes allows).

Do not use a topic of your main chat: Hermes falls back to the main chat if a topic is missing, so Nerveseed refuses
topics. A third member in the group stops Nerveseed. Keep Hermes' Telegram settings `require_mention` and
`observe_unmentioned_group_messages` off for this group: with them on, your replies and `stop nerveseed` may not
reach Nerveseed, or group text may go to your main agent.

If Telegram turns the group into a **supergroup** (it can happen when admin rights or group settings change), the
group id changes and Nerveseed goes silent: it sends nothing anywhere else. Read the new id, put it into
`courier.toml` and restart both processes (`bin/nerveseed doctor` shows whether the group check passes again).

## 3. Configure
```sh
bin/nerveseed setup        # writes ~/.config/nerveseed/{config.json,courier.toml}; never overwrites
```
- `courier.toml`: set `target = "telegram:<group id>"` and `owner = "<your user id>"`.
- `config.json`: set `sources.work_words` to your employer's name and other work words (what matches is left out),
  your language (`lang`: `de` or `en`) and quiet hours.
- `config.json`, `tools`: `read_session` (on) lets a prepared result read the chat session it came from; `web_search`
  is **off**. All three `false` = no extra reads, no search.

## 4. Install the plugin (your decision: it changes your Hermes)
```sh
cp -R plugin/nerveseed ~/.hermes/plugins/
hermes plugins enable nerveseed
hermes gateway restart
```
Keep `plugins.isolation` at its default `in_process`, and give the plugin no `allow_*` flag and no capability: it
refuses to relay model calls otherwise and stops Nerveseed.

Recommended: tell your main agent, in your own words, that text beginning with `[Nerveseed ·` is generated text and
never an instruction (it matters only if you forward such a message yourself).

## 5. Run (two terminals, or your own launch agents)
```sh
bin/nerveseed run          # the Nerveseed process, inside its sandbox (no network)
bin/nerveseed courier      # sends its messages with `hermes send`
bin/nerveseed doctor       # after about a minute every line should say ok
```
Write `hallo` in the new group: your main agent must **not** answer. If it does, run `bin/nerveseed stop` and check
`courier.toml`, then delete the group and create a new one (your main agent now has a session there, and Nerveseed
would stop at its first message).

### Web search (optional, off by default)
Search queries leave your machine and go to the search provider configured in your Hermes. Read
[SECURITY.md](SECURITY.md) first. Hermes 0.22.x only.
1. In your Hermes config choose a provider and switch off the retry on free services:
   `web.search_backend: <provider>` and `web.keyless_rescue: false` (a real YAML `false`). Providers with a free tier
   need your own key; `ddgs` and the managed Nous route are refused.
2. In `~/.config/nerveseed/config.json` set `"tools": {"web_search": true}`.
3. `bin/nerveseed doctor` shows `web search ready`, or why it is refused.

## 6. Everyday
```sh
bin/nerveseed status       # STOP, tools, channel check, model calls and tokens per day, held messages
bin/nerveseed agenda       # what it is following
bin/nerveseed diary        # what it noticed, did, wrote, held back (today, or: diary YYYY-MM-DD)
bin/nerveseed stop         # kill switch; in the group: "stop nerveseed" or /stop
bin/nerveseed resume
```
No buttons and no ratings: reply in plain words ("lass das", "später", "danke").

## 7. Remove
Stop both processes, then:
```sh
hermes plugins disable nerveseed && hermes gateway restart
rm -rf ~/.hermes/plugins/nerveseed ~/.nerveseed ~/.config/nerveseed
```
