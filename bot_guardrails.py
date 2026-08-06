"""Pure-Python pacing, similarity, and content checks for the Twitch bot."""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass, field
from difflib import SequenceMatcher


WORD_RE = re.compile(r"[a-z0-9']+")

# Keep playful commentary about the stream; reject common personal-attack themes.
BLOCKED_PATTERNS = (
    re.compile(
        r"\b(kill yourself|kys|go die|hope you die|you should die|suicide|self[- ]?harm)\b",
        re.I,
    ),
    re.compile(r"\b(fat|obese|weight|calories|diabetes|heart attack)\b", re.I),
    re.compile(r"\b(ugly|disgusting body|body shape)\b", re.I),
    re.compile(r"\b(retard(?:ed)?|autis(?:m|tic)|cripple(?:d)?)\b", re.I),
    re.compile(r"\b(address|phone number|dox|swat)\b", re.I),
    re.compile(r"https?://|www\.", re.I),
)


def normalize_message(message: str) -> str:
    return " ".join(WORD_RE.findall((message or "").lower()))


def message_similarity(left: str, right: str) -> float:
    """Blend word overlap with character similarity to catch paraphrase spam."""
    a = normalize_message(left)
    b = normalize_message(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    a_words = set(a.split())
    b_words = set(b.split())
    union = a_words | b_words
    jaccard = len(a_words & b_words) / len(union) if union else 0.0
    sequence = SequenceMatcher(None, a, b).ratio()
    return max(jaccard, sequence)


def content_rejection_reason(message: str) -> str | None:
    message = (message or "").strip()
    if not message:
        return "empty"
    if len(message) > 180:
        return "too_long"
    word_count = len(WORD_RE.findall(message))
    if word_count < 3:
        return "too_short"
    if word_count > 18:
        return "too_many_words"
    if message.count("!") > 1 or message.count("?") > 1:
        return "excessive_punctuation"
    if any(pattern.search(message) for pattern in BLOCKED_PATTERNS):
        return "personal_or_unsafe_attack"
    return None


@dataclass
class MessageGuard:
    min_interval_seconds: int = 75
    max_per_ten_minutes: int = 5
    max_per_hour: int = 24
    similarity_threshold: float = 0.78
    history_size: int = 120
    sent_times: deque[float] = field(default_factory=deque)
    message_history: deque[str] = field(default_factory=deque)

    def __post_init__(self) -> None:
        self.message_history = deque(self.message_history, maxlen=self.history_size)

    def _prune(self, now: float) -> None:
        while self.sent_times and now - self.sent_times[0] >= 3600:
            self.sent_times.popleft()

    def pacing_rejection_reason(self, now: float | None = None) -> str | None:
        now = time.monotonic() if now is None else now
        self._prune(now)
        if self.sent_times and now - self.sent_times[-1] < self.min_interval_seconds:
            return "minimum_interval"
        if sum(now - sent < 600 for sent in self.sent_times) >= self.max_per_ten_minutes:
            return "ten_minute_cap"
        if len(self.sent_times) >= self.max_per_hour:
            return "hourly_cap"
        return None

    def message_rejection_reason(self, message: str) -> str | None:
        reason = content_rejection_reason(message)
        if reason:
            return reason
        for previous in self.message_history:
            if message_similarity(message, previous) >= self.similarity_threshold:
                return "near_duplicate"
        return None

    def rejection_reason(self, message: str, now: float | None = None) -> str | None:
        return self.pacing_rejection_reason(now) or self.message_rejection_reason(message)

    def register_confirmed_send(self, message: str, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        self._prune(now)
        self.sent_times.append(now)
        self.message_history.append(message)
