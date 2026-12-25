<div align="center">

# 🦉 DSS-App — Duolingo Streak Saver

**Saving your Duolingo streak at 11:58 PM with Python, Playwright, Vision AI, and a zero-dependency local dashboard.**

[![Watch Devlog](https://img.shields.io/badge/📺_YouTube_Devlog-Watch_Now-red?style=for-the-badge)](YOUR_YOUTUBE_VIDEO_LINK)
![Python](https://img.shields.io/badge/Python-3-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Playwright](https://img.shields.io/badge/Playwright-Chromium-2EAD33?style=for-the-badge)
[![License](https://img.shields.io/badge/License-MIT-blue.svg?style=for-the-badge)](LICENSE)

</div>

<!-- [PLACEHOLDER_1: Hero banner / clean thumbnail image (e.g. thumbnail.png) ] -->
[dss hero thumbnail / banner image]

---

## 🌟 Overview

We’ve all been there: it’s 11:58 PM, you’re exhausted, and the green owl is silently judging you from your phone. 

Instead of spending 3 minutes doing a lesson like a normal human being, I decided to **engineer a local automation bot** that opens Duolingo, navigates the learning path, handles weird nodes (Chests, Radio, Listen/Speak, Stories), solves the exercises, and keeps the streak alive — all from a clean, self-contained dark-mode dashboard.

No Docker. No Node.js. No cloud bills. Just Python, a browser, and a free Gemini or OpenRouter API key.

<!-- [PLACEHOLDER_2: Put a short GIF/WebP here showing Run Now clicked -> bot solving a lesson -> Lesson Complete screen ] -->
[demo gif: Run Now clicked -> lesson auto-solving -> Lesson Complete screen]

---

## 🧠 Under the Hood: Diagnosing & Fixing the Hard Parts

Building a Duolingo bot that doesn’t fall apart the moment a pop-up moves 10 pixels isn’t as simple as clicking hardcoded `(x, y)` coordinates. Here are the actual engineering headaches we ran into — and how **DSS-App** solves them:

### 1. Blind Bots vs. Smart Perception
- **The Issue:** Hardcoded coordinate clicking breaks instantly, while sending a massive full-page screenshot to an LLM on every single question is slow and burns through free API quotas way too fast.
- **The Solution:** A **Two-Layer Solver**. First, a passive `/sessions` network interceptor listens for Duolingo’s challenge JSON — whenever there’s a single unambiguous exact match, the bot clicks it straight away with **zero Vision LLM calls**. When network ground-truth isn’t enough, it crops just the active challenge area, overlays numbered **Set-of-Mark (SoM)** tags on the clickable choices, and asks your vision model which tag(s) to press.

<!-- [PLACEHOLDER_3: Put a screenshot of an active Duolingo challenge with numbered Set-of-Mark tags on the answer buttons ] -->
[som tagging screenshot: active challenge with numbered tags on choices]

### 2. The Path Obstacle Course (Chests, Radio, Stories & Traps)
- **The Issue:** Duolingo’s path isn’t just normal lessons. You constantly bump into treasure chests, optional `Listen` / `Speak` / `Radio` nodes, and `Story` lessons that don’t even have a skip button — plus aggressive `LEGENDARY` and `Try Super` upsells waiting for a misclick.
- **The Solution:** **Streak-Safe Navigation** with strict popup guards and three selectable modes. It cracks open unlocked path chests (up to 2 per run), waits through animations, skips optional `Listen` / `Speak` / `Radio` nodes via `DO THIS LATER` (up to 5 per run, tracking skipped nodes so it doesn’t loop back onto them), and strictly ignores sidebar links and promo buttons.

| Mode | Vibe | What it does |
| :--- | :--- | :--- |
| **`safe`** *(default)* | Chill & hands-off | Opens unlocked chests, skips `Listen`/`Speak`/`Radio` when `DO THIS LATER` is there, and falls back to practicing a completed normal lesson on `Story` nodes or unskippable popups. |
| **`practice_old`** | Pure streak survival | Leaves your path progress and chests untouched — just finds and practices an older completed lesson. |
| **`progress`** | Push forward | Always tackles the active node (opens chests and uses `DO THIS LATER` when available), never falls back to old lessons. |

### 3. Wasted API Calls & Fake “Lesson Complete!” Bugs
- **The Issue:** Some models reject optional `extra_body` reasoning flags with HTTP `400`/`422` on every single request. Worse, clicking a mislabeled sidebar link or checking completion mid-animation could trick a naive script into celebrating a fake `"Lesson Complete!"` right on `/learn`.
- **The Solution:** The client caches models that reject `extra_body` in `NO_REASONING_EXTRA_BODY_MODELS` after the first rejection so it stops wasting roundtrips. Normal active nodes and clear `START` / `PRACTICE +X XP` popup buttons are clicked deterministically (with strict center-column bounds that block sidebar links like `practice-hub-nav`). Before starting the lesson loop, the bot verifies the browser actually left `/learn`, and after completion it runs an 8-second **Transition Guard** so slow end-of-lesson animations don’t trigger false alarms.

### 4. Ditching the Scary Terminal Setup
- **The Issue:** Nobody wants to edit raw `.env` files or run cron commands just to save a streak.
- **The Solution:** A **Zero-Dependency Local Web Dashboard** (`launcher.py` + `ui/index.html`) served via Python’s built-in `http.server`. Dark mode, soft rounded cards, pill status badges, one-click presets for **Google Gemini** and **OpenRouter**, live UTF-8 logs, and a built-in **daily countdown timer** — with strict local security (`127.0.0.1` only, `Host` header check, random per-session `X-DSS-Token`, masked API keys, and automatic `[REDACTED]` log scrubbing).

<!-- [PLACEHOLDER_4: Put a clean screenshot of the dark-mode local dashboard (make sure no API key or personal info is visible!) ] -->
[dss dashboard screen shot]

### 5. Audio Prompts & The Manual Safety Net
- **The Issue:** Even with smart path skipping, individual listening or speaking prompts still pop up inside lessons — and Duolingo Stories don’t have a `Can't listen now` escape hatch.
- **The Solution:** Inline prompts are skipped automatically via `CAN'T LISTEN NOW` / `CAN'T SPEAK NOW`. If something genuinely unsupported or audio-only appears, **Manual Handoff** pauses cleanly instead of crashing and resumes the moment you finish that one step.
- **Pro Tip:** Toggle off **Listening exercises** and **Speaking exercises** in your Duolingo settings for noticeably smoother unattended runs.

<!-- [PLACEHOLDER_5: Put a screenshot of Duolingo settings with Listening and Speaking exercises toggled off ] -->
[duolingo settings screenshot: Listening and Speaking toggled off]

---

## 💻 Engineering & Tech Stack

**🤖 AI-Assisted Development:**
Let’s be real — I built this alongside AI (specifically the *Antigravity* coding assistant) to speed up Playwright heuristics, DOM edge-case hunting, and dashboard boilerplate, letting me focus on the architecture, failure modes, and keeping the whole thing simple enough for anyone to actually run.

Here’s what powers it:

- **Python 3 & Playwright (Chromium):** Persistent browser context (`./browser_data`) so you sign in once and stay logged in, paired with passive `/sessions` response interception.
- **Pillow + Set-of-Mark (SoM) Vision:** Crops the active challenge zone and stamps clean, anti-collision numbered tags over clickable elements.
- **OpenAI Python SDK & `httpx`:** Works out of the box with **Google Gemini** (`gemini-3.5-flash-lite` + configurable fallbacks), **OpenRouter (Free Auto)**, or any custom OpenAI-compatible vision endpoint.
- **Stdlib Local Server (`http.server`):** Zero extra framework deps for the launcher, daily scheduler (`schedule.json`), live UTF-8 log streaming, and token-protected local API.
- **Self-Contained Web UI (`ui/index.html`):** Offline-friendly HTML/CSS/JS dark-mode dashboard with zero external CDN requests.

```text
DSS-App/
├── launcher.py             # Local HTTP dashboard server, subprocess runner & daily timer
├── ui/
│   └── index.html          # Self-contained dark-mode web dashboard
├── duolingo_automation.py  # Path navigation, Streak-Safe logic & lesson loop
├── vision_agent.py         # Set-of-Mark tagger, /sessions interceptor & LLM client
├── run.bat / run.sh        # One-click launchers (Windows / macOS & Linux)
├── requirements.txt        # Minimal Python dependencies
└── .env.example            # Safe configuration template
```

---

## 🚀 Getting Started Locally

Want to try it on your own machine? Takes about two minutes.

```bash
# Clone the repository
git clone [https://github.com/heyAliAbedi/DSS-App.git](https://github.com/heyAliAbedi/DSS-App.git)
cd DSS-App

# (Recommended) Create and activate a virtual environment
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate

# Install dependencies & Chromium
pip install -r requirements.txt
playwright install chromium
```

### Launch the Dashboard
- **Windows:** Double-click `run.bat`
- **macOS / Linux:**
  ```bash
  chmod +x run.sh
  ./run.sh
  ```
- *(Or run `python launcher.py` directly — pass `--no-browser` if you don’t want a tab opened automatically.)*

Your browser opens at `http://127.0.0.1:8765` (or the next free port up to `8785`).

### Add Your API Key
1. In **API Setup**, pick a preset:
   - **Google Gemini (Recommended):** `gemini-3.5-flash-lite` *(fallback: `gemma-4-26b-a4b-it,gemma-4-31b-it,gemini-3.8-flash`)*
   - **OpenRouter (Free Auto):** leave model & fallback blank for auto-discovery
   - **Custom:** plug in any OpenAI-compatible vision endpoint
2. Paste your API key and hit **Save Settings** (stored locally in `.env`).
3. Keep **Headless browser** unchecked the first time you click **Run Now** so you can log into Duolingo manually once.

<!-- [PLACEHOLDER_6: Optional GIF showing the Live Logs panel scrolling as a lesson finishes ] -->
[demo gif: live logs panel updating during a run]

<details>
<summary><b>⚙️ Optional: CLI Mode & Proxy Setup</b></summary>

<br>

**Run straight from the terminal:**
```bash
python duolingo_automation.py --streak-mode safe
# Options: safe | practice_old | progress
```

**Behind a local proxy?** Uncomment and fill in the optional lines inside your local `.env` (leave them commented if you don’t need a proxy):
```env
HTTP_PROXY=[http://127.0.0.1](http://127.0.0.1):<port>
HTTPS_PROXY=[http://127.0.0.1](http://127.0.0.1):<port>
NO_PROXY=127.0.0.1,localhost
```
</details>

---

## ⚠️ Honest Heads-Up

- **The timer isn’t magic:** Daily scheduling lives inside `launcher.py`, so it only fires while that launcher window stays open.
- **Light models miss sometimes:** When a challenge misses the `/sessions` shortcut, smaller vision models can occasionally pick the wrong answer — Duolingo usually serves it right back under *Previous mistake* so the bot gets another shot.
- **Stories in `progress` mode:** Since Stories don’t have skip buttons, running one directly in `progress` mode may pause for Manual Handoff on audio-only prompts.
- **Play nice:** Built as an educational coding experiment. Be mindful of Duolingo’s Terms of Service and use it at your own discretion.
- **Keep your secrets local:** `.env`, `browser_data/`, `schedule.json`, and `settings.json` are already in `.gitignore`. If you open an Issue, **never** paste your `.env`, API key, or `browser_data/` folder.

---

## 🎬 Watch the Full Devlog

Want to see how this came together, the bugs that broke my brain along the way, and the bot running live?
👉 [Watch the full video on YouTube!](YOUR_YOUTUBE_VIDEO_LINK)

---

## 🤝 Contributing & Feedback

Feel free to fork this repo, drop a ⭐ if it saved your streak (or made you laugh), or open an issue if Duolingo rearranges another button class!

<div align="center">
<sub>Made with ❤️ and too much caffeine by <b>Ali Abedi</b></sub>
</div>
