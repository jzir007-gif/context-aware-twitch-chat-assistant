import os
import re
import csv
import json
import hashlib
import time
import wave
import audioop
import random
import shutil
import threading
from pathlib import Path
from datetime import datetime
from contextlib import suppress
from collections import deque

import pyaudio
from faster_whisper import WhisperModel
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

from bot_guardrails import MessageGuard, content_rejection_reason, message_similarity
from decision_worker import DecisionBroker, DecisionWorker, doctor as ai_doctor


# =========================
# CONFIG
# =========================

INPUT_DEVICE_INDEX = int(os.getenv("TWITCH_AUDIO_DEVICE_INDEX", "3"))
AUDIO_SOURCE = os.getenv("TWITCH_AUDIO_SOURCE", "network").strip().lower()
CHAT_CONTEXT_FALLBACK = os.getenv("TWITCH_CHAT_FALLBACK", "1").strip().lower() in {"1", "true", "yes", "on"}
NO_AUDIO_CHAT_GRACE_SECONDS = int(os.getenv("TWITCH_NO_AUDIO_CHAT_GRACE_SECONDS", "30"))
NO_AUDIO_STOP_SECONDS = int(os.getenv("TWITCH_NO_AUDIO_STOP_SECONDS", "180"))
AUDIO_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_FORMAT = pyaudio.paInt16
FRAMES_PER_BUFFER = 2048

CHUNK_SECONDS = 10
RECORD_DEADLINE_SECONDS = 12
MIN_CAPTURE_SECONDS = 2

TARGET_CHANNEL = os.getenv("TWITCH_CHANNEL", "cinna").strip().lower()
TARGET_URL = f"https://www.twitch.tv/{TARGET_CHANNEL}"
PROFILE_DIR = Path(os.getenv(
    "TWITCH_PROFILE_DIR",
    "/Users/julianzirn/Extra Projects/stealth_twitch_profile",
)).expanduser()

BOT_DIR = Path(__file__).resolve().parent
LOG_DIR = Path(os.getenv("TWITCH_BOT_LOG_DIR", str(BOT_DIR / "logs"))).expanduser()
AUDIO_FILE = str(LOG_DIR / "twitch_live_audio.wav")

LLM_PROVIDER = os.getenv("TWITCH_LLM_PROVIDER", "codex_cli").strip().lower()
LLM_TIMEOUT_SECONDS = int(os.getenv("TWITCH_LLM_TIMEOUT_SECONDS", "55"))
CODEX_BIN = os.getenv("CODEX_BIN", shutil.which("codex") or "codex")
CODEX_RUNTIME_DIR = LOG_DIR / "codex_runtime"
CODEX_DECISION_SCHEMA = BOT_DIR / "codex_decision_schema.json"
AUDIT_DB = LOG_DIR / "ai_audit.sqlite3"
CODEX_MODEL = os.getenv("TWITCH_CODEX_MODEL") or None
CODEX_REASONING_EFFORT = os.getenv("TWITCH_CODEX_REASONING_EFFORT") or None

# Engagement detection window after the bot sends a message.
RESPONSE_WINDOW_SECONDS = 90

# Minimum seconds after a sent message before we start treating speech as possible response.
MIN_RESPONSE_LATENCY_SECONDS = 6

LOG_CSV = LOG_DIR / "twitch_engagement_log.csv"
LOG_JSONL = LOG_DIR / "twitch_engagement_log.jsonl"
HIT_NOTES = LOG_DIR / "engagement_hits.md"
SESSION_SUMMARIES = LOG_DIR / "session_summaries.md"

# Frequent participation, bounded well below Twitch's technical ceiling. These
# limits are about avoiding repetitive/unwanted behavior, not merely 429s.
MIN_SEND_INTERVAL_SECONDS = int(os.getenv("TWITCH_MIN_SEND_SECONDS", "60"))
MAX_SEND_INTERVAL_SECONDS = int(os.getenv("TWITCH_MAX_SEND_SECONDS", "65"))
MAX_MESSAGES_PER_TEN_MINUTES = int(os.getenv("TWITCH_MAX_PER_10_MIN", "8"))
MAX_MESSAGES_PER_HOUR = int(os.getenv("TWITCH_MAX_PER_HOUR", "48"))
MANUAL_APPROVAL = os.getenv("TWITCH_MANUAL_APPROVAL", "0").strip().lower() in {"1", "true", "yes", "on"}
MODERATION_PAUSE_SECONDS = int(os.getenv("TWITCH_MODERATION_PAUSE_SECONDS", "3600"))
SEND_FAILURE_BACKOFF_SECONDS = int(os.getenv("TWITCH_SEND_FAILURE_BACKOFF_SECONDS", "300"))
AI_ABSTAIN_BACKOFF_SECONDS = int(os.getenv("TWITCH_AI_ABSTAIN_BACKOFF_SECONDS", "30"))

# Whisper SOTA config
WHISPER_BEAM_SIZE = 1
WHISPER_VAD_FILTER = True
WHISPER_INITIAL_PROMPT = "Twitch, streamer, stream, chat, guys, game, gameplay, clip, mods, ban"


# =========================
# GLOBAL STATE
# =========================

next_send_time = 0

recent_comments = deque(maxlen=50)
recent_transcripts = deque(maxlen=20)
recent_interactions = deque(maxlen=4)  # Stores {"question": q, "response": r} for rolling conversational memory
message_guard = MessageGuard(
    min_interval_seconds=max(60, MIN_SEND_INTERVAL_SECONDS),
    max_per_ten_minutes=min(8, max(1, MAX_MESSAGES_PER_TEN_MINUTES)),
    max_per_hour=min(48, max(1, MAX_MESSAGES_PER_HOUR)),
    similarity_threshold=0.78,
)

pending_question = None
conversation_mode_until = 0
current_channel = TARGET_CHANNEL
llm_disabled_until = 0
llm_failure_count = 0
moderation_paused_until = 0
confirmed_send_count = 0
engagement_hit_count = 0
decision_broker = None
decision_call_ids = {}
stream_started_monotonic = time.monotonic()
session_started_wall = datetime.now()


print("System: Initializing context-aware Twitch engagement bot v3...")

model = WhisperModel("base.en", compute_type="int8", device="cpu")


# =========================
# AUDIO
# =========================

