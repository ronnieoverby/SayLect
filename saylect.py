"""SayLect - select text anywhere, press a hotkey, hear it spoken.

Select text in any application, press Ctrl+Shift+Space and SayLect reads it
aloud. Press the hotkey again while it is talking to stop. Runs from the tray.
"""
import ctypes
import json
import logging
import os
import socket
import sys
import threading
import time
import uuid
from functools import partial
from itertools import count
from pathlib import Path

# Under pythonw.exe there is no console; give libraries a sink so prints/tqdm
# never raise on a None stream.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

import numpy as np
import keyboard
import pyperclip
import sounddevice as sd
import pystray
from PIL import Image, ImageDraw
from supertonic import TTS
from langdetect import DetectorFactory, detect_langs

DetectorFactory.seed = 0  # make langdetect deterministic

APP_NAME = "SayLect"
APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "saylect.log"
MAIN_SCRIPT = APP_DIR / "saylect.py"

HOTKEY = "ctrl+shift+space"
HOTKEY_LABEL = "Ctrl+Shift+Space"
SAMPLE_RATE = 44100
MAX_CHARS = 5000

VOICES = ["F1", "F2", "F3", "F4", "F5", "M1", "M2", "M3", "M4", "M5"]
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
                  "total_steps": 6, "gpu": True}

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
    if cfg.get("lang") not in LANG_SETTINGS:
        cfg["lang"] = "auto"
    try:
        cfg["total_steps"] = max(1, min(100, int(cfg.get("total_steps", 6))))
    except (TypeError, ValueError):
        cfg["total_steps"] = 6
    cfg["gpu"] = bool(cfg.get("gpu", True))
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
voice_styles = {}
icon = None

_job_seq = count(1)
_state_lock = threading.Lock()
_active_job = 0
_last_trigger = 0.0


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
    global engine
    try:
        apply_provider_preference()
        log.info("loading Supertonic engine...")
        engine = TTS(auto_download=True)
        get_style(config["voice"])
        warmup()
        engine_ready.set()
        log.info("engine ready")
        set_state("idle")
        notify(f"Ready. Select text anywhere and press {HOTKEY_LABEL}.")
    except Exception as exc:
        log.exception("engine failed to load")
        notify(f"Could not load the speech engine: {exc}")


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


def grab_selection():
    """Copy the active selection out of the focused app with Ctrl+C."""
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
    # The hotkey keys are still physically held -- drop Shift/Space so the
    # synthetic Ctrl+C is not interpreted as Ctrl+Shift+C.
    for key in ("shift", "space"):
        try:
            keyboard.release(key)
        except Exception:
            pass
    time.sleep(0.04)
    try:
        keyboard.send("ctrl+c")
    except Exception:
        log.exception("failed to send Ctrl+C")
    text = ""
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        time.sleep(0.04)
        try:
            current = pyperclip.paste()
        except Exception:
            continue
        if current and (not marker_set or current != marker):
            text = current
            break
    if saved is not None and saved != marker:
        try:
            pyperclip.copy(saved)
        except Exception:
            pass
    return text.strip()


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


def synthesize(text):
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


def is_busy():
    with _state_lock:
        return _active_job != 0


def stop_speech():
    global _active_job
    with _state_lock:
        _active_job = 0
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
        _active_job = job
    threading.Thread(target=_run_job, args=(job, source), daemon=True).start()


def _run_job(job, source):
    global _active_job
    try:
        log.info("job %d start (%s)", job, source)
        set_state("busy")
        text = grab_selection() if source == "selection" else read_clipboard()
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
        audio = synthesize(text)
        if _active_job != job:
            return
        log.info("job %d: playing %.1fs of audio", job, len(audio) / SAMPLE_RATE)
        set_state("speaking")
        sd.play(audio, SAMPLE_RATE)
        sd.wait()
    except Exception as exc:
        log.exception("speech job failed")
        notify(f"Something went wrong: {exc}")
    finally:
        with _state_lock:
            if _active_job == job:
                _active_job = 0
            idle = _active_job == 0
        if idle:
            set_state("idle")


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
    save_config()
    if engine_ready.is_set():
        try:
            get_style(voice)
        except Exception:
            log.exception("could not load voice %s", voice)
    notify(f"Voice set to {voice}.")


def voice_checked(voice, _item):
    return config.get("voice") == voice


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
        keyboard.unhook_all()
    except Exception:
        pass
    try:
        sd.stop()
    except Exception:
        pass
    icon.visible = False
    icon.stop()


def build_menu():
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
        pystray.MenuItem("Stop", do_stop),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Voice", pystray.Menu(*voice_items)),
        pystray.MenuItem("Speed", pystray.Menu(*speed_items)),
        pystray.MenuItem("Quality", pystray.Menu(*quality_items)),
        pystray.MenuItem("Language", pystray.Menu(*lang_items)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Use GPU (DirectML)", toggle_gpu, checked=gpu_enabled),
        pystray.MenuItem("Start with Windows", toggle_autostart,
                         checked=autostart_enabled),
        pystray.MenuItem("Quit", do_quit),
    )


# --- startup ---------------------------------------------------------------
def on_setup(tray):
    tray.visible = True
    set_state("loading")
    load_engine()
    try:
        keyboard.add_hotkey(HOTKEY, lambda: trigger("selection"), suppress=True)
        log.info("hotkey registered: %s", HOTKEY)
    except Exception as exc:
        log.exception("could not register hotkey")
        notify(f"Could not register the hotkey {HOTKEY_LABEL}: {exc}")


_instance_lock = None


def acquire_single_instance():
    """Hold a localhost port for the process lifetime so only one app runs."""
    global _instance_lock
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 50607))
        sock.listen(1)
        _instance_lock = sock
        return True
    except OSError:
        sock.close()
        return False


def main():
    global icon
    log.info("=== %s starting ===", APP_NAME)
    if not acquire_single_instance():
        log.info("another instance is already running; exiting")
        ctypes.windll.user32.MessageBoxW(
            0, f"{APP_NAME} is already running.\nLook for the speaker icon "
            "in the system tray.", APP_NAME, 0x40)
        return
    icon = pystray.Icon(
        APP_NAME, icon=make_icon(ICON_COLORS["loading"]),
        title=STATE_TITLE["loading"], menu=build_menu())
    icon.run(setup=on_setup)
    log.info("=== %s stopped ===", APP_NAME)


if __name__ == "__main__":
    main()
