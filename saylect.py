"""SayLect - select text anywhere, press a hotkey, hear it spoken.

Select text in any application, press Ctrl+Shift+Space and SayLect reads it
aloud. Press the hotkey again while it is talking to stop. Runs from the tray.
"""
import asyncio
import ctypes
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import uuid
from collections import deque
from ctypes import wintypes
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from itertools import count
from pathlib import Path
from queue import Empty, Full, Queue

# Under pythonw.exe there is no console; give libraries a sink so prints/tqdm
# never raise on a None stream.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

import numpy as np
import pyperclip
import sounddevice as sd
import pystray
from PIL import Image, ImageDraw
from supertonic import TTS
from langdetect import DetectorFactory, detect_langs
from windows_hotkey import Hotkey, copy_keys_released, send_copy, user32, wait_for_copy_keys

DetectorFactory.seed = 0  # make langdetect deterministic

APP_NAME = "SayLect"
APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "saylect.log"
MAIN_SCRIPT = APP_DIR / "saylect.py"

HOTKEY = "ctrl+shift+space"
HOTKEY_LABEL = "Ctrl+Shift+Space"
SAMPLE_RATE = 44100
MAX_CHARS = 32000
SPEECH_CHUNK_CHARS = 700
MULTILINGUAL_CHUNK_CHARS = 140
JENNY_CHUNK_CHARS = 1400
JENNY_VOICE = "en-US-JennyNeural"
KOKORO_CHUNK_CHARS = 300
KOKORO_SAMPLE_RATE = 24000
PLAYBACK_PREFILL_WAIT = 0.25
OFFLINE_SYNTHESIS_HEADROOM = 2.5
EDGE_SAMPLE_RATE = 24000
EDGE_TIMEOUT = 18
EDGE_RETRY_DELAY = 60

VOICES = ["F1", "F2", "F3", "F4", "F5", "M1", "M2", "M3", "M4", "M5"]
EDGE_VOICES = [
    ("Ava", "en-US-AvaMultilingualNeural"),
    ("Andrew", "en-US-AndrewMultilingualNeural"),
    ("Emma", "en-US-EmmaMultilingualNeural"),
    ("Brian", "en-US-BrianMultilingualNeural"),
    ("Jenny (English)", JENNY_VOICE),
]
KOKORO_VOICES = [
    ("Heart (American)", 3),
    ("Bella (American)", 2),
    ("Michael (American)", 16),
    ("Emma (British)", 21),
    ("George (British)", 26),
]
SPEED_OPTIONS = [("Slower", 0.85), ("Normal", 1.05), ("Faster", 1.3), ("Fastest", 1.6)]
QUALITY_OPTIONS = [("Fast", 4), ("Balanced", 6), ("Best", 8)]  # label -> synth steps

# Supertonic-3's 31 supported languages (code -> display name). "na" is a
# generic fallback the model uses for anything outside this set.
LANGUAGES = {
    "en": "English", "ar": "Arabic", "bg": "Bulgarian", "hr": "Croatian",
    "cs": "Czech", "da": "Danish", "nl": "Dutch", "et": "Estonian",
    "fi": "Finnish", "fr": "French", "de": "German", "el": "Greek",
    "hi": "Hindi", "hu": "Hungarian", "id": "Indonesian", "it": "Italian",
    "ja": "Japanese", "ko": "Korean", "lv": "Latvian", "lt": "Lithuanian",
    "pl": "Polish", "pt": "Portuguese", "ro": "Romanian", "ru": "Russian",
    "sk": "Slovak", "sl": "Slovenian", "es": "Spanish", "sv": "Swedish",
    "tr": "Turkish", "uk": "Ukrainian", "vi": "Vietnamese",
}
LANG_SETTINGS = {"auto", "na"} | set(LANGUAGES)
MIN_DETECT_CHARS = 12        # shorter text is too ambiguous to detect reliably
MIN_DETECT_CONFIDENCE = 0.90  # below this, fall back to the generic "na" mode

DEFAULT_CONFIG = {"voice": "F1", "speed": 1.05, "lang": "auto",
                  "total_steps": 6, "gpu": True, "speech_mode": "edge",
                  "edge_voice": EDGE_VOICES[0][1], "read_opencode": False,
                  "kokoro_voice": KOKORO_VOICES[0][1]}