class NetworkStreamRecorder:
    """Decode Twitch HLS audio directly without touching macOS audio routing."""

    RATE = 16000
    CHANNELS = 1
    SAMPLE_WIDTH = 2

    def __init__(self, stream_url):
        self.stream_url = stream_url
        self.buffer = bytearray()
        self.condition = threading.Condition()
        self.stop_event = threading.Event()
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._decode_loop, name="twitch-network-audio", daemon=True)
        self.container = None
        self.last_error = ""
        self.has_ever_connected = False
        self.unavailable_since = time.monotonic()
        self.thread.start()
        print("[AUDIO] Direct Twitch network audio enabled; Mac audio routing is unchanged.")

    def _decode_loop(self):
        import av
        import streamlink

        while not self.stop_event.is_set():
            try:
                session = streamlink.Streamlink()
                try:
                    streams = session.streams(self.stream_url)
                finally:
                    with suppress(Exception):
                        session.http.close()
                selected = streams.get("audio_only") or streams.get("worst") or streams.get("best")
                if selected is None or not getattr(selected, "url", None):
                    raise RuntimeError("Twitch returned no readable live stream")

                print(f"[AUDIO] Connected to Twitch HLS quality: {'audio_only' if streams.get('audio_only') else 'worst'}")
                self.container = av.open(selected.url, timeout=(15, 20))
                if not self.container.streams.audio:
                    raise RuntimeError("Twitch HLS stream has no audio track")

                self.has_ever_connected = True
                self.unavailable_since = None

                audio_stream = self.container.streams.audio[0]
                resampler = av.AudioResampler(format="s16", layout="mono", rate=self.RATE)

                for frame in self.container.decode(audio_stream):
                    if self.stop_event.is_set():
                        break
                    for output in resampler.resample(frame):
                        pcm = output.to_ndarray().tobytes()
                        if not pcm:
                            continue
                        with self.condition:
                            self.buffer.extend(pcm)
                            max_bytes = self.RATE * self.SAMPLE_WIDTH * 30
                            if len(self.buffer) > max_bytes:
                                del self.buffer[:len(self.buffer) - max_bytes]
                            self.ready.set()
                            self.condition.notify_all()

                if not self.stop_event.is_set():
                    raise RuntimeError("Twitch HLS audio stream ended")

            except Exception as exc:
                if self.unavailable_since is None:
                    self.unavailable_since = time.monotonic()
                error = f"{type(exc).__name__}: {exc}"
                if error != self.last_error:
                    self.last_error = error
                    print(f"[AUDIO] Network stream unavailable: {error}. Retrying; public-chat fallback remains active.")
                self.stop_event.wait(4)
            finally:
                if self.container is not None:
                    with suppress(Exception):
                        self.container.close()
                    self.container = None

    def unavailable_for(self, seconds):
        return self.unavailable_since is not None and time.monotonic() - self.unavailable_since >= seconds

    def record_chunk(self, filename):
        target_bytes = self.RATE * CHUNK_SECONDS * self.SAMPLE_WIDTH
        minimum_bytes = self.RATE * MIN_CAPTURE_SECONDS * self.SAMPLE_WIDTH
        deadline = time.monotonic() + RECORD_DEADLINE_SECONDS

        with self.condition:
            while len(self.buffer) < target_bytes and time.monotonic() < deadline and not self.stop_event.is_set():
                self.condition.wait(timeout=min(0.5, max(0.0, deadline - time.monotonic())))
            take = min(len(self.buffer), target_bytes)
            raw = bytes(self.buffer[:take])
            del self.buffer[:take]

        if len(raw) < minimum_bytes:
            print("[AUDIO] No usable network audio chunk; trying public Twitch chat context.")
            return False

        rms = audioop.rms(raw, self.SAMPLE_WIDTH)
        if rms < 25:
            print(f"[AUDIO] Network audio is near-silent. RMS={rms}; trying chat if transcription is empty.")

        with wave.open(filename, "wb") as wf:
            wf.setnchannels(self.CHANNELS)
            wf.setsampwidth(self.SAMPLE_WIDTH)
            wf.setframerate(self.RATE)
            wf.writeframes(raw)
        return True

    def close(self):
        self.stop_event.set()
        with self.condition:
            self.condition.notify_all()
        # PyAV containers are closed by the decoder thread's finally block.
        # Closing the same container concurrently from this thread can abort
        # older macOS/Python builds during an otherwise clean shutdown.
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            print("[AUDIO] Decoder shutdown will finish in the background.")


class BlackHoleRecorder:
    def __init__(self):
        self.pa = pyaudio.PyAudio()
        self.sample_width = self.pa.get_sample_size(AUDIO_FORMAT)

        info = self.pa.get_device_info_by_index(INPUT_DEVICE_INDEX)
        print(f"[AUDIO] Using input {INPUT_DEVICE_INDEX}: {info.get('name')}")

        self.stream = self.pa.open(
            format=AUDIO_FORMAT,
            channels=AUDIO_CHANNELS,
            rate=AUDIO_RATE,
            input=True,
            input_device_index=INPUT_DEVICE_INDEX,
            frames_per_buffer=FRAMES_PER_BUFFER,
            start=True,
        )

    def record_chunk(self, filename):
        frames = []
        bytes_per_frame = AUDIO_CHANNELS * self.sample_width
        target_bytes = AUDIO_RATE * CHUNK_SECONDS * bytes_per_frame
        minimum_bytes = AUDIO_RATE * MIN_CAPTURE_SECONDS * bytes_per_frame
        deadline = time.monotonic() + RECORD_DEADLINE_SECONDS

        while time.monotonic() < deadline:
            if sum(len(x) for x in frames) >= target_bytes:
                break

            available = self.stream.get_read_available()

            if available <= 0:
                time.sleep(0.02)
                continue

            frames_to_read = min(available, FRAMES_PER_BUFFER)

            try:
                data = self.stream.read(
                    frames_to_read,
                    exception_on_overflow=False,
                )
                if data:
                    frames.append(data)
            except OSError as e:
                print(f"[AUDIO] Read warning: {e}")
                break

        raw = b"".join(frames)

        if raw:
            rms = audioop.rms(raw, self.sample_width)
            if rms < 50:
                print(f"[AUDIO] Captured silence or near-silence. RMS={rms}")
        else:
            print("[AUDIO] Captured empty buffer.")

        if len(raw) < minimum_bytes:
            print("[AUDIO] No usable BlackHole audio captured. Skipping chunk.")
            return False

        with wave.open(filename, "wb") as wf:
            wf.setnchannels(AUDIO_CHANNELS)
            wf.setsampwidth(self.sample_width)
            wf.setframerate(AUDIO_RATE)
            wf.writeframes(raw)

        return True

    def close(self):
        with suppress(Exception):
            self.stream.stop_stream()
        with suppress(Exception):
            self.stream.close()
        with suppress(Exception):
            self.pa.terminate()


