# Verification record

Verified on 2026-08-06 on the target Mac.

## Authentication and model path

- `codex login status`: **Logged in using ChatGPT**
- Configured model: installed CLI default (no invented model slug)
- Configured reasoning effort: installed CLI default
- Harmless structured doctor call: passed
- Doctor-call duration: approximately 7–8 seconds
- OpenAI API key required: no
- OpenAI/Codex API-key variables passed to decision subprocesses: no
- Application access to `~/.codex/auth.json`: none

## Deterministic tests

Twenty-two deterministic tests passed, covering:

- content filtering;
- exact and near-duplicate detection;
- 10-minute/hourly/six-hour pacing caps;
- an active-hour simulation targeting 45–48 sends with measured inference latency;
- structured decision validation;
- malformed and invented event-ID rejection;
- subprocess failure and timeout handling;
- API-key environment removal;
- Twitch secret/cookie/IP redaction;
- SQLite persistence;
- duplicate-event recovery;
- processing-state recovery after restart.
- construction on Python 3.9 before the broker event-loop thread starts.

## Python 3.9 launch regression

After an initial field launch exposed that Python 3.9 binds `asyncio.PriorityQueue` during construction, queue creation was moved into the worker's async `start()` method. A regression test now constructs the worker on the main thread and starts/stops it on a newly created event loop, matching the real broker lifecycle.

## Subscription-backed pipeline fixtures

Twenty safe, sequential `codex exec` fixtures were run through the real queue, structured output, validation, local policy, and SQLite audit pipeline.

- Calls attempted: 20
- Calls completed: 20
- Failed subprocess/schema validations: 0
- Median inference duration: 8.933 seconds
- p95 inference duration: 11.629 seconds
- Model decisions: 20 `RESPOND`
- Locally accepted distinct candidates: 3
- Locally rejected near-duplicates: 17
- Rate/plan-limit failures: 0
- API key used: false
- Fixture Twitch secret absent from SQLite: true
- Fixture cookie absent from SQLite: true
- Twitch actions performed during testing: 0

The high duplicate-rejection count is intentional evidence that structured model output cannot bypass deterministic local policy.

## Direct live-stream audio test

- Twitch HLS qualities were resolved successfully, including `audio_only`.
- The live `audio_only` stream decoded 235 audio frames in the smoke test.
- Approximately 160 KB of PCM audio was obtained in 0.32 seconds of decoding.
- The packaged recorder captured a complete 10.0-second WAV with RMS 506.
- Local Whisper produced a usable gameplay transcript from that WAV.
- Decoder shutdown completed cleanly after removing a concurrent PyAV close race.
- No macOS output/input device or system audio setting was changed.
- The automation Chrome window is launched muted.
- When direct audio/transcription is unavailable, only newly visible public Twitch channel chat is used as fallback context.
- No Twitch message was sent during this test.

## Launch preflight

- Private virtual environment creation: passed
- Dependency installation from `requirements.txt`: passed
- Google Chrome: found
- Existing Twitch profile: found
- Playwright: installed
- Faster-Whisper `base.en`: ready
- Default audio source: direct Twitch network audio (`network`)
- BlackHole/system audio routing required: no
- Visible public-chat fallback: enabled
- Full bot import using the private environment: passed
- Default target channel: `caseoh_`
- Default confirmed-message hourly cap: 48

## Exact one-click launcher regression

The same `Launch Twitch Bot.command` path that previously failed was run with a one-second duration after the fixes. It passed the ChatGPT-authenticated Codex doctor call, connected to Twitch `audio_only`, launched the isolated Chrome profile muted, entered the monitoring loop, and stopped cleanly. Confirmed Twitch sends: 0.

No real Twitch message was sent during verification.

## 2026-08-06 CaseOh field result and retarget

- Direct Twitch audio and Whisper context capture worked throughout the closing portion of the stream.
- Decision worker events: 23; completed decisions: 22; `RESPOND`: 15.
- Confirmed Twitch sends: 0.
- Confirmed streamer reactions: 0.
- Cause: Twitch now exposes chat as a content-editable `div`, while the previous sender searched only for `textarea` elements.
- The current editor selector was verified read-only against live Twitch and added to the sender.
- A no-send startup check against the isolated profile reported the current chat editor as visible, enabled, and ready.
- Retargeted channel: `supertf`, verified live at approximately 5.5K viewers during selection.
- Retargeted launcher pacing: 150–180 seconds, no more than 4 per 10 minutes or 24 per hour.
- Personal, body, appearance, identity, family, sexuality, threats, links, and duplicate messages remain blocked.

## 2026-08-06 supertf field failure and reliability fixes

- Supertf ended before the retargeted bot launched, so direct audio correctly found no live stream.
- Confirmed Twitch sends: 0; confirmed reactions: 0.
- The bot was reading post-stream public chat, not a live streamer.
- Repeated top-level Streamlink sessions leaked HTTP resources during offline retries and eventually exhausted file handles.
- Streamlink HTTP sessions are now explicitly closed after every stream-resolution attempt.
- A channel that has never produced live audio no longer generates or sends from offline chat.
- The bot pauses generation during a prolonged audio reconnect and stops cleanly after three minutes without live audio.
- Startup now distinguishes an authenticated Twitch profile from a merely visible logged-out editor.
- Retargeted channel: `robcdee`, verified live in Tokyo IRL at approximately 2.8K viewers during selection; his published setup includes a dedicated chat-reading phone.
- Isolated Twitch automation profile: authenticated and ready.
- Current content-editable Twitch chat editor: visible and enabled.
- Direct robcdee `audio_only` HLS capture: passed; 10.0 seconds, RMS 1560.
- Forced offline retry test: file descriptors remained flat at 6 before, during, and after repeated failures.
- Twenty-two deterministic regression tests: passed.
- Real Twitch messages sent during these fixes and verification: 0.