logging.basicConfig(
    filename=str(LOG_PATH), filemode="a", level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(APP_NAME)


def _log_uncaught(exc_type, exc, tb):
    log.error("uncaught exception", exc_info=(exc_type, exc, tb))


sys.excepthook = _log_uncaught


# --- configuration ---------------------------------------------------------
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    existed = CONFIG_PATH.exists()
    if existed:
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            log.exception("could not read config; using defaults")
    if cfg.get("voice") not in VOICES:
        cfg["voice"] = DEFAULT_CONFIG["voice"]
    if cfg.get("speech_mode") not in ("edge", "offline", "kokoro"):
        cfg["speech_mode"] = DEFAULT_CONFIG["speech_mode"]
    if not any(cfg.get("edge_voice") == voice for _, voice in EDGE_VOICES):
        cfg["edge_voice"] = DEFAULT_CONFIG["edge_voice"]
    if type(cfg["kokoro_voice"]) is not int or not any(
            cfg["kokoro_voice"] == voice for _, voice in KOKORO_VOICES):
        cfg["kokoro_voice"] = DEFAULT_CONFIG["kokoro_voice"]
    if cfg.get("lang") not in LANG_SETTINGS:
        cfg["lang"] = "auto"
    try:
        cfg["total_steps"] = max(1, min(100, int(cfg.get("total_steps", 6))))
    except (TypeError, ValueError):
        cfg["total_steps"] = 6
    cfg["gpu"] = bool(cfg.get("gpu", True))
    cfg["read_opencode"] = cfg.get("read_opencode") is True
    if not existed:
        _write_config(cfg)
    return cfg


def _write_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    except Exception:
        log.exception("could not write config")


def save_config():
    _write_config(config)


config = load_config()


# --- shared state ----------------------------------------------------------
engine = None
engine_ready = threading.Event()
offline_ready = False
_kokoro = {}
_kokoro_lock = threading.Lock()
_edge_retry_after = 0.0
voice_styles = {}
icon = None

_job_seq = count(1)
_state_lock = threading.Lock()
_active_job = 0
_last_trigger = 0.0
_opencode_queue = deque(maxlen=5)


# --- tray icon -------------------------------------------------------------
ICON_COLORS = {
    "loading": (150, 150, 158),
    "idle": (90, 150, 235),
    "busy": (235, 175, 45),
    "speaking": (70, 190, 110),
}
STATE_TITLE = {
    "loading": f"{APP_NAME} - loading engine...",
    "idle": f"{APP_NAME} - ready ({HOTKEY_LABEL})",
    "busy": f"{APP_NAME} - working...",
    "speaking": f"{APP_NAME} - speaking (press {HOTKEY_LABEL} to stop)",
}
_icon_images = {}


def make_icon(color):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle([11, 26, 22, 38], fill=color)
    d.polygon([(22, 26), (36, 12), (36, 52), (22, 38)], fill=color)
    for r in (8, 14):
        d.arc([40 - r, 32 - r, 40 + r, 32 + r], start=-55, end=55, fill=color, width=5)
    return img


def set_state(state):
    if icon is None:
        return
    try:
        if state not in _icon_images:
            _icon_images[state] = make_icon(ICON_COLORS[state])
        icon.icon = _icon_images[state]
        icon.title = STATE_TITLE[state]
    except Exception:
        log.exception("icon update failed")


def notify(message):
    log.info("notify: %s", message)
    try:
        if icon is not None:
            icon.notify(message, APP_NAME)
    except Exception:
        log.exception("notify failed")


# --- engine ----------------------------------------------------------------
def apply_provider_preference():
    """Tell Supertonic's loader which ONNX execution providers to prefer.

    The loader filters this list against the providers actually available and
    falls back to CPU on its own, so an unusable GPU never breaks startup.
    """
    try:
        import supertonic.loader as st_loader
        if config.get("gpu", True):
            providers = ["DmlExecutionProvider", "CPUExecutionProvider"]
        else:
            providers = ["CPUExecutionProvider"]
        st_loader.DEFAULT_ONNX_PROVIDERS = providers
        log.info("ONNX provider preference: %s", providers)
    except Exception:
        log.exception("could not set ONNX provider preference")


def warmup():
    """Run a couple of throwaway synthesis passes so the first real request
    is fast. DirectML compiles GPU shaders on its first inferences; doing that
    at startup keeps the cost off the user's first hotkey press.
    """
    try:
        t0 = time.monotonic()
        for _ in range(2):
            engine.synthesize(text="Warming up.",
                              voice_style=get_style(config["voice"]),
                              speed=1.05, lang="en")
        log.info("warmup done in %.1fs", time.monotonic() - t0)
    except Exception:
        log.exception("warmup synthesis failed")


def load_engine():
    global engine, offline_ready
    try:
        apply_provider_preference()
        log.info("loading Supertonic engine...")
        engine = TTS(auto_download=True)
        get_style(config["voice"])
        warmup()
        offline_ready = True
        log.info("offline engine ready")
    except Exception:
        log.exception("engine failed to load")
        notify("Could not load Supertonic. Offline speech is unavailable; see saylect.log.")


def get_style(voice):
    style = voice_styles.get(voice)
    if style is None:
        style = engine.get_voice_style(voice_name=voice)
        voice_styles[voice] = style
    return style


# --- clipboard / selection -------------------------------------------------
def read_clipboard():
    try:
        return (pyperclip.paste() or "").strip()
    except Exception:
        log.exception("clipboard read failed")
        return ""


def grab_selection(job):
    """Copy the active selection out of the focused app with Ctrl+C."""
    foreground = user32.GetForegroundWindow()
    if not foreground or not wait_for_copy_keys(foreground, lambda: _active_job != job):
        return ""
    saved = None
    try:
        saved = pyperclip.paste()
    except Exception:
        pass
    # A null-free random marker: the clipboard round-trip preserves it exactly,
    # so we can poll until the focused app replaces it with the copied text.
    marker = "saylect-no-selection-" + uuid.uuid4().hex
    marker_set = True
    try:
        pyperclip.copy(marker)
    except Exception:
        marker_set = False
        log.exception("clipboard write failed")
    try:
        if (_active_job != job or user32.GetForegroundWindow() != foreground
                or not copy_keys_released()):
            return ""
        try:
            send_copy()
        except OSError:
            log.exception("failed to send Ctrl+C")
            return ""
        deadline = time.monotonic() + 1.5
        while _active_job == job and time.monotonic() < deadline:
            time.sleep(0.04)
            try:
                current = pyperclip.paste()
            except Exception:
                continue
            if current and (not marker_set or current != marker):
                return current.strip()
        return ""
    finally:
        if saved is not None and saved != marker:
            try:
                pyperclip.copy(saved)
            except Exception:
                pass


# --- speech ----------------------------------------------------------------
def detect_language(text):
    """Best-effort Supertonic language code for text, or 'na' when unsure."""
    sample = text.strip()
    if len(sample) < MIN_DETECT_CHARS:
        return "na"
    try:
        guesses = detect_langs(sample)
    except Exception:
        return "na"
    if guesses:
        top = guesses[0]
        code = top.lang.split("-")[0]
        if top.prob >= MIN_DETECT_CONFIDENCE and code in LANGUAGES:
            return code
    return "na"


def resolve_language(text):
    """Turn the 'lang' setting into a concrete code for this piece of text."""
    setting = config.get("lang", "auto")
    if setting == "auto":
        return detect_language(text)
    if setting in LANGUAGES or setting == "na":
        return setting
    return "na"


def synthesize_offline(text):
    if not offline_ready:
        raise RuntimeError("The Supertonic offline engine is unavailable. See saylect.log.")
    lang = resolve_language(text)
    steps = int(config.get("total_steps", 6))
    log.info("language: %s (setting=%s) steps=%d", lang, config.get("lang"), steps)
    wav, _ = engine.synthesize(
        text=text,
        voice_style=get_style(config["voice"]),
        total_steps=steps,
        speed=float(config.get("speed", 1.05)),
        lang=lang,
    )
    return np.ascontiguousarray(np.squeeze(np.asarray(wav)).astype(np.float32))


def synthesize_kokoro(text, voice, speed):
    language = "en" if voice in (21, 26) else "en-us"
    # Selections and forced chunk breaks don't always end with punctuation.
    # Give Kokoro a sentence ending so it can finish the last word naturally.
    text = text.rstrip()
    if not re.search(r"""[.!?…]["'”’)\]]*$""", text):
        text += "."
    with _kokoro_lock:
        if language not in _kokoro:
            from kokoro_engine import load_model

            notify("Loading Kokoro. First use may download the voice model.")
            _kokoro[language] = load_model(language)
        audio = _kokoro[language].generate(text, sid=voice, speed=speed)
    samples = np.asarray(audio.samples, dtype=np.float32)
    if not samples.size:
        raise RuntimeError("Kokoro returned no audio.")
    log.info("Kokoro speech synthesized with speaker %d", voice)
    return samples, audio.sample_rate


async def fetch_edge_audio(text, voice, rate, timeout=EDGE_TIMEOUT):
    import edge_tts

    audio = bytearray()
    async with asyncio.timeout(timeout):
        request = edge_tts.Communicate(
            text, voice, rate=rate, connect_timeout=5, receive_timeout=12)
        async for chunk in request.stream():
            if chunk["type"] == "audio":
                audio.extend(chunk["data"])
    if not audio:
        raise RuntimeError("Edge returned no audio")
    return bytes(audio)


def synthesize_edge(text, timeout=EDGE_TIMEOUT):
    import miniaudio

    rate = round((float(config["speed"]) - 1) * 100)
    mp3 = asyncio.run(fetch_edge_audio(text, config["edge_voice"], f"{rate:+d}%", timeout))
    decoded = miniaudio.decode(mp3, output_format=miniaudio.SampleFormat.FLOAT32,
                               nchannels=1, sample_rate=EDGE_SAMPLE_RATE)
    if not decoded.num_frames:
        raise RuntimeError("Edge returned empty audio")
    return np.frombuffer(decoded.samples, dtype=np.float32)


def synthesize(text, edge_timeout=EDGE_TIMEOUT):
    global _edge_retry_after
    if config["speech_mode"] == "edge" and time.monotonic() >= _edge_retry_after:
        try:
            audio = synthesize_edge(text, edge_timeout)
            log.info("Edge speech synthesized with %s", config["edge_voice"])
            return audio, EDGE_SAMPLE_RATE
        except Exception as exc:
            log.warning("Edge speech failed (%s); using Supertonic", type(exc).__name__)
            # Skip the online attempt for subsequent selections during an outage.
            # If offline speech is unavailable, let the next request try Edge again.
            if offline_ready:
                if not isinstance(exc, TimeoutError) or edge_timeout >= EDGE_TIMEOUT:
                    _edge_retry_after = time.monotonic() + EDGE_RETRY_DELAY
                    notify("Edge speech is unavailable. Using the offline voice.")
                else:
                    log.info("Edge missed the playback deadline; continuing offline for this reply")
    return synthesize_offline(text), SAMPLE_RATE


def speech_chunks(text, limit=SPEECH_CHUNK_CHARS):
    """Keep each request short, preferring paragraph and sentence boundaries."""
    text = text.strip()
    while len(text) > limit:
        window = text[:limit + 1]
        cut = 0
        for pattern in (r"\n[ \t]*\n|[.!?][\"'”’)\]]*(?=\s)|[。！？][」』）”’]*",
                        r"[,;:][\"'”’)\]]*(?=\s)|[，；：、]", r"\s"):
            boundaries = [match.end() for match in re.finditer(pattern, window)
                          if 0 < match.end() <= limit]
            if boundaries:
                cut = boundaries[-1]
                break
        cut = cut or limit
        yield text[:cut].rstrip()
        text = text[cut:].lstrip()
    if text:
        yield text


def speech_chunk_limit(offline_only, edge_voice):
    if not offline_only:
        if edge_voice == JENNY_VOICE:
            return JENNY_CHUNK_CHARS
        if "Multilingual" in edge_voice:
            return MULTILINGUAL_CHUNK_CHARS
    return SPEECH_CHUNK_CHARS


def _prepare_chunk(audio, sample_rate, output_rate=SAMPLE_RATE, *, final=False):
    """Reduce synthesized padding without cutting the natural pause entirely."""
    if sample_rate != output_rate:
        import miniaudio

        fmt = miniaudio.SampleFormat.FLOAT32
        audio = np.frombuffer(miniaudio.convert_frames(
            fmt, 1, sample_rate, audio.tobytes(), fmt, 1, output_rate), dtype=np.float32)
    if audio.size:
        level = min(0.001, float(np.max(np.abs(audio))) * 0.01)
        audible = np.flatnonzero(np.abs(audio) > level)
        if audible.size:
            pad = int(0.035 * output_rate)
            start = max(0, audible[0] - pad)
            end = len(audio) if final else min(len(audio), audible[-1] + pad + 1)
            trim_start, trim_end = start > 0, end < len(audio)
            audio = audio[start:end]
            # Fade only the quiet margin, not speech, to avoid clicks at joins.
            if pad and (trim_start or trim_end):
                audio = audio.copy()
                fade = np.linspace(0, 1, pad, dtype=np.float32)
                if trim_start:
                    audio[:pad] *= fade
                if trim_end:
                    audio[-pad:] *= fade[::-1]
    if final:
        # Keep the full synthesized tail and give the device time to drain.
        audio = np.concatenate((audio, np.zeros(int(0.12 * output_rate), dtype=np.float32)))
    return audio


def _play_chunks(job, chunks, offline_only, local_synth=None, output_rate=SAMPLE_RATE):
    """Synthesize serially into a small buffer and keep one output stream open."""
    buffer = Queue(maxsize=2)
    finished = threading.Event()
    first_ready = threading.Event()
    prefill_ready = threading.Event()
    produced = 0
    first_chunk_slow = False
    frames_buffered = 0
    frames_played = 0
    underrun_frames = 0
    synthesis_error = None
    current = None
    offset = 0
    stream = None
    end_pending = False

    def callback(outdata, frames, _time, _status):
        nonlocal current, offset, frames_played, underrun_frames, end_pending
        outdata.fill(0)
        if _active_job != job:
            raise sd.CallbackAbort
        if end_pending:
            raise sd.CallbackStop
        written = 0
        while written < frames:
            if current is None:
                try:
                    current = buffer.get_nowait()
                except Empty:
                    underrun_frames += frames - written
                    return
                if current is None:
                    # Submit this entire device buffer before signaling stop.
                    end_pending = True
                    return
                offset = 0
            size = min(frames - written, len(current) - offset)
            outdata[written:written + size, 0] = current[offset:offset + size]
            written += size
            offset += size
            frames_played += size
            if offset == len(current):
                current = None

    def enqueue(item):
        while _active_job == job and not finished.is_set():
            try:
                buffer.put(item, timeout=0.1)
                return True
            except Full:
                pass
        return False

    def produce():
        nonlocal offline_only, produced, first_chunk_slow, frames_buffered, synthesis_error
        try:
            remaining_chunks = iter(chunks)
            chunk = next(remaining_chunks, None)
            while chunk is not None:
                if _active_job != job or finished.is_set():
                    return
                following = next(remaining_chunks, None)
                started = time.monotonic()
                if local_synth is not None:
                    audio, sample_rate = local_synth(chunk)
                elif offline_only:
                    audio, sample_rate = synthesize_offline(chunk), SAMPLE_RATE
                else:
                    timeout = EDGE_TIMEOUT
                    if produced and offline_ready:
                        remaining = (frames_buffered - frames_played) / output_rate
                        # Leave the local voice time to render before the
                        # audio already queued runs out.
                        timeout = min(timeout, max(0, remaining - OFFLINE_SYNTHESIS_HEADROOM))
                    if timeout:
                        audio, sample_rate = synthesize(chunk, timeout)
                    else:
                        log.info("job %d: low audio buffer; continuing offline", job)
                        audio, sample_rate = synthesize_offline(chunk), SAMPLE_RATE
                    offline_only = sample_rate == SAMPLE_RATE
                audio = _prepare_chunk(audio, sample_rate, output_rate, final=following is None)
                if not enqueue(audio):
                    return
                frames_buffered += len(audio)
                log.info("job %d: buffered %.1fs of audio", job, len(audio) / output_rate)
                produced += 1
                if produced == 1 and local_synth is not None:
                    first_chunk_slow = time.monotonic() - started > len(audio) / output_rate
                first_ready.set()
                if produced == 2:
                    prefill_ready.set()
                chunk = following
        except Exception as exc:
            synthesis_error = exc
        finally:
            first_ready.set()
            prefill_ready.set()
            enqueue(None)

    threading.Thread(target=produce, name="speech-synthesis", daemon=True).start()
    try:
        while not first_ready.wait(0.1):
            if _active_job != job:
                return
        if produced:
            # Give a fast second chunk time to buffer, but don't hold speech
            # for the full duration of a second network request.
            if first_chunk_slow:
                # Kokoro can run slower than playback. Buffer a second chunk
                # when needed so the first join doesn't run out of audio.
                while not prefill_ready.wait(0.1):
                    if _active_job != job:
                        return
            else:
                prefill_ready.wait(PLAYBACK_PREFILL_WAIT)
            with _state_lock:
                if _active_job != job:
                    return
                stream = sd.OutputStream(samplerate=output_rate, channels=1, dtype="float32",
                                         callback=callback, finished_callback=finished.set)
                stream.start()
                set_state("speaking")
            while _active_job == job and not finished.wait(0.1):
                pass
        if _active_job == job and synthesis_error is not None:
            raise synthesis_error
    finally:
        finished.set()
        if stream is not None:
            stream.close()
        if underrun_frames:
            log.info("job %d: playback waited %.2fs for synthesis",
                     job, underrun_frames / output_rate)


def is_busy():
    with _state_lock:
        return _active_job != 0


def stop_speech():
    global _active_job
    with _state_lock:
        _active_job = 0
        _opencode_queue.clear()
        try:
            sd.stop()
        except Exception:
            log.exception("sd.stop failed")
        set_state("idle")


def trigger(source):
    """Entry point for the hotkey and the tray menu. source: selection|clipboard."""
    global _last_trigger, _active_job
    now = time.monotonic()
    if now - _last_trigger < 0.2:  # debounce key auto-repeat
        return
    _last_trigger = now
    if not engine_ready.is_set():
        notify("Still loading the speech engine - try again in a moment.")
        return
    if is_busy():
        log.info("stop (hotkey toggle)")
        stop_speech()
        return
    job = next(_job_seq)
    with _state_lock:
        if _active_job:
            return
        _active_job = job
    threading.Thread(target=_run_job, args=(job, source), daemon=True).start()


def _run_job(job, source, text=None):
    global _active_job
    try:
        log.info("job %d start (%s)", job, source)
        with _state_lock:
            if _active_job != job:
                return
            set_state("busy")
        if text is None:
            text = grab_selection(job) if source == "selection" else read_clipboard()
        if _active_job != job:
            return
        if not text:
            log.info("job %d: no text", job)
            notify("No text selected." if source == "selection"
                   else "The clipboard is empty.")
            return
        if len(text) > MAX_CHARS:
            text = text[:MAX_CHARS]
            notify(f"That is a lot of text - reading the first {MAX_CHARS} characters.")
        log.info("job %d: synthesizing %d chars", job, len(text))
        mode = config["speech_mode"]
        if mode == "kokoro":
            synth = partial(synthesize_kokoro, voice=config["kokoro_voice"],
                            speed=float(config["speed"]))
            output_rate = KOKORO_SAMPLE_RATE
            try:
                sd.check_output_settings(samplerate=output_rate, channels=1, dtype="float32")
            except sd.PortAudioError:
                output_rate = SAMPLE_RATE
            _play_chunks(job, speech_chunks(text, KOKORO_CHUNK_CHARS),
                         offline_only=True, local_synth=synth, output_rate=output_rate)
        else:
            offline_only = mode == "offline"
            limit = speech_chunk_limit(offline_only, config["edge_voice"])
            _play_chunks(job, speech_chunks(text, limit), offline_only)
    except Exception as exc:
        log.exception("speech job failed")
        notify(f"Something went wrong: {exc}")
    finally:
        with _state_lock:
            if _active_job == job:
                _active_job = 0
                set_state("idle")
                _start_opencode_job()


# --- OpenCode bridge -------------------------------------------------------
_opencode_server = None


def _opencode_endpoint_path():
    return Path(os.environ["LOCALAPPDATA"]) / "SayLect" / "opencode.json"


def _start_opencode_job():
    """Start a queued reply while holding _state_lock."""
    global _active_job
    if not _active_job and _opencode_queue and config["read_opencode"]:
        _active_job = next(_job_seq)
        threading.Thread(target=_run_job, args=(_active_job, "opencode",
                                                _opencode_queue.popleft()),
                         daemon=True).start()


class _OpenCodeHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(2)
        super().setup()

    def log_message(self, *_args):
        pass

    def do_POST(self):
        status = self.receive_reply()
        self.send_response(status)
        self.end_headers()

    def receive_reply(self):
        auth = self.headers.get("Authorization", "").encode("utf-8")
        if self.path != "/reply" or not secrets.compare_digest(auth, self.server.auth):
            return 404
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4 * MAX_CHARS:
                return 413
            text = self.rfile.read(length).decode("utf-8").strip()
        except (ValueError, OSError):
            return 400
        if not text or len(text) > MAX_CHARS:
            return 400
        with _state_lock:
            if not config["read_opencode"] or not engine_ready.is_set():
                return 503
            _opencode_queue.append(text)
            _start_opencode_job()
        return 202


def publish_opencode_endpoint():
    global _opencode_server
    path = _opencode_endpoint_path()
    if not config["read_opencode"]:
        path.unlink(missing_ok=True)
        return
    if _opencode_server is None:
        _opencode_server = HTTPServer(("127.0.0.1", 0), _OpenCodeHandler)
        _opencode_server.auth = f"Bearer {secrets.token_urlsafe(32)}".encode("ascii")
        threading.Thread(target=_opencode_server.serve_forever, daemon=True).start()
    else:
        _opencode_server.auth = f"Bearer {secrets.token_urlsafe(32)}".encode("ascii")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({"port": _opencode_server.server_port,
                                "authorization": _opencode_server.auth.decode("ascii")}),
                    encoding="utf-8")
    temp.replace(path)