def transcribe_file(filename, channel_prompt=None):
    try:
        prompt = WHISPER_INITIAL_PROMPT
        if channel_prompt:
            prompt = f"{channel_prompt}, {prompt}"
        segments, _ = model.transcribe(
            filename,
            language="en",
            beam_size=WHISPER_BEAM_SIZE,
            vad_filter=WHISPER_VAD_FILTER,
            condition_on_previous_text=False,
            no_speech_threshold=0.8,
            log_prob_threshold=-1.2,
            initial_prompt=prompt,
        )
        return " ".join(segment.text.strip() for segment in segments).strip()
    except Exception as e:
        print(f"[WHISPER] Error: {type(e).__name__}: {e}")
        return ""


# =========================
# LOGGING
# =========================

def stream_time_seconds():
    return int(time.monotonic() - stream_started_monotonic)


def fmt_stream_time(seconds):
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def ensure_logs():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if not LOG_CSV.exists():
        with LOG_CSV.open("w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "wall_time",
                "stream_time",
                "channel",
                "event_type",
                "question",
                "transcript_before",
                "response_transcript",
                "engagement_score",
                "evidence",
            ])

    if not HIT_NOTES.exists():
        HIT_NOTES.write_text(
            "# Likely streamer reads and reactions\n\n"
            "Automatically detected candidates. Review the transcript/evidence before treating a hit as confirmed.\n\n",
            encoding="utf-8",
        )


def write_log(event_type, question="", transcript_before="", response_transcript="", engagement_score=0, evidence=""):
    global current_channel
    ensure_logs()

    wall_time = datetime.now().isoformat(timespec="seconds")
    st = fmt_stream_time(stream_time_seconds())

    row = [
        wall_time,
        st,
        current_channel,
        event_type,
        question,
        transcript_before,
        response_transcript,
        engagement_score,
        evidence,
    ]

    with LOG_CSV.open("a", newline="") as f:
        csv.writer(f).writerow(row)

    with LOG_JSONL.open("a") as f:
        f.write(json.dumps({
            "wall_time": wall_time,
            "stream_time": st,
            "channel": current_channel,
            "event_type": event_type,
            "question": question,
            "transcript_before": transcript_before,
            "response_transcript": response_transcript,
            "engagement_score": engagement_score,
            "evidence": evidence,
        }, ensure_ascii=False) + "\n")


def write_hit_note(message, transcript_before, response_transcript, engagement_score, evidence):
    """Append a compact, human-readable note for after-stream review."""
    ensure_logs()
    wall_time = datetime.now().isoformat(timespec="seconds")
    st = fmt_stream_time(stream_time_seconds())
    safe_message = message.replace("\n", " ").strip()
    safe_before = transcript_before.replace("\n", " ").strip()
    safe_response = response_transcript.replace("\n", " ").strip()
    with HIT_NOTES.open("a", encoding="utf-8") as f:
        f.write(
            f"## {st} — likely reaction (score {engagement_score})\n\n"
            f"- Wall time: {wall_time}\n"
            f"- Channel: {current_channel}\n"
            f"- Sent: {safe_message}\n"
            f"- Context before: {safe_before}\n"
            f"- Likely response: {safe_response}\n"
            f"- Evidence: {evidence}\n\n"
        )


def write_session_summary():
    ensure_logs()
    ended = datetime.now()
    success_rate = (engagement_hit_count / confirmed_send_count * 100) if confirmed_send_count else 0.0
    if not SESSION_SUMMARIES.exists():
        SESSION_SUMMARIES.write_text("# Twitch bot session summaries\n\n", encoding="utf-8")
    with SESSION_SUMMARIES.open("a", encoding="utf-8") as f:
        f.write(
            f"## {session_started_wall.isoformat(timespec='seconds')} — {current_channel}\n\n"
            f"- Ended: {ended.isoformat(timespec='seconds')}\n"
            f"- Duration: {fmt_stream_time(stream_time_seconds())}\n"
            f"- Confirmed messages: {confirmed_send_count}\n"
            f"- Likely streamer reactions: {engagement_hit_count}\n"
            f"- Estimated reaction rate: {success_rate:.1f}%\n\n"
        )


# =========================
# QUALITY / TEXT HELPERS
# =========================

def normalize_words(text):
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    words = [w for w in text.split() if len(w) >= 4]
    stop = {
        "what", "when", "where", "would", "could", "should", "that", "this",
        "with", "from", "your", "youre", "have", "they", "them", "there",
        "actually", "really", "just", "like", "about", "stream", "chat",
    }
    return [w for w in words if w not in stop]


def clean_message(text):
    if not text:
        return None

    text = text.strip().splitlines()[0]
    text = text.strip(' "').replace("\t", " ")
    text = re.sub(r"\s+", " ", text).strip().lower()
    text = re.sub(r"([!?])\1+", r"\1", text)

    banned_fragments = [
        "as an ai",
        "i cannot",
        "based on the transcript",
        "the streamer",
        "chat question",
    ]

    lower = text.lower()
    if any(b in lower for b in banned_fragments):
        return None

    reason = content_rejection_reason(text)
    if reason:
        print(f"[SAFETY] Rejected generated message: {reason}")
        return None

    return text


def transcript_is_good_enough(transcript):
    t = transcript.strip().lower()
    words = t.split()

    if len(words) < 8:
        return False

    filler_words = {"um", "uh", "like", "yeah", "okay", "hahaha", "haha"}
    filler_count = sum(1 for w in words if w.strip(".,!?") in filler_words)

    if filler_count / max(len(words), 1) > 0.45:
        return False

    repeated = {}
    for w in words:
        w = w.strip(".,!?").lower()
        repeated[w] = repeated.get(w, 0) + 1

    if any(count >= 5 for count in repeated.values()):
        return False

    return True


def is_answer_like(transcript):
    lower = transcript.lower()

    markers = [
        "yes", "no", "because", "i think", "i mean", "honestly",
        "the reason", "that's why", "exactly", "not really",
        "probably", "maybe", "i would", "i wouldn't", "for sure",
        "personally", "i feel like", "to me"
    ]

    return any(m in lower for m in markers)


def classify_topic(transcript):
    lower = transcript.lower()

    if any(w in lower for w in [
        "scared", "scream", "screaming", "jumpscare", "jump scare", "monster",
        "ghost", "behind me", "what was that", "horror"
    ]):
        return "scare"

    if any(w in lower for w in [
        "lost", "died", "dead", "game over", "missed", "failed", "lose",
        "sold", "throw", "threw", "skill issue", "respawn"
    ]):
        return "loss"

    if any(w in lower for w in [
        "lag", "controller", "game cheated", "rigged", "glitch", "bug",
        "wasn't me", "not my fault", "the game", "devs"
    ]):
        return "excuse"

    if any(w in lower for w in [
        "ban", "banned", "mods", "mod him", "timeout", "chat stop", "shut up chat"
    ]):
        return "chat_mod"

    if any(w in lower for w in [
        "order", "fries", "burger", "shake", "drink", "sauce", "ice cream",
        "food", "eat", "eating", "taste", "meal", "restaurant"
    ]):
        return "food"

    if any(w in lower for w in ["game", "play", "vote", "next game", "clip", "level", "boss"]):
        return "gameplay"

    return "general"


