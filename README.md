# SayLect

> Highlight text on Windows and press a hotkey to hear it spoken, online or offline.

![License](https://img.shields.io/badge/license-MIT-blue.svg)
![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)
![Platform](https://img.shields.io/badge/platform-Windows-blue.svg)

SayLect is a tiny system-tray app for Windows. Select text in any application — browser, PDF reader, Word document, terminal, anywhere — press `Ctrl+Shift+Space`, and a neural voice reads it aloud. Press the hotkey again to stop.

By default, SayLect sends selected text to Microsoft's Edge read-aloud service via `edge-tts`. No account, API key, or payment is required, but Microsoft can throttle or change access. If a request fails, SayLect uses [Supertonic](https://github.com/supertone-inc/supertonic) locally and skips Edge for one minute before trying it again. Choose **Speech engine → Supertonic (offline only)** to keep selected text on your device. Offline speech requires the initial model download.

## **Stand With Palestine: End the Complicity**

For decades, tracing back to the early 20th century and escalating with the Nakba of 1948, the Palestinian people have endured systematic displacement, violent military occupation, and severe violations of international law. What the world continues to witness is not an isolated conflict, but a continuation of deeply documented atrocities, war crimes, and a devastating humanitarian crisis inflicted upon the civilian populations of Gaza and the West Bank.  
Silence in the face of ethnic cleansing is compliance. It is our collective moral obligation to refuse to look away, to educate ourselves, and to apply relentless pressure until justice and liberation are achieved.

### **How You Can Take Action Today:**

**1. Join the BDS Movement**  
The Palestinian-led Boycott, Divestment, and Sanctions (BDS) movement works to end international support for the oppression of Palestinians and pressures the Israeli government to comply with international law.

* **Act:** Target your consumer choices and demand institutions divest from complicit corporations.
* **Learn More:** [bdsmovement.net](https://bdsmovement.net/)

**2. Fund Life-Saving Relief on the Ground**  
Due to blockades and ongoing bombardment, essential resources are critically low. Donate directly to trusted organizations providing emergency medical aid, food, and shelter:

* [**UNRWA**](https://www.unrwa.org/): The UN agency providing direct relief, education, and healthcare to Palestine refugees.
* [**PCRF (Palestine Children's Relief Fund)**](https://www.pcrf.net/): Providing urgent medical care and necessities to children.
* [**Medical Aid for Palestinians (MAP)**](https://www.map.org.uk/): Delivering health and medical care to those worst affected by the conflict.
* [**World Food Programme (WFP)**](https://www.wfp.org/emergencies/palestine-emergency): Supplying emergency food assistance and hot meals to displaced families.

**3. Put Pressure on People in Power**  
Politicians respond to persistent public pressure. Demand an immediate and permanent ceasefire, unhindered humanitarian aid, and an immediate arms embargo.

* **US Citizens:** Use [USCPR's Action Tools](https://act.uscpr.org/) to call and email your Congressional representatives.
* **UK/Europe/Global:** Use tools like the [Palestine Solidarity Campaign](https://palestinecampaign.org/) to email your MPs, or search for your local government representatives to demand they hold perpetrators of war crimes accountable.

**4. Educate Yourself on the Documented Crimes**  
The violations against Palestinians are extensively documented by international legal bodies and leading human rights organizations. Reading and sharing these reports helps combat misinformation:

* [**Anatomy of a Genocide**](https://digitallibrary.un.org/record/4060409): The official report by the UN Special Rapporteur, Francesca Albanese, detailing how the threshold for the commission of genocide has been met.
* [**Amnesty International**](https://www.amnesty.org/en/location/middle-east-and-north-africa/middle-east/israel-and-the-occupied-palestinian-territory/): Read comprehensive research and reports concluding that Israel is committing the crimes of apartheid, unlawful killings, and genocide.
* [**Human Rights Watch (HRW)**](https://www.hrw.org/world-report/2026/country-chapters/israel-and-palestine): Read their extensive reports documenting war crimes, mass forced displacement, and starvation used as a weapon of war.
* [**B'Tselem**](https://www.btselem.org/): The Israeli Information Center for Human Rights in the Occupied Territories, which meticulously documents the regime of Jewish supremacy, apartheid, and the systemic torture of Palestinian detainees.

**5. Keep Speaking About Palestine**  
Amplify Palestinian journalists on the ground, share factual history, and refuse to let the atrocities be normalized. Your voice is a tool, use it.

## Features

- **Global hotkey** that works in any focused application
- **31 offline languages** with automatic detection per selection (English, French, Arabic, Japanese, Russian, …)
- **GPU acceleration** via DirectML on any DirectX 12 GPU (NVIDIA, AMD, Intel)
- **4 Edge multilingual voices**, **Jenny (English)**, **5 Kokoro English
  voices**, and **10 Supertonic voices**
- **Speed** and **quality** controls in the tray menu
- **Press hotkey again to stop** mid-sentence
- **Offline-only mode** — no speech requests leave your device
- **Single-instance guard** — opening it twice politely says so
- **Optional autostart** with Windows
- One Python file plus two small launcher scripts

## How it works

```mermaid
flowchart TD
    A[Highlight text in any application] --> B[Press Ctrl+Shift+Space]
    B --> C[Windows notifies SayLect of the registered shortcut]
    C --> D[Worker thread: wait for key release, send Ctrl+C,<br/>poll the clipboard against a UUID marker]
    D --> H{Try Edge?}
    H -->|Yes| I[Request speech from Microsoft Edge]
    I -->|Success| G
    I -->|Unavailable| E
    H -->|Offline only or cooling down| E[Detect the text's language with langdetect]
    E --> F[Synthesize with Supertonic via ONNX Runtime<br/>on the GPU through DirectML if available]
    F --> G[Play through Windows default output<br/>via sounddevice; interruptible by another hotkey press]
```

## Architecture

SayLect is a single Python file (`saylect.py`) that wraps a handful of well-isolated layers:

| Layer | Responsibility | Library |
|---|---|---|
| Tray UI | Icon, menu, notifications, single-instance guard | `pystray`, `Pillow`, `ctypes` |
| Hotkey | Global `Ctrl+Shift+Space` registered with Windows | `RegisterHotKey` |
| Clipboard | Capture the active selection via a UUID-marked `Ctrl+C` | `pyperclip` |
| Language detection | Per-selection language → Supertonic code | `langdetect` |
| TTS engines | Edge neural speech, Supertonic offline fallback, and Kokoro offline English | `edge-tts`, `miniaudio`, `supertonic`, `sherpa-onnx` |
| GPU | Provider patched into Supertonic's loader before init | `onnxruntime-directml` |
| Audio playback | Non-blocking, interruptible playback of `float32` audio | `sounddevice` |

### Threading

The Windows hotkey listener dispatches selection capture, synthesis, and playback to a worker thread. Pressing the hotkey again cancels the current job.

### Selection capture

Windows consumes the registered `Ctrl+Shift+Space` shortcut. The worker waits briefly for you to release the keys before sending `Ctrl+C`. It skips copying if the keys stay held or the foreground window changes.

To distinguish *no selection* from *the selection just landed*, SayLect places a unique UUID marker on the clipboard **before** sending `Ctrl+C`, then polls the clipboard for up to 1.5 seconds and accepts the result as soon as it differs from the marker. The previous clipboard contents are restored at the end.

### GPU acceleration

Supertonic hardcodes `["CPUExecutionProvider"]` (it ships with a `# TODO` for env-var support). SayLect overrides that **before** the engine loads:

```python
import supertonic.loader as st_loader
st_loader.DEFAULT_ONNX_PROVIDERS = ["DmlExecutionProvider", "CPUExecutionProvider"]
```

The loader filters against the providers actually available and falls back to CPU on its own, so a missing or broken GPU never blocks startup.

### Warmup

DirectML compiles GPU shaders on its first inference. SayLect runs two throwaway synths during startup so the first real hotkey press is fast.

## Install

Requirements:

- **Windows 10 or 11**
- **Python 3.11+** on `PATH` (developed and tested on 3.14)
- A few hundred MB of disk for the Supertonic model

```bat
git clone https://github.com/HPMED1/SayLect.git
cd SayLect
setup.bat
```

`setup.bat` creates a virtual environment in `.venv\`, installs every dependency, and swaps in `onnxruntime-directml` for GPU support. The Supertonic model is downloaded automatically on the first run.

Prefer manual steps?

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m pip uninstall -y onnxruntime
.venv\Scripts\python.exe -m pip install onnxruntime-directml
```

## Usage

Double-click **`Start SayLect.vbs`**. A blue speaker icon appears in the system tray.

- **Select text anywhere** and press `Ctrl+Shift+Space`. SayLect speaks it.
- Press the hotkey **again** to stop mid-sentence.
- **Right-click the tray icon** for:
  - **Speak clipboard** — read whatever is currently copied
  - **Speech engine** — Edge with Supertonic fallback, Supertonic offline, or Kokoro offline English
  - **Edge voice / Offline voice / Kokoro voice** — choosing a voice also switches to its engine; Edge still falls back to the last selected Supertonic voice
  - **Speed** — Slower / Normal / Faster / Fastest
  - **Offline quality** — Fast (4 steps) / Balanced (6) / Best (8); fewer steps = faster, lower fidelity
  - **Offline language** — Auto-detect, Generic (any language), or pin one of 31 specific codes
  - **Use GPU (DirectML)** — checkbox; restart to apply
  - **Start with Windows** — checkbox
  - **Quit**

**To try Kokoro**, pick a voice under **Kokoro voice** in the tray. Kokoro
uses the CPU and shares SayLect's speed setting, but not Supertonic's language,
quality, or GPU settings. The first use downloads and verifies a roughly
350 MB full-precision model in `%LOCALAPPDATA%\SayLect\models`. After that, speech runs
entirely offline. Existing installations can install the new dependency
with `.venv\Scripts\python.exe -m pip install -r requirements.txt`.

The tray icon color is a live status indicator: **gray** = loading, **blue** = ready, **amber** = working, **green** = speaking.

For debugging, run **`Debug SayLect.bat`** instead — same app, but with a visible console. Errors are also written to `saylect.log` in the project folder.

### Read OpenCode replies

For OpenCode V2 running on the same Windows PC, add the absolute path to
`integrations/opencode` to the `plugins` array in your global OpenCode
configuration. Then turn on **Read OpenCode replies** in the SayLect tray menu.
The checkbox is off by default and remembers your choice.
While it’s on, OpenCode also prefers speech-friendly formatting: short paragraphs,
labeled lists instead of tables, and a plain-language introduction to code.
Explicit formatting requests still take precedence.

Long replies split at paragraph or sentence breaks when possible, then at clause
breaks if a sentence is too long. SayLect starts after the first chunk, giving
the second up to a quarter of a second to buffer. It trims excess silence and
plays through one continuous audio stream.
If Kokoro generates audio slower than it plays, SayLect buffers a second
chunk before starting to reduce gaps.
Requests are still sent one at a time. Chunks are capped at 1,400 characters
for Jenny, 140 for slower Edge multilingual voices, and 700 for Supertonic
in offline-only mode.
If Edge fails or can't keep up with playback, only the remaining chunks use Supertonic. SayLect reads
up to 32,000 characters per request.

Only completed top-level assistant replies are read, not tool output, reasoning,
or subagent replies. SayLect uses its current voice and engine settings, so Edge
mode sends reply text to Microsoft. Use **Supertonic (offline only)** if the
reply text must stay local, or choose **Kokoro (offline English)**. Turning off the checkbox drops queued replies;
use **Stop** to interrupt speech already in progress.

## Configuration

User settings live in `config.json`, created automatically on first run:

| Key | Type | Default | Description |
|---|---|---|---|
| `speech_mode` | string | `"edge"` | `"edge"` with Supertonic fallback, `"offline"` for Supertonic, or `"kokoro"` for offline English |
| `edge_voice` | string | `"en-US-AvaMultilingualNeural"` | Edge voice; choose Ava, Andrew, Emma, Brian, or Jenny in the tray |
| `kokoro_voice` | int | `3` | Kokoro speaker ID; choose Heart, Bella, Michael, Emma, or George in the tray |
| `voice` | string | `"F1"` | Supertonic voice: `F1`–`F5` (female 1–5) or `M1`–`M5` (male 1–5) |
| `speed` | float | `1.05` | Speech rate multiplier (`0.7`–`2.0`) |
| `lang` | string | `"auto"` | `"auto"` (detect per selection), `"na"` (generic), or a specific Supertonic code |
| `total_steps` | int | `6` | Synthesis steps; higher = better quality, slower (`1`–`100`) |
| `gpu` | bool | `true` | Use DirectML GPU acceleration if available |

Edit `config.json` directly, or use the tray menu (which writes the same file).

Supported language codes (`lang`): `ar`, `bg`, `cs`, `da`, `de`, `el`, `en`, `es`, `et`, `fi`, `fr`, `hi`, `hr`, `hu`, `id`, `it`, `ja`, `ko`, `lt`, `lv`, `nl`, `pl`, `pt`, `ro`, `ru`, `sk`, `sl`, `sv`, `tr`, `uk`, `vi`.

## Troubleshooting

**The icon is gray and the hotkey does nothing.**
The engine is still loading (~1 second; longer on the first launch while the model downloads). Wait for the icon to turn blue.

**The reading is rushed gibberish with no breaks between words.**
The selected text probably has no spaces — this is common when copying from PDFs, which often lose space characters during text extraction. Try a different source or pre-process the text.

**No audio comes out.**
SayLect plays through your Windows default output device. Open Sound settings and confirm the correct device is set as default — SayLect respects whatever Windows picks.

**I want a different hotkey.**
Edit the modifiers and virtual-key code in the `RegisterHotKey` call in `windows_hotkey.py`, and update the hotkey label in `saylect.py`.

**Where are the logs?**
`saylect.log`, next to `saylect.py`. It is appended-to indefinitely — feel free to delete it any time.

## Built on

SayLect would not exist without **[Supertonic](https://github.com/supertone-inc/supertonic)** by Supertone, Inc. — the on-device multilingual TTS engine that does the actual heavy lifting. SayLect wraps it with a hotkey, a tray UI, language detection, and DirectML GPU support.

Other key dependencies:

- **[ONNX Runtime](https://onnxruntime.ai/)** — the inference engine, with **[DirectML](https://github.com/microsoft/DirectML)** for Windows GPU acceleration.
- **[langdetect](https://github.com/Mimino666/langdetect)** — per-selection language detection.
- **[pystray](https://github.com/moses-palmer/pystray)**, **[pyperclip](https://github.com/asweigart/pyperclip)**, **[sounddevice](https://github.com/spatialaudio/python-sounddevice)** — tray, clipboard, and playback support.

## License

[MIT](LICENSE).