def toggle_opencode(_icon, _item):
    with _state_lock:
        config["read_opencode"] = not config["read_opencode"]
        _opencode_queue.clear()
    try:
        publish_opencode_endpoint()
    except OSError:
        log.exception("could not update the OpenCode bridge")
        config["read_opencode"] = False
        notify("Could not update the OpenCode bridge. See saylect.log.")
    else:
        if config["read_opencode"]:
            notify("OpenCode replies will use your selected speech engine. "
                   "Edge mode sends reply text to Microsoft.")
    save_config()


def opencode_enabled(_item):
    return config["read_opencode"]


# --- start with Windows ----------------------------------------------------
def pythonw_path():
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    return candidate if candidate.exists() else exe


def startup_file():
    return (Path(os.environ["APPDATA"]) / "Microsoft" / "Windows"
            / "Start Menu" / "Programs" / "Startup" / f"{APP_NAME}.vbs")


def autostart_enabled(_item=None):
    try:
        return startup_file().exists()
    except Exception:
        return False


def toggle_autostart(_icon, _item):
    path = startup_file()
    try:
        if path.exists():
            path.unlink()
            notify("Removed from Windows startup.")
        else:
            cmd = f'"{pythonw_path()}" "{MAIN_SCRIPT}"'
            vbs = ('Set sh = CreateObject("WScript.Shell")\r\n'
                   f'sh.Run "{cmd.replace(chr(34), chr(34) * 2)}", 0, False\r\n')
            path.write_text(vbs, encoding="utf-8")
            notify(f"{APP_NAME} will now start with Windows.")
    except Exception as exc:
        log.exception("toggle autostart failed")
        notify(f"Could not change the startup setting: {exc}")