def transcript_quality_score(transcript):
    t = transcript.strip().lower()
    words = t.split()

    if len(words) < 9:
        return 0

    score = 2

    topic = classify_topic(transcript)
    if topic != "general":
        score += 3

    if any(m in t for m in [
        "i think", "i feel", "i mean", "because", "why", "what",
        "is it", "should", "would", "chat", "who", "how"
    ]):
        score += 2

    filler_words = {"um", "uh", "like", "yeah", "okay", "hahaha", "haha"}
    filler_count = sum(1 for w in words if w.strip(".,!?").lower() in filler_words)
    if filler_count / max(len(words), 1) > 0.35:
        score -= 2

    repeated = {}
    for w in words:
        w = w.strip(".,!?").lower()
        repeated[w] = repeated.get(w, 0) + 1

    if any(count >= 5 for count in repeated.values()):
        score -= 3

    # Very garbled Whisper often creates nonsense short fragments.
    nonsense_markers = ["sloths", "state of sin", "equity", "haunted worse", "trepant"]
    if any(x in t for x in nonsense_markers):
        score -= 2

    return max(0, score)


# Keep heuristic matcher as a fallback/secondary verification layer
def score_possible_response(question, transcript, seconds_after_send):
    if not question or not transcript:
        return 0, "empty"

    if seconds_after_send < MIN_RESPONSE_LATENCY_SECONDS:
        return 0, "too soon"

    if seconds_after_send > RESPONSE_WINDOW_SECONDS:
        return 0, "outside response window"

    lower = transcript.lower()
    q_words = set(normalize_words(question))
    t_words = set(normalize_words(transcript))
    overlap = q_words.intersection(t_words)

    score = 0
    evidence = []

    explicit_refs = [
        "chat asked", "someone asked", "who asked", "that question",
        "you asked", "this question", "good question"
    ]

    if any(x in lower for x in explicit_refs):
        score += 6
        evidence.append("explicit_question_reference")

    if len(overlap) >= 2:
        score += 3
        evidence.append(f"keyword_overlap={','.join(sorted(overlap))}")

    if is_answer_like(transcript) and len(overlap) >= 2:
        score += 3
        evidence.append("answer_like_with_overlap")
    elif is_answer_like(transcript):
        score += 1
        evidence.append("weak_answer_like_language")

    if "?" in transcript and len(overlap) >= 2:
        score += 2
        evidence.append("read_aloud_pattern")

    if seconds_after_send <= 25 and len(overlap) >= 2:
        score += 1
        evidence.append("fast_with_overlap")

    return score, "; ".join(evidence) if evidence else "weak/no evidence"


# =========================
# FALLBACK AND GENERATIVE ENGINES
# =========================

def choose_fallback_question(transcript, followup_context=None):
    topic = classify_topic(transcript)

    banks = {
        "scare": [
            "the monster heard that scream and got scared",
            "bro's fight or flight opened a third option",
            "that reaction added three business days",
            "even the jumpscare needed a recovery break",
            "the mic just filed a noise complaint",
        ],
        "loss": [
            "the tutorial boss is studying this footage",
            "bro's strategy just entered witness protection",
            "confidence had a better run than the gameplay",
            "that death needs a replay and a lawyer",
            "the respawn screen is basically home court",
            "mechanically outplayed by the concept of timing",
        ],
        "excuse": [
            "the controller has retained legal counsel",
            "accountability just queued for another match",
            "patch notes tomorrow removed that excuse",
            "the game did not sell the player did",
            "breaking news consequences have entered chat",
        ],
        "chat_mod": [
            "chat democracy lasted six seconds",
            "mods rotate the shield phase two started",
            "one message away from martial law",
            "the ban hammer is getting overtime pay",
            "bro moderates like chat owes him money",
        ],
        "food": [
            "that order has more plot than the game",
            "the sauce is doing all the heavy lifting",
            "that meal needs its own patch notes",
            "the fries just became the main character",
            "this review has more suspense than the boss fight",
        ],
        "gameplay": [
            "bro is not locked in he is locked out",
            "negative map awareness positive confidence",
            "the objective has requested better teammates",
            "chat saw the play before the player did",
            "that plan expired during the loading screen",
        ],
        "general": [
            "this stream has more plot armor than gameplay",
            "confidence is running on borrowed ram",
            "the clip editor just sat up instantly",
            "this moment needs instant replay and subtitles",
            "chat is watching history for the wrong reasons",
        ],
    }

    followup_banks = {
        "scare": ["that explanation was louder than the jumpscare", "so the scream was tactical then?"],
        "loss": ["the postgame interview is already legendary", "so the replay is innocent too?"],
        "excuse": ["the defense rests your honor", "accountability remains undefeated"],
        "chat_mod": ["chat survived the first ban wave somehow", "mods heard that as permission"],
        "food": ["so the fries won the review after all?", "the meal comeback arc is real"],
        "gameplay": ["the confidence survived the replay somehow", "so that was the intended strat?"],
        "general": [
            "the response somehow made the clip better",
            "chat got the director's commentary too",
            "that answer needs to be in the edit",
        ],
    }

    pool = followup_banks.get(topic, followup_banks["general"]) if followup_context else banks.get(topic, banks["general"])

    fresh = [q for q in pool if all(message_similarity(q, old) < 0.78 for old in recent_comments)]
    if not fresh:
        fresh = pool

    q = random.choice(fresh)
    recent_comments.append(q)
    return q


