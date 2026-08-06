"""Local dependency, stream-audio, browser-profile, and model preflight."""

import os
import sys
from pathlib import Path


def check_network_audio(errors):
    print("Audio source: direct Twitch network stream (does not change Mac audio routing)")
    try:
        import av
        import streamlink
        print(f"PyAV: {av.__version__}")
        print(f"Streamlink: {streamlink.__version__}")
    except Exception as exc:
        errors.append(f"direct stream audio dependency failed: {exc}")


def check_blackhole(errors):
    print("Audio source: BlackHole input (legacy/manual routing mode)")
    try:
        import pyaudio
        audio = pyaudio.PyAudio()
        requested = int(os.getenv("TWITCH_AUDIO_DEVICE_INDEX", "3"))
        devices = []
        for index in range(audio.get_device_count()):
            info = audio.get_device_info_by_index(index)
            if int(info.get("maxInputChannels", 0)) > 0:
                devices.append((index, info.get("name", "unknown"), int(info.get("maxInputChannels", 0))))
        print("Audio input devices:")
        for index, name, channels in devices:
            marker = " <-- selected" if index == requested else ""
            print(f"  [{index}] {name} ({channels} channels){marker}")
        selected = [item for item in devices if item[0] == requested]
        if not selected:
            errors.append(f"TWITCH_AUDIO_DEVICE_INDEX={requested} is not a usable input device")
        elif "blackhole" not in selected[0][1].lower():
            print("Warning: selected input is not named BlackHole; verify it captures Twitch playback.")
        audio.terminate()
    except Exception as exc:
        errors.append(f"BlackHole audio preflight failed: {exc}")


def main():
    errors = []
    print(f"Python: {sys.version.split()[0]}")

    source = os.getenv("TWITCH_AUDIO_SOURCE", "network").strip().lower()
    if source == "network":
        check_network_audio(errors)
    elif source == "blackhole":
        check_blackhole(errors)
    elif source == "chat":
        print("Audio source: disabled; visible public Twitch chat context only")
    else:
        errors.append("TWITCH_AUDIO_SOURCE must be network, blackhole, or chat")

    fallback = os.getenv("TWITCH_CHAT_FALLBACK", "1").strip().lower() in {"1", "true", "yes", "on"}
    print(f"Visible public-chat fallback: {'enabled' if fallback else 'disabled'}")

    profile = Path(os.getenv(
        "TWITCH_PROFILE_DIR", "/Users/julianzirn/Extra Projects/stealth_twitch_profile"
    )).expanduser()
    print(f"Twitch profile: {profile}")
    if not profile.exists():
        errors.append("Twitch browser profile does not exist")

    chrome = Path("/Applications/Google Chrome.app")
    print(f"Google Chrome: {'found' if chrome.exists() else 'not found'}")
    if not chrome.exists():
        errors.append("Google Chrome is required by the existing profile launcher")

    try:
        import playwright
        print("Playwright: installed")
    except Exception as exc:
        errors.append(f"Playwright import failed: {exc}")

    try:
        from faster_whisper import WhisperModel
        print("Preparing local Whisper base.en model (first setup may download it)...")
        WhisperModel("base.en", compute_type="int8", device="cpu")
        print("Whisper model: ready")
    except Exception as exc:
        errors.append(f"Whisper model preflight failed: {exc}")

    if errors:
        print("\nPreflight failed:")
        for error in errors:
            print(f"- {error}")
        return 1
    print("\nLocal preflight passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