# --- tray menu -------------------------------------------------------------
def select_voice(voice, _icon, _item):
    config["voice"] = voice
    config["speech_mode"] = "offline"
    save_config()
    if offline_ready:
        try:
            get_style(voice)
        except Exception:
            log.exception("could not load voice %s", voice)
    notify(f"Offline voice set to {voice}.")


def voice_checked(voice, _item):
    return config.get("voice") == voice


def select_speech_mode(mode, _icon, _item):
    config["speech_mode"] = mode
    save_config()


def speech_mode_checked(mode, _item):
    return config["speech_mode"] == mode


def select_edge_voice(voice, _icon, _item):
    global _edge_retry_after
    config["edge_voice"] = voice
    config["speech_mode"] = "edge"
    _edge_retry_after = 0.0
    save_config()


def edge_voice_checked(voice, _item):
    return config["edge_voice"] == voice


def select_kokoro_voice(voice, _icon, _item):
    config["kokoro_voice"] = voice
    config["speech_mode"] = "kokoro"
    save_config()


def kokoro_voice_checked(voice, _item):
    return config["kokoro_voice"] == voice


def select_speed(value, _icon, _item):
    config["speed"] = value
    save_config()


def speed_checked(value, _item):
    return abs(float(config.get("speed", 1.05)) - value) < 1e-6