def get_vibe_comment(transcript, followup_context=None, context_source="stream_audio"):
    global llm_disabled_until, llm_failure_count, decision_broker

    qscore = transcript_quality_score(transcript)

    if context_source == "public_chat" and len(transcript.split()) >= 10:
        qscore = max(qscore, 4)

    if qscore < 4:
        print(f"[QUALITY] Skipping weak transcript. score={qscore}")
        return None

    # A bounded fallback keeps the bot usable during a temporary plan/CLI outage.
    if time.monotonic() < llm_disabled_until:
        return choose_fallback_question(transcript, followup_context=followup_context)

    topic = classify_topic(transcript)
    try:
        if decision_broker is None:
            raise RuntimeError("decision worker is not running")
        payload = {
            "transcript": transcript,
            "topic": topic,
            "channel": current_channel,
            "context_source": context_source,
            "followup_context": followup_context if time.monotonic() < conversation_mode_until else None,
            "recent_successful_interactions": list(recent_interactions),
            "recent_sent_messages": list(recent_comments)[-15:],
        }
        event_type = "public_chat_context" if context_source == "public_chat" else "stream_transcript"
        response = decision_broker.decide(event_type, payload, timeout=120)
        content = response.get("proposed_text") if response.get("decision") == "RESPOND" else None

        question = clean_message(content)

        if (
            response.get("local_action") == "permitted_pending_twitch"
            and question
            and all(message_similarity(question, old) < 0.78 for old in recent_comments)
        ):
            llm_failure_count = 0
            recent_comments.append(question)
            decision_call_ids[question] = response.get("call_id")
            return question

        print(
            f"[AI DECISION] {response.get('decision')} / {response.get('local_action')}: "
            f"{response.get('rationale')}"
        )
        if response.get("local_action") == "rejected_duplicate":
            return choose_fallback_question(transcript, followup_context=followup_context)
        return None

    except Exception as e:
        llm_failure_count += 1
        backoff = min(30 * (2 ** (llm_failure_count - 1)), 600)
        llm_disabled_until = time.monotonic() + backoff
        print(f"[LLM] Error or timeout: {type(e).__name__}: {e}")
        print(f"[LLM] Disabling subscription calls for {backoff}s. Using safe local fallback bank.")
        return choose_fallback_question(transcript, followup_context=followup_context)


# =========================
# TWITCH CHAT SEND
# =========================

CHAT_INPUT_SELECTORS = [
    '[data-a-target="chat-input"][contenteditable="true"]',
    '[role="textbox"][contenteditable="true"][aria-label="Send a message"]',
    'div.chat-wysiwyg-input__editor[contenteditable="true"]',
    'textarea[data-a-target="chat-input"]',
    '[data-a-target="chat-input"] textarea',
    'div[data-a-target="chat-input"] textarea',
    'textarea[placeholder*="Send a message"]',
]


def chat_input_ready(page):
    for selector in CHAT_INPUT_SELECTORS:
        try:
            box = page.locator(selector).first
            if box.count() and box.is_visible(timeout=750) and box.is_enabled(timeout=750):
                return selector
        except Exception:
            continue
    return None


def twitch_login_state(page):
    """Report the isolated automation profile's Twitch login state without reading credentials."""
    login_selectors = [
        'button[data-a-target="login-button"]',
        '[data-a-target="passport-login-button"]',
    ]
    user_selectors = [
        'button[data-a-target="user-menu-toggle"]',
        '[data-a-target="user-menu-toggle"]',
    ]
    for selector in login_selectors:
        try:
            item = page.locator(selector).first
            if item.count() and item.is_visible(timeout=500):
                return "logged_out"
        except Exception:
            pass
    for selector in user_selectors:
        try:
            item = page.locator(selector).first
            if item.count() and item.is_visible(timeout=500):
                return "logged_in"
        except Exception:
            pass
    return "unknown"

def debug_chat_inputs(page):
    print("[DEBUG] Checking Twitch chat input candidates...")
    selectors = [
        'textarea[data-a-target="chat-input"]',
        '[data-a-target="chat-input"]',
        'div[data-a-target="chat-input"] textarea',
        'textarea[placeholder*="Send a message"]',
        'button[data-a-target="chat-send-button"]',
        '[data-a-target="chat-send-button"]',
        'textarea',
        '[role="textbox"]',
    ]

    for selector in selectors:
        try:
            count = page.locator(selector).count()
            print(f"[DEBUG] {selector}: count={count}")
            if count:
                first = page.locator(selector).first
                visible = first.is_visible(timeout=1000)
                enabled = first.is_enabled(timeout=1000)
                print(f"[DEBUG]   visible={visible} enabled={enabled}")
        except Exception as e:
            print(f"[DEBUG] {selector}: {type(e).__name__}: {e}")


def collect_public_chat_context(page, seen_ids, max_messages=30):
    """Collect new visible public chat text; never read whispers or account data."""
    try:
        lines = page.locator('div[data-a-target="chat-line-message"]')
        count = lines.count()
        messages = []
        for index in range(max(0, count - 80), count):
            line = lines.nth(index)
            line_id = line.get_attribute("data-id")
            text_nodes = line.locator('[data-a-target="chat-message-text"]')
            parts = [part.strip() for part in text_nodes.all_inner_texts() if part.strip()]
            message = " ".join(parts).strip()
            if not message:
                continue
            identity = line_id or hashlib.sha256(message.encode("utf-8")).hexdigest()
            if identity in seen_ids:
                continue
            seen_ids.append(identity)
            messages.append(message[:240])
        if not messages:
            return ""
        return " | ".join(messages[-max_messages:])[:3500]
    except Exception as exc:
        print(f"[CHAT CONTEXT] Could not read visible public chat: {type(exc).__name__}: {exc}")
        return ""


def normalized_chat_text(value):
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def count_visible_chat_copies(page, comment):
    try:
        lines = page.locator('div[data-a-target="chat-line-message"]')
        expected = normalized_chat_text(comment)
        count = 0
        total = lines.count()
        for index in range(max(0, total - 100), total):
            text_nodes = lines.nth(index).locator('[data-a-target="chat-message-text"]')
            visible_text = " ".join(text_nodes.all_inner_texts())
            if normalized_chat_text(visible_text) == expected:
                count += 1
        return count
    except Exception:
        return 0


def chat_input_value(box):
    try:
        if box.get_attribute("contenteditable") == "true":
            return box.inner_text(timeout=500)
        return box.input_value(timeout=500)
    except Exception:
        return None


def confirm_chat_send(page, box, comment, previous_count, timeout_seconds=6):
    """Return visible, accepted_unverified, blocked, or failed.

    Twitch may clear an accepted editor before the virtualized chat line mounts.
    Treat that as accepted for pacing, but preserve the weaker verification label
    in logs instead of claiming that the message was visibly confirmed.
    """
    deadline = time.monotonic() + timeout_seconds
    editor_cleared = False
    while time.monotonic() < deadline:
        if count_visible_chat_copies(page, comment) > previous_count:
            return "visible"
        value = chat_input_value(box)
        if value is not None and not normalized_chat_text(value):
            editor_cleared = True
        signal = moderation_signal(page)
        if signal:
            print(f"[CHAT] Twitch blocked the send: {signal}")
            return "blocked"
        time.sleep(0.25)
    return "accepted_unverified" if editor_cleared else "failed"


