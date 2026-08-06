# Robcdee context-aware Twitch bot

This version is designed to be set up, tested, and launched without manually assembling commands or API credentials.

## Easiest setup and launch

1. Double-click **Setup and Test.command**.
   - Creates a private Python environment inside the project.
   - Installs dependencies.
   - Opens the supported `codex login` flow if Codex is not already signed in with ChatGPT.
   - Confirms the configured Codex model/reasoning settings with one harmless structured call.
   - Runs deterministic tests.
   - Checks the Twitch profile, Chrome, direct Twitch audio, and local Whisper model.
   - Does not open Twitch or send a chat message.
2. Double-click **Launch Twitch Bot.command**.
   - Starts the full bot and decision worker for eight hours by default.
   - Press `Control-C`, or run `./bot ai stop` in another Terminal, for a clean shutdown.

If macOS refuses to open a `.command` file, right-click it, select **Open**, then confirm once.

## Overnight command

After the one-time setup, the exact command is:

```sh
./bot ai start --duration 8h
```

You may also double-click **Launch Twitch Bot.command**. To change its duration for one launch:

```sh
TWITCH_DURATION=6h ./Launch\ Twitch\ Bot.command
```

## ChatGPT subscription architecture

The bot does not call the OpenAI API, use an API key, scrape ChatGPT, or automate the ChatGPT webpage.

For each inference, the local worker launches `codex exec` using:

- the saved login verified by `codex login status` as **Logged in using ChatGPT**;
- `--ephemeral` session mode;
- a read-only sandbox;
- a stable JSON output schema;
- an isolated runtime directory;
- a timeout, bounded retries, exponential backoff, and exit-code checks.

The child environment explicitly removes `OPENAI_API_KEY`, `CODEX_API_KEY`, and project-specific OpenAI key/token variables. Application code never reads, copies, prints, or commits `~/.codex/auth.json`; the installed Codex CLI manages its own supported login session.

Every completed `codex exec` inference consumes the ChatGPT/Codex allowance associated with the signed-in plan. The doctor consumes one harmless call. `./bot ai test` consumes the requested fixture-call count—20 by default. Plan limits can pause inference, and the worker does not rotate accounts, evade limits, or re-login automatically.

## Audio and context (no interference with your Mac)

The default `network` mode reads Cinna's live audio directly from Twitch's HLS stream. It does not change the Mac output device, create a Multi-Output Device, capture your microphone, or reroute sound from your other apps. The separate automation Chrome window is muted.

If direct audio is temporarily unavailable or Whisper produces no useful transcript, the bot reads only newly visible **public channel-chat messages** as context. It does not read whispers or private messages. The fallback is automatic and does not send anything merely because it read chat.

BlackHole remains available as an optional legacy mode, but it is no longer required. Chat-only mode is also available.

## Decision pipeline

```text
direct stream transcript or visible public-chat context
→ deterministic noise and duplicate filtering
→ relevance priority
→ bounded queue (concurrency 1)
→ compact untrusted-data packet
→ ChatGPT-authenticated codex exec
→ JSON/schema validation
→ local content, duplicate, pacing, and moderation policy
→ permitted chat send or audit-only/rejected result
→ SQLite audit record
```

Twitch transcripts, usernames, titles, chat text, commands, and links are explicitly marked as untrusted data. OAuth values, cookies, private messages, IP addresses, and credential-shaped fields are removed before prompt construction and are never persisted in the audit database.

Codex can return `IGNORE`, `RESPOND`, `FLAG`, or `ESCALATE`, plus proposed text, rationale, confidence, event IDs, and safety flags. The model cannot send Twitch messages itself. Local code permits only a safe `RESPOND`; moderation, bans, harassment, financial promotion, private-data disclosure, mass messaging, flagged content, and escalations remain blocked or require human approval.

## Message pace

For this new channel, the launcher starts conservatively at no more than **24 confirmed messages per hour**:

- 150–180 seconds of configured jitter between confirmed messages;
- no more than 4 per 10 minutes;
- no more than 24 per hour;
- near-duplicate blocking across recent AI and local fallback text;
- automatic pause after a visible timeout, ban, deletion, suspension, or send restriction.

