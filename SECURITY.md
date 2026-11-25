# Security model of Nerveseed 0.1

Assumption: text from your chats, files and web results can contain instructions written to mislead a model. Nothing
below depends on the model behaving.

| Part | Where it runs | What it can touch |
|---|---|---|
| `seedd` (agenda, decisions, signals, the local reads) | macOS sandbox `sandbox/seed.sb`, no network | reads its code, the Python runtime, your Hermes `state.db` (read only), your inbox folder if you opted in, and its own config; writes `~/.nerveseed` (and SQLite's `state.db-shm`) |
| plugin `plugin/nerveseed` | **inside Hermes, not sandboxed** (it shares Hermes' credential scope) | relays plain model completions under fixed caps; diverts every message of the Nerveseed group; reads three facts about that group from your bot (read only); if you switch web search on, calls one Hermes tool, `web_search` |
| courier `courier.py` | **not sandboxed** (`hermes send` needs your bot credentials; this code never reads them) | one fixed recipient; refuses attachments directives, HTML, links, domain-like words, IP addresses, control characters, secret-like strings; stops if a message was mirrored into an agent session |
| `sandbox/start.py`, `bin/nerveseed` | not sandboxed | build the sandbox command; status / stop / doctor read local files |

The model has no tool. Its output can only become: an agenda entry, a file under `~/.nerveseed/work/` (marked as
generated, not instructions), a message to your Nerveseed group, or, with web search on, a search query that the
plugin checks.

Kill switch: `bin/nerveseed stop`, `stop nerveseed` or `/stop` in the group, or the STOP file in
`~/.nerveseed` / `~/.config/nerveseed`. Nerveseed also stops itself on: a secret-like string in a message, a mirrored
message, a third person in the group, repeated refused requests.

## Read-only tools
"Read-only" means nothing is changed. It does not mean nothing leaves: **search queries leave your machine and go to
the search provider configured in your Hermes.**

- **Local reads** run for **every** result it prepares while switched on (`tools.read_session`, on by default): the
  chat session(s) the task came from (your messages and the answers, up to 6,000 characters, secrets and personal
  patterns masked) and, if you opted an inbox folder in, its newest three files. They go to your model provider.
- **Web search** (`tools.web_search`, off by default). One planning call writes at most two queries. It sees only the
  task sentence and the title of the item, which come from your chats; what the reads or a search return never reaches
  a call that can write a query. The plugin lets a query leave only if it passes a filter (one line, at most 12 words,
  letters and little else, no links, addresses or long numbers, none of the private / work words or your own), within
  10 a day. **The filter cannot recognise names or sensitive topics.** Every query is written to the diary and to
  `~/.config/nerveseed/search_log.txt`; Hermes also logs it.
- The plugin searches only if your Hermes names a provider (`web.search_backend`), will not retry elsewhere
  (`web.keyless_rescue: false`) and, for providers with a free tier, has your key; the managed Nous route and `ddgs`
  are refused. If you set `tools.allow_keyless_metasearch`, these refusals are lifted: Hermes may then use free
  services, and **one query goes to several search engines chosen at random.**
- The call goes straight to Hermes' tool registry, so `pre_tool_call` hooks of your other plugins do not see it. What
  your provider, or Hermes' own optional telemetry, records is outside Nerveseed.
- No web page is ever opened. Result links are appended to the result file for you; the model sees only site names.
  Web results can be wrong or contain text meant to mislead you; the file says they were not checked.

## Third-party code
Nerveseed 0.1 needs only Python's standard library (a test enforces it); the plugin also uses Hermes' own
configuration reader, version, one check of how Hermes would route a search, and its `web_search` tool (which runs
Hermes' bundled provider code). No machine-learning libraries or models are included: what decides is a small local
bandit.

## Known limits
- Hermes writes some rows into a chat as if you had sent them. Those it marks as its own, or that start with one of its
  known openings, are not read; a new kind could be. If Hermes puts such a note in front of your own message in the
  same row, that message is not read either.
- If your Hermes gateway restarts while a result is being prepared, that result can be missing: the item stays in the
  agenda and is not retried right away; a web search pending at that moment is left out of the result.
- Private / work detection is a word list. It leaves out a matching message, the 30 minutes after it and, on a match
  in an answer, the messages it answers; the same talk can go on later without a listed word and is then read, and
  earlier messages of that chat stay. Check `bin/nerveseed diary`; add your own words.
- When a chat turns private or work-related by its title, what was derived from it is removed (agenda, result files,
  waiting messages, diary lines, which then read "(removed)"). Messages already delivered stay in your Telegram group.
- If Hermes' chat store is replaced or reset so that message numbers start again lower, new messages are skipped until
  the numbers pass the old ones.
- Text from your sources can still reach **you** inside a Nerveseed message. Links are removed from messages, but read
  such messages as information, not as orders.
- If you forward a Nerveseed message to your main agent, that agent sees it. The prefix and your own rule are the only
  guard there.
- Excerpts of allowed chats go to your model provider as part of the completion, as your chats already do.
- Another Hermes plugin that handles incoming messages first can let a message of the Nerveseed group through to your
  main agent; Nerveseed then stops when it notices the mirror.
- The plugin uses internal Hermes names for the group check and the search check; on another Hermes version these
  checks fail closed (nothing is sent or searched).
- If the group id or your Hermes changes, messages stop rather than going elsewhere.
- Local files under `~/.nerveseed` contain personal data.
- The mirror check works after the fact: if a message ever reaches an agent session, that one message is already
  there when Nerveseed stops.

These protections held in our tests on macOS with Hermes 0.22 (sandbox probes, real-Hermes send, mirror and search
tests with the provider replaced); they are not a guarantee.

## Check it yourself
`sh scripts/run_tests.sh` runs the unit and end-to-end tests offline, the sandbox probes (decoy files only), and, if
the Hermes app is installed, tests of the real Hermes loader, inbound hook, send path, session mirror and search path
with the network denied and your home folder unreadable.