def approve_message(comment):
    if not MANUAL_APPROVAL:
        return True
    answer = input(f"[APPROVAL] Send '{comment}'? [y/N] ").strip().lower()
    return answer in {"y", "yes"}


def moderation_signal(page):
    """Return a visible moderation signal; never try to work around it."""
    selectors = [
        '[role="alert"]',
        '[data-a-target="chat-input-disabled"]',
        '[data-test-selector="chat-restricted-banner"]',
    ]
    pattern = re.compile(
        r"you (?:are|have been) (?:timed out|banned)|message (?:was )?deleted|"
        r"suspended from chat|unable to send (?:a )?message",
        re.IGNORECASE,
    )
    for selector in selectors:
        try:
            locator = page.locator(selector)
            for index in range(min(locator.count(), 8)):
                item = locator.nth(index)
                if item.is_visible(timeout=250):
                    text = item.inner_text(timeout=500).strip()
                    if pattern.search(text):
                        return text[:240]
        except Exception:
            continue
    return None


def send_chat(page, comment):
    if twitch_login_state(page) == "logged_out":
        print("[CHAT] Send blocked: the isolated Twitch profile is logged out.")
        return "blocked"

    send_button_selectors = [
        'button[data-a-target="chat-send-button"]',
        '[data-a-target="chat-send-button"]',
    ]

    previous_count = count_visible_chat_copies(page, comment)

    for selector in CHAT_INPUT_SELECTORS:
        try:
            box = page.locator(selector).first
            if box.count() == 0:
                continue

            box.wait_for(state="visible", timeout=5000)
            box.click(timeout=5000, force=True)

            try:
                box.fill(comment, timeout=3000)
            except Exception:
                page.keyboard.press("Meta+A")
                page.keyboard.press("Backspace")
                page.keyboard.type(comment, delay=18)

            entered = chat_input_value(box)
            if entered is not None and normalized_chat_text(entered) != normalized_chat_text(comment):
                print("[CHAT] Editor did not contain the full proposed message; send cancelled.")
                return "failed"

            for button_selector in send_button_selectors:
                try:
                    btn = page.locator(button_selector).first
                    if btn.count() and btn.is_visible(timeout=1000) and btn.is_enabled(timeout=1000):
                        btn.click(timeout=3000, force=True)
                        return confirm_chat_send(page, box, comment, previous_count)
                except Exception:
                    pass

            page.keyboard.press("Enter")
            return confirm_chat_send(page, box, comment, previous_count)

        except PlaywrightTimeoutError:
            continue

        except Exception as e:
            print(f"[CHAT] {selector} failed: {type(e).__name__}: {e}")
            continue

    print("[CHAT] No visible Twitch chat input found. Login, follower-only, collapsed chat, or selector problem.")
    return "failed"


# =========================
# ENGAGEMENT STATE
# =========================

def register_sent_message(question, transcript_before, send_status="visible"):
    global pending_question, confirmed_send_count

    message_guard.register_confirmed_send(question)
    confirmed_send_count += 1

    pending_question = {
        "question": question,
        "sent_monotonic": time.monotonic(),
        "sent_stream_time": fmt_stream_time(stream_time_seconds()),
        "transcript_before": transcript_before,
        "best_score": 0,
        "best_response": "",
        "best_evidence": "",
        "logged_response": False,
    }

    write_log(
        event_type="sent_message",
        question=question,
        transcript_before=transcript_before,
        response_transcript="",
        engagement_score=0,
        evidence=(
            "visible in Twitch chat"
            if send_status == "visible"
            else "Twitch cleared the editor after submit; chat-line visibility not confirmed"
        ),
    )


def update_engagement_detection(transcript):
    global pending_question, conversation_mode_until, next_send_time, engagement_hit_count

    if not pending_question:
        return None

    elapsed = time.monotonic() - pending_question["sent_monotonic"]

    if elapsed > RESPONSE_WINDOW_SECONDS:
        if not pending_question["logged_response"]:
            write_log(
                event_type="no_detected_response",
                question=pending_question["question"],
                transcript_before=pending_question["transcript_before"],
                response_transcript=pending_question["best_response"],
                engagement_score=pending_question["best_score"],
                evidence=pending_question["best_evidence"] or "expired/no strong response",
            )
            print(f"[ENGAGEMENT] No strong response detected for: {pending_question['question']}")

        pending_question = None
        return None

    # Run heuristic verification
    score, evidence = score_possible_response(
        pending_question["question"],
        transcript,
        elapsed,
    )

    # Avoid extra subscription calls for reaction detection. Only strong, specific
    # overlap is logged; ambiguous cases remain no-response candidates.
    is_hit = score >= 8
    combined_evidence = f"Conservative heuristics ({score}): {evidence}"

    if score > pending_question["best_score"]:
        pending_question["best_score"] = score
        pending_question["best_response"] = transcript
        pending_question["best_evidence"] = combined_evidence

    # If engagement is confirmed by strong message-specific evidence.
    if is_hit and not pending_question["logged_response"]:
        pending_question["logged_response"] = True
        conversation_mode_until = time.monotonic() + 180
        
        # A reaction enables a contextual follow-up at the already scheduled,
        # normal pacing window; it neither accelerates nor delays the cadence.
        print("[ENGAGEMENT HIT] Contextual follow-up enabled for the next normal send window.")

        # Update interaction history queue
        recent_interactions.append({
            "question": pending_question["question"],
            "response": transcript
        })

        write_log(
            event_type="possible_streamer_response",
            question=pending_question["question"],
            transcript_before=pending_question["transcript_before"],
            response_transcript=transcript,
            engagement_score=pending_question["best_score"],
            evidence=combined_evidence,
        )
        engagement_hit_count += 1
        write_hit_note(
            message=pending_question["question"],
            transcript_before=pending_question["transcript_before"],
            response_transcript=transcript,
            engagement_score=pending_question["best_score"],
            evidence=combined_evidence,
        )

        print(f"[ENGAGEMENT HIT] score={pending_question['best_score']} evidence={combined_evidence}")
        print(f"[ENGAGEMENT QUESTION]: {pending_question['question']}")
        print(f"[ENGAGEMENT RESPONSE]: {transcript}")

        return {
            "question": pending_question["question"],
            "response": transcript,
            "score": pending_question["best_score"],
            "evidence": combined_evidence,
        }

    return None


# =========================
# CONNECTION VALIDATION
# =========================

