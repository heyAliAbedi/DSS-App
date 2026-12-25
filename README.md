# DSS-App — Duolingo Streak Saver

![Python](https://img.shields.io/badge/Python-3-blue?style=flat-square)
![Playwright](https://img.shields.io/badge/Playwright-Chromium-2EAD33?style=flat-square)
![Dependencies](https://img.shields.io/badge/Dashboard-Zero%20Extra%20Deps-orange?style=flat-square)
![License](https://img.shields.io/badge/License-MIT-yellow?style=flat-square)

> 🎬 **Watch the build video:** [youtube video link]

Forgetting a Duolingo lesson at 11:58 PM happens to the best of us. **DSS-App** is a local Python + Playwright automation tool that helps keep a streak alive using a mix of network response shortcuts, Set-of-Mark (SoM) vision AI, and a lightweight local web dashboard.

No Docker, no Node.js, no cloud hosting — just Python, a browser, and a free Gemini or OpenRouter API key.

[demo gif: short loop showing Run Now clicked -> lesson auto-solving -> Lesson Complete screen]

---

## What It Does

- **Zero-dependency local dashboard** — Served on `127.0.0.1` via Python's built-in `http.server` with a self-contained dark-mode UI (`ui/index.html`), live UTF-8 logs, and zero external CDN requests.
- **One-click provider presets** — Ready to configure **Google Gemini** (`gemini-3.5-flash-lite`), **OpenRouter (Free Auto)**, or any custom OpenAI-compatible endpoint.
- **Streak-Safe path navigation** — Automatically opens unlocked path chests, skips optional `Listen` / `Speak` / `Radio` nodes via `DO THIS LATER`, and knows when to fall back to practicing a completed normal lesson.
- **Smarter API usage** — Matches unambiguous single-answer exercises straight from Duolingo's `/sessions` JSON before calling a vision model, clicks clear path/popup buttons directly, and caches models that reject `extra_body` after the first `400`/`422` response so it stops wasting roundtrips.
- **Daily timer** — Built-in local scheduler with a live countdown (runs while the launcher window stays open).
- **Manual Handoff safety net** — If an unsupported or audio-only prompt shows up, the bot pauses instead of crashing and resumes once you answer it in the browser.

[dss dashboard screen shot]

---

## How It Works

Instead of blindly clicking coordinates or sending a giant screenshot to an LLM on every step, DSS-App runs a layered loop:

1. **Dashboard Entry** — Inspects the center learning path (ignoring sidebars and promo banners), opens unlocked path chests (up to 2 per run), and skips optional `Listen` / `Speak` / `Radio` nodes via `DO THIS LATER` (up to 5 per run) while tracking skipped nodes so it doesn't loop back onto them.
2. **Lesson Verification** — Confirms the browser actually left `/learn` before starting the lesson loop, preventing false completions.
3. **Challenge Solving** —
   - Skips inline listening/speaking exercises automatically using `CAN'T LISTEN NOW` / `CAN'T SPEAK NOW`.
   - Uses a passive `/sessions` network interceptor as a ground-truth shortcut when a challenge has a single unambiguous match.
   - Falls back to **Set-of-Mark (SoM) vision** — crops the active challenge area, tags clickable choices with numbers, and asks your configured LLM which tag(s) to click.
4. **End-of-Lesson Guard** — Waits briefly through slow transition animations (up to 8s) after lesson completion so the run wraps up cleanly.

[som tagging screenshot: an active Duolingo challenge with numbered Set-of-Mark tags on the choices]

---

## Choose Your `STREAK_MODE`

Pick the behavior straight from the dashboard dropdown (or via `--streak-mode`):

| Mode | Best for | Behavior |
| :--- | :--- | :--- |
| **`safe`** *(default)* | Hands-off daily runs | Opens unlocked chests, skips `Listen`/`Speak`/`Radio` nodes when `DO THIS LATER` is available, and falls back to practicing a completed normal lesson on `Story` nodes or unskippable audio/radio popups. |
| **`practice_old`** | Pure streak saving | Leaves your path progress and chests untouched. Always finds and practices a completed normal lesson. |
| **`progress`** | Moving forward | Always pushes ahead on the active node (opens chests and uses `DO THIS LATER` when available), never falls back to completed old lessons. |

---

## Quick Start

### 1. Clone & install dependencies

```bash
git clone [your github repo url]
cd DSS-App

# Optional but recommended: create a virtual environment
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```

### 2. Launch the dashboard

- **Windows:** Double-click `run.bat`
- **macOS / Linux:**
  ```bash
  chmod +x run.sh
  ./run.sh
  ```
- *(Or run `python launcher.py` directly from your terminal.)*

Your browser opens automatically to `http://127.0.0.1:8765` (or the next free port up to `8785`).

### 3. Add an API key

In the **API Setup** card, pick a preset and paste your key:

- **Google Gemini (Recommended)**
  - Base URL: `https://generativelanguage.googleapis.com/v1beta/openai/`
  - Model: `gemini-3.5-flash-lite`
  - Fallback models: `gemma-4-26b-a4b-it,gemma-4-31b-it,gemini-3.8-flash`
- **OpenRouter (Free Auto)**
  - Base URL: `https://openrouter.ai/api/v1`
  - Leave model and fallback blank to let it auto-discover available models.
- **Custom** — Point it at any OpenAI-compatible vision endpoint.

Click **Save Settings**. Your config is stored locally in `.env`.

### 4. Log in once & run

Keep **Headless browser** unchecked the first time you click **Run Now** so you can sign into your Duolingo account manually. Playwright saves your session locally in `./browser_data`, so future runs generally stay logged in.

[demo gif: live logs panel updating while the bot finishes a practice lesson]

---

## Pro Tip: Duolingo Settings

Turning off **Listening exercises** and **Speaking exercises** in your Duolingo settings usually makes unattended runs much smoother — especially if you want to progress along the path instead of relying on `practice_old`.

[duolingo settings screenshot: Listening and Speaking exercises toggled off]

---

## Optional: CLI & Proxy Setup

### Run from the terminal

You can bypass the dashboard and run the automation script directly:

```bash
python duolingo_automation.py --streak-mode safe
# Options: safe | practice_old | progress
```

To launch the local server without automatically opening a browser tab:

```bash
python launcher.py --no-browser
```

### Behind a proxy?

`.env.example` includes commented-out `HTTP_PROXY`, `HTTPS_PROXY`, and `NO_PROXY` entries. Uncomment and fill them in inside your local `.env` if you need them (if you leave them commented out, they aren't applied):

```env
HTTP_PROXY=[http://127.0.0.1](http://127.0.0.1):<port>
HTTPS_PROXY=[http://127.0.0.1](http://127.0.0.1):<port>
NO_PROXY=127.0.0.1,localhost
```

---

## Honest Limitations

- **Stories & audio-only exercises:** Duolingo Stories don't offer a map skip button or an inline `Can't listen now` button. In `safe` mode the bot falls back to a completed normal lesson; if you run a Story directly in `progress` mode, pure listening prompts will wait for Manual Handoff.
- **Daily timer requires the launcher window:** Scheduling runs locally inside `launcher.py` (state is saved in `schedule.json`), so it only fires while the launcher stays open.
- **Light models aren't infallible:** When a question doesn't hit the `/sessions` ground-truth shortcut, smaller vision models can occasionally pick the wrong option — Duolingo typically brings those back under *Previous mistake* at the end of the lesson, giving the bot a second shot.
- **Use responsibly:** This project was built as an educational coding experiment. Be mindful of Duolingo's Terms of Service and run it at your own discretion.

---

## Security & Privacy

- The local dashboard binds strictly to `127.0.0.1` (never `0.0.0.0`), validates the `Host` header, and protects `/api/*` endpoints with a random per-session `X-DSS-Token`.
- Your raw `LLM_API_KEY` is never sent back to the browser (masked preview only) and is scrubbed as `[REDACTED]` in dashboard logs.
- Local state stays on your machine — `.env`, `browser_data/`, `schedule.json`, and `settings.json` are excluded via `.gitignore`.

> If you open a GitHub Issue, **never** paste your `.env` file, API key, or `browser_data/` folder.

---

## Project Structure

```text
DSS-App/
├── launcher.py             # Local HTTP dashboard server, subprocess runner & daily timer
├── ui/
│   └── index.html          # Self-contained dark-mode web UI
├── duolingo_automation.py  # Playwright dashboard navigation, Streak-Safe logic & lesson loop
├── vision_agent.py         # Set-of-Mark tagger, /sessions interceptor & LLM client
├── run.bat                 # Windows one-click launcher
├── run.sh                  # macOS / Linux one-click launcher
├── requirements.txt        # Minimal Python dependencies
└── .env.example            # Safe configuration template
```

---

## License

Released under the [MIT License](LICENSE). Issues and PRs for bugs, DOM updates, or cleaner heuristics are welcome — just double-check your logs have no secrets before sharing.