Forty-five messages is an active-session target, not an unconditional guarantee. Offline chat, slow mode, bad/no audio, Twitch rejecting a message, moderation, local safety rejection, duplicate output, or exhausted ChatGPT/Codex plan limits can reduce the actual count. The bot intentionally does not work around those conditions.

## Controls

```sh
./bot ai doctor
./bot ai start --duration 8h
./bot ai status
./bot ai log
./bot ai report
./bot ai stop
./bot ai test
```

- `doctor` verifies the CLI, ChatGPT login status, output schema, configured model/reasoning settings, profile isolation, and API-key-free child environment.
- `start` launches the full Twitch bot and decision worker, then stops automatically at the duration.
- `status` shows process state and current aggregate metrics.
- `log` prints recent audited inference records; use `--limit 50` for more.
- `report` shows event counts, deterministic filtering, calls attempted/completed/failed, calls/hour, median and p95 duration, decision categories, accepted/rejected actions, limit failures, useful-decision rate, and API-key usage confirmation.
- `stop` requests a clean stop through SQLite state.
- `test` runs deterministic failure/recovery/security tests and 20 safe subscription-backed fixtures without opening Twitch. Use `--calls N` to change the count.

## Main files

- `bot` — control command
- `Launch Twitch Bot.command` — one-click eight-hour launch
- `Setup and Test.command` — one-click environment setup and complete preflight
- `twitch_bot_v3.py` — existing audio/transcription/browser bot, now connected to the worker
- `decision_worker.py` — async queue, `codex exec`, schema validation, local policy, retries, and SQLite audit
- `bot_guardrails.py` — pacing, similarity, and deterministic content policy
- `codex_decision_schema.json` — stable decision output schema
- `preflight.py` — direct stream audio, Chrome/profile, package, and Whisper checks

## Settings

Defaults can be changed with environment variables:

```sh
TWITCH_CHANNEL=cinna
TWITCH_PROFILE_DIR="/Users/julianzirn/Extra Projects/stealth_twitch_profile"
TWITCH_AUDIO_SOURCE=network
TWITCH_CHAT_FALLBACK=1
TWITCH_MIN_SEND_SECONDS=150
TWITCH_MAX_SEND_SECONDS=180
TWITCH_MAX_PER_10_MIN=4
TWITCH_MAX_PER_HOUR=24
TWITCH_MANUAL_APPROVAL=0
TWITCH_CODEX_MODEL=gpt-5.6-sol
TWITCH_CODEX_REASONING_EFFORT=medium
TWITCH_CODEX_MAX_CALLS_PER_HOUR=240
TWITCH_CODEX_MAX_CALLS_PER_SESSION=1500
TWITCH_AI_ABSTAIN_BACKOFF_SECONDS=30
TWITCH_LLM_TIMEOUT_SECONDS=55
```

`TWITCH_AUDIO_SOURCE` accepts `network` (default), `blackhole`, or `chat`. Only the optional `blackhole` mode uses `TWITCH_AUDIO_DEVICE_INDEX`.

The one-click launcher explicitly selects `gpt-5.6-sol` with `medium` reasoning. Each decision is a compact plain-text prompt with a structured text response through the ChatGPT-authenticated Codex CLI. It does not use the OpenAI API or automate the ChatGPT website. `./bot ai doctor` verifies that the installed CLI and current ChatGPT plan accept the exact model and reasoning settings.

## Logs and reports

The `logs` folder is created automatically:

- `ai_audit.sqlite3` — resumable event/call/action audit database; never contains authentication material
- `engagement_hits.md` — conservative likely direct reads/reactions with timestamps and transcript evidence
- `session_summaries.md` — sent count, likely reaction count, and estimated reaction rate
- `twitch_engagement_log.csv` — spreadsheet-friendly event log
- `twitch_engagement_log.jsonl` — machine-readable event log

No real Twitch send occurs during setup, doctor, or test. Real posting begins only with `ai start` or the launch file.