def check_llm_health():
    print("[LLM] Checking ChatGPT-backed Codex login...")
    try:
        checks = ai_doctor(CODEX_BIN, CODEX_MODEL, CODEX_REASONING_EFFORT)
        if not checks.get("codex_cli") or not checks.get("chatgpt_login"):
            raise RuntimeError(checks.get("status_text") or "ChatGPT-authenticated Codex login unavailable")
        if not CODEX_DECISION_SCHEMA.exists():
            raise FileNotFoundError("Codex decision schema is missing")
        print("[LLM] Ready: Codex is logged in using ChatGPT subscription access.")
        return True
    except Exception as e:
        print(f"[LLM] Warning: Startup connection check failed: {e}")
        print("[LLM] Run 'codex login' and choose ChatGPT sign-in, then relaunch.")
        return False


# =========================
# MAIN LOOP
# =========================

def start_bot(duration_seconds=None):
    global next_send_time, pending_question, moderation_paused_until, decision_broker

    ensure_logs()

    if not PROFILE_DIR.exists():
        raise FileNotFoundError(
            f"Twitch profile not found: {PROFILE_DIR}. Set TWITCH_PROFILE_DIR to the Chromium profile folder."
        )
    
    if not check_llm_health():
        raise RuntimeError("ChatGPT subscription preflight failed")

    if AUDIO_SOURCE == "network":
        recorder = NetworkStreamRecorder(TARGET_URL)
    elif AUDIO_SOURCE == "blackhole":
        recorder = BlackHoleRecorder()
    elif AUDIO_SOURCE == "chat":
        recorder = None
        print("[AUDIO] Audio disabled; using visible public Twitch chat context only.")
    else:
        raise ValueError("TWITCH_AUDIO_SOURCE must be network, blackhole, or chat")
    decision_broker = DecisionBroker(DecisionWorker(
        db_path=AUDIT_DB,
        schema_path=CODEX_DECISION_SCHEMA,
        runtime_dir=CODEX_RUNTIME_DIR,
        queue_size=100,
        concurrency=1,
        min_call_interval=float(os.getenv("TWITCH_CODEX_MIN_INTERVAL", "1")),
        max_calls_per_hour=int(os.getenv("TWITCH_CODEX_MAX_CALLS_PER_HOUR", "60")),
        max_calls_per_session=int(os.getenv("TWITCH_CODEX_MAX_CALLS_PER_SESSION", "500")),
        timeout_seconds=LLM_TIMEOUT_SECONDS,
        model=CODEX_MODEL,
        reasoning_effort=CODEX_REASONING_EFFORT,
        codex_bin=CODEX_BIN,
    ))
    decision_broker.start()

    with sync_playwright() as p:
        print("[BROWSER] Launching persistent Chrome Twitch profile...")

        context = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            channel="chrome",
            headless=False,
            no_viewport=True,
            args=["--mute-audio"],
        )

        page = context.new_page()
        page.set_default_timeout(5000)
        page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=30000)
        print("[BROWSER] Waiting for Twitch player/chat to mount...")
        time.sleep(8)

        # The automation browser stays silent. Stream audio is decoded directly
        # from Twitch HLS and never routed through macOS audio devices.
        try:
            page.evaluate("document.querySelectorAll('video').forEach(v => { v.muted = true; v.volume = 0.0; })")
            print("[BROWSER] Automation tab muted; other Mac audio is unaffected.")
        except Exception as e:
            print(f"[BROWSER] Warning: Could not mute automation tab: {e}")

        editor_selector = chat_input_ready(page)
        login_state = twitch_login_state(page)
        if login_state == "logged_in":
            print("[CHAT] Isolated Twitch profile login: ready.")
        elif login_state == "logged_out":
            print("[CHAT] STOPPED: the isolated Twitch profile is logged out. Run 'Open Twitch Bot Login.command', sign in, close that Chrome window, then relaunch.")
            if recorder is not None:
                recorder.close()
            decision_broker.stop()
            write_session_summary()
            return
        else:
            print("[CHAT] Could not prove Twitch login state; sends still require visible confirmation.")
        if editor_selector:
            print(f"[CHAT] Twitch chat editor ready: {editor_selector}")
        else:
            print("[CHAT] WARNING: No enabled chat editor. The bot will not claim sends until Twitch login/chat access is fixed.")

        print(f"[BOT] Monitoring {TARGET_URL}. Engagement logic active.")
        print(
            f"[PACING] min={message_guard.min_interval_seconds}s "
            f"max/10m={message_guard.max_per_ten_minutes} max/hour={message_guard.max_per_hour}"
        )
        print(f"[APPROVAL] Manual approval is {'ON' if MANUAL_APPROVAL else 'OFF'}.")
        print(f"[LOG] CSV: {LOG_CSV}")
        print(f"[LOG] JSONL: {LOG_JSONL}")
        print(f"[LOG] Reaction notes: {HIT_NOTES}")

        last_engagement_context = None
        last_moderation_signal = None
        seen_chat_ids = deque(maxlen=1500)

        try:
            while True:
                loop_started = time.monotonic()

                if duration_seconds and stream_time_seconds() >= duration_seconds:
                    print(f"[BOT] Configured duration reached ({fmt_stream_time(duration_seconds)}).")
                    break

                if decision_broker.worker.db.get_state("stop_requested", False):
                    print("[BOT] Clean stop requested through ./bot ai stop.")
                    break

                try:
                    # Detect current channel from browser URL
                    try:
                        url = page.url
                        match = re.search(r"twitch\.tv/([a-zA-Z0-9_]+)", url)
                        if match:
                            new_channel = match.group(1).lower()
                            # Ignore common non-channel paths
                            if new_channel not in ["directory", "videos", "moderator", "popout", "messages"]:
                                global current_channel
                                if new_channel != current_channel:
                                    print(f"[BOT] Detected channel change: {current_channel} -> {new_channel}")
                                    current_channel = new_channel
                    except Exception as e:
                        print(f"[BOT] Error checking browser URL: {e}")

                    # Keep only the automation browser muted.
                    try:
                        page.evaluate("document.querySelectorAll('video').forEach(v => { v.muted = true; v.volume = 0.0; })")
                    except Exception:
                        pass

                    context_source = "stream_audio"
                    text = ""
                    if recorder is not None:
                        ok = recorder.record_chunk(AUDIO_FILE)
                        if ok:
                            text = transcribe_file(AUDIO_FILE, channel_prompt=current_channel)
                        elif isinstance(recorder, NetworkStreamRecorder):
                            if recorder.unavailable_for(NO_AUDIO_STOP_SECONDS):
                                print(f"[BOT] No live Twitch audio for {NO_AUDIO_STOP_SECONDS}s; treating channel as offline and stopping cleanly.")
                                break
                            if not recorder.has_ever_connected:
                                print("[BOT] Waiting for the target channel to go live; no chat generation or sending while offline.")
                                time.sleep(0.5)
                                continue
                            if recorder.unavailable_for(NO_AUDIO_CHAT_GRACE_SECONDS):
                                print("[BOT] Live audio is reconnecting; pausing chat generation and sends.")
                                time.sleep(0.5)
                                continue

                    if len(text) <= 12 and CHAT_CONTEXT_FALLBACK:
                        if text:
                            print("[WHISPER] Audio transcription was too weak; trying public chat context.")
                        chat_text = collect_public_chat_context(page, seen_chat_ids)
                        if chat_text:
                            context_source = "public_chat"
                            text = chat_text
                            print(f"\n[PUBLIC CHAT CONTEXT]: {text}")

                    if len(text) <= 12:
                        print("[CONTEXT] No useful stream audio or new public chat yet.")
                        time.sleep(0.5)
                        continue

                    recent_transcripts.append({
                        "stream_time": fmt_stream_time(stream_time_seconds()),
                        "text": text,
                        "source": context_source,
                    })

                    if context_source == "stream_audio":
                        print(f"\n[HEARD DIRECT STREAM AUDIO]: {text}")

                    if context_source == "stream_audio":
                        engagement_context = update_engagement_detection(text)
                        if engagement_context:
                            last_engagement_context = engagement_context

                    now = time.monotonic()

                    signal = moderation_signal(page)
                    if signal:
                        moderation_paused_until = max(
                            moderation_paused_until,
                            now + MODERATION_PAUSE_SECONDS,
                        )
                        if signal != last_moderation_signal:
                            last_moderation_signal = signal
                            write_log(event_type="moderation_pause", evidence=signal)
                            print(f"[MODERATION] Auto-send paused: {signal}")

                    if now < moderation_paused_until:
                        remaining = int(moderation_paused_until - now)
                        print(f"[MODERATION] Sending remains paused for {remaining}s.")
                        continue

                    if now < next_send_time:
                        remaining = int(next_send_time - now)
                        print(f"[RATE LIMIT] Waiting {remaining}s before next send.")
                        continue

                    pacing_reason = message_guard.pacing_rejection_reason(now)
                    if pacing_reason:
                        print(f"[RATE LIMIT] Send blocked: {pacing_reason}")
                        continue

                    # Determine if in follow-up mode
                    followup_context = None
                    if last_engagement_context and now < conversation_mode_until:
                        followup_context = last_engagement_context

                    context_items = [
                        item["text"] for item in list(recent_transcripts)[-3:]
                        if item.get("source") == context_source
                    ]
                    generation_context = " ".join(context_items)[-3000:] or text

                    comment = get_vibe_comment(
                        generation_context,
                        followup_context=followup_context,
                        context_source=context_source,
                    )

                    if not comment:
                        # A safe IGNORE still used one subscription-backed local
                        # message. Do not call Sol again on every 10-second audio
                        # chunk while waiting for a worthwhile moment.
                        next_send_time = time.monotonic() + AI_ABSTAIN_BACKOFF_SECONDS
                        continue

                    decision_call_id = decision_call_ids.pop(comment, None)

                    rejection_reason = message_guard.message_rejection_reason(comment)
                    if rejection_reason:
                        write_log(
                            event_type="candidate_rejected",
                            question=comment,
                            transcript_before=generation_context,
                            evidence=rejection_reason,
                        )
                        decision_broker.record_action(decision_call_id, "rejected_local_guard", rejection_reason)
                        print(f"[GUARD] Candidate rejected: {rejection_reason}")
                        next_send_time = time.monotonic() + AI_ABSTAIN_BACKOFF_SECONDS
                        continue

                    if not approve_message(comment):
                        write_log(
                            event_type="manual_rejection",
                            question=comment,
                            transcript_before=generation_context,
                            evidence="operator declined",
                        )
                        decision_broker.record_action(decision_call_id, "rejected_manual", "operator declined")
                        print(f"[APPROVAL] Skipped: {comment}")
                        next_send_time = time.monotonic() + 20
                        continue

                    send_status = send_chat(page, comment)

                    if send_status in {"visible", "accepted_unverified"}:
                        register_sent_message(comment, generation_context, send_status=send_status)
                        decision_broker.record_action(
                            decision_call_id,
                            "twitch_sent" if send_status == "visible" else "twitch_accepted_unverified",
                        )

                        lower_delay = max(60, MIN_SEND_INTERVAL_SECONDS)
                        upper_delay = max(lower_delay, MAX_SEND_INTERVAL_SECONDS)
                        delay = random.randint(lower_delay, upper_delay)
                        next_send_time = time.monotonic() + delay

                        if send_status == "accepted_unverified":
                            print(f"[TWITCH ACCEPTED; CHAT LINE UNVERIFIED]: {comment}")
                        elif followup_context:
                            print(f"[SENT FOLLOW-UP]: {comment}")
                        else:
                            print(f"[SENT]: {comment}")

                        print(f"[NEXT SEND WINDOW]: {delay}s")
                    else:
                        decision_broker.record_action(
                            decision_call_id,
                            "rejected_send_blocked" if send_status == "blocked" else "rejected_send_failed",
                            "Twitch blocked the send" if send_status == "blocked" else "editor did not clear and message did not appear",
                        )
                        write_log(
                            event_type="send_blocked" if send_status == "blocked" else "send_failed",
                            question=comment,
                            transcript_before=generation_context,
                            evidence=(
                                "Twitch moderation/login state blocked the send"
                                if send_status == "blocked"
                                else "editor did not clear and message did not appear in visible chat"
                            ),
                        )
                        next_send_time = time.monotonic() + SEND_FAILURE_BACKOFF_SECONDS
                        print(f"[SEND FAILED; {SEND_FAILURE_BACKOFF_SECONDS}s BACKOFF]: {comment}")

                except KeyboardInterrupt:
                    raise

                except Exception as e:
                    print(f"[LOOP] Recoverable error: {type(e).__name__}: {e}")
                    time.sleep(1)

                finally:
                    with suppress(FileNotFoundError):
                        os.remove(AUDIO_FILE)

                    elapsed = time.monotonic() - loop_started
                    print(f"[LOOP] Cycle complete in {elapsed:.1f}s")

        finally:
            if recorder is not None:
                recorder.close()
            if decision_broker is not None:
                decision_broker.stop()
            write_session_summary()
            print(
                f"[SESSION SUMMARY] confirmed sends={confirmed_send_count}; "
                f"likely reactions={engagement_hit_count}; notes={HIT_NOTES}"
            )
            with suppress(Exception):
                context.close()


if __name__ == "__main__":
    start_bot()