def select_quality(steps, _icon, _item):
    config["total_steps"] = steps
    save_config()
    label = next((lbl for lbl, s in QUALITY_OPTIONS if s == steps), str(steps))
    notify(f"Quality: {label} ({steps} steps).")


def quality_checked(steps, _item):
    return int(config.get("total_steps", 6)) == steps


def select_lang(code, _icon, _item):
    config["lang"] = code
    save_config()
    if code == "auto":
        notify("Language: auto-detect.")
    elif code == "na":
        notify("Language: generic (any language).")
    else:
        notify(f"Language: {LANGUAGES[code]}.")


def lang_checked(code, _item):
    return config.get("lang", "auto") == code


def toggle_gpu(_icon, _item):
    config["gpu"] = not config.get("gpu", True)
    save_config()
    notify(f"GPU acceleration {'on' if config['gpu'] else 'off'}. "
           f"Restart {APP_NAME} to apply.")


def gpu_enabled(_item=None):
    return bool(config.get("gpu", True))


def speak_clipboard(_icon, _item):
    trigger("clipboard")


def do_stop(_icon, _item):
    stop_speech()


def do_quit(_icon, _item):
    log.info("quitting")
    try:
        sd.stop()
    except Exception:
        pass
    icon.visible = False
    icon.stop()


def build_menu():
    mode_items = [
        pystray.MenuItem(label, partial(select_speech_mode, mode),
                         checked=partial(speech_mode_checked, mode), radio=True)
        for label, mode in (("Edge (online) with offline fallback", "edge"),
                            ("Supertonic (offline only)", "offline"),
                            ("Kokoro (offline English)", "kokoro"))
    ]
    edge_voice_items = [
        pystray.MenuItem(label, partial(select_edge_voice, voice),
                         checked=partial(edge_voice_checked, voice), radio=True)
        for label, voice in EDGE_VOICES
    ]
    kokoro_voice_items = [
        pystray.MenuItem(label, partial(select_kokoro_voice, voice),
                         checked=partial(kokoro_voice_checked, voice), radio=True)
        for label, voice in KOKORO_VOICES
    ]
    voice_items = [
        pystray.MenuItem(
            ("Female " + v[1]) if v[0] == "F" else ("Male " + v[1]),
            partial(select_voice, v), checked=partial(voice_checked, v), radio=True)
        for v in VOICES
    ]
    speed_items = [
        pystray.MenuItem(label, partial(select_speed, val),
                         checked=partial(speed_checked, val), radio=True)
        for label, val in SPEED_OPTIONS
    ]
    quality_items = [
        pystray.MenuItem(f"{label} ({steps} steps)", partial(select_quality, steps),
                         checked=partial(quality_checked, steps), radio=True)
        for label, steps in QUALITY_OPTIONS
    ]
    lang_items = [
        pystray.MenuItem("Auto-detect", partial(select_lang, "auto"),
                         checked=partial(lang_checked, "auto"), radio=True),
        pystray.MenuItem("Generic (any language)", partial(select_lang, "na"),
                         checked=partial(lang_checked, "na"), radio=True),
        pystray.Menu.SEPARATOR,
    ]
    lang_items += [
        pystray.MenuItem(name, partial(select_lang, code),
                         checked=partial(lang_checked, code), radio=True)
        for code, name in sorted(LANGUAGES.items(), key=lambda kv: kv[1])
    ]
    return pystray.Menu(
        pystray.MenuItem(f"Hotkey:  {HOTKEY_LABEL}", lambda *a: None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Speak clipboard", speak_clipboard),
        pystray.MenuItem("Read OpenCode replies", toggle_opencode, checked=opencode_enabled),
        pystray.MenuItem("Stop", do_stop),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Speech engine", pystray.Menu(*mode_items)),
        pystray.MenuItem("Edge voice", pystray.Menu(*edge_voice_items)),
        pystray.MenuItem("Kokoro voice", pystray.Menu(*kokoro_voice_items)),
        pystray.MenuItem("Offline voice", pystray.Menu(*voice_items)),
        pystray.MenuItem("Speed", pystray.Menu(*speed_items)),
        pystray.MenuItem("Offline quality", pystray.Menu(*quality_items)),
        pystray.MenuItem("Offline language", pystray.Menu(*lang_items)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Use GPU (DirectML)", toggle_gpu, checked=gpu_enabled),
        pystray.MenuItem("Start with Windows", toggle_autostart,
                         checked=autostart_enabled),
        pystray.MenuItem("Quit", do_quit),
    )


# --- startup ---------------------------------------------------------------
def on_setup(tray, hotkey_error=None):
    tray.visible = True
    set_state("loading")
    load_engine()
    engine_ready.set()
    try:
        publish_opencode_endpoint()
    except OSError:
        config["read_opencode"] = False
        log.exception("could not start the OpenCode bridge")
    set_state("idle")
    if hotkey_error is not None:
        notify(f"Could not register the hotkey {HOTKEY_LABEL}: {hotkey_error}")
    elif offline_ready or config["speech_mode"] in ("edge", "kokoro"):
        notify(f"Ready. Select text anywhere and press {HOTKEY_LABEL}.")


def acquire_single_instance():
    """Return a mutex handle, or None if SayLect is already in this session."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create_mutex.restype = wintypes.HANDLE
    ctypes.set_last_error(0)
    handle = create_mutex(
        None, False, r"Local\SayLect-4f304a4b-1091-4eb7-9eb4-76de8dfce0b0")
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    if error == 183:  # ERROR_ALREADY_EXISTS
        close_instance_lock(handle)
        return None
    return handle


def close_instance_lock(handle):
    close_handle = ctypes.windll.kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL
    close_handle(handle)


def main():
    global icon
    log.info("=== %s starting ===", APP_NAME)
    instance_lock = acquire_single_instance()
    if instance_lock is None:
        log.info("another instance is already running; exiting")
        ctypes.windll.user32.MessageBoxW(
            0, f"{APP_NAME} is already running.\nLook for the speaker icon "
            "in the system tray.", APP_NAME, 0x40)
        return
    hotkey = Hotkey(lambda: trigger("selection"))
    try:
        icon = pystray.Icon(
            APP_NAME, icon=make_icon(ICON_COLORS["loading"]),
            title=STATE_TITLE["loading"], menu=build_menu())
        hotkey_error = None
        try:
            hotkey.start()
            log.info("Windows hotkey registered: %s", HOTKEY)
        except OSError as exc:
            hotkey_error = exc
            log.exception("could not register Windows hotkey")
        icon.run(setup=partial(on_setup, hotkey_error=hotkey_error))
    finally:
        try:
            hotkey.close()
            if _opencode_server is not None:
                try:
                    _opencode_endpoint_path().unlink(missing_ok=True)
                except OSError:
                    log.exception("could not remove the OpenCode endpoint file")
                _opencode_server.shutdown()
                _opencode_server.server_close()
        finally:
            close_instance_lock(instance_lock)
    log.info("=== %s stopped ===", APP_NAME)


if __name__ == "__main__":
    main()
