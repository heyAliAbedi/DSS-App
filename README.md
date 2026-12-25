# DSS-App (Duolingo Streak Saver)

A lightweight local web dashboard and Playwright automation tool that helps keep your Duolingo streak alive using an OpenAI-compatible vision LLM (such as Google Gemini or OpenRouter free vision models).

> **Responsible Use:** This project is intended for personal educational and automation experiments. Please respect Duolingo's Terms of Service and use it responsibly.

## Features

- **Zero-dependency local dashboard** (`launcher.py` + `ui/index.html`) bound strictly to `127.0.0.1` with per-session token protection, masked API key display, and live log streaming.
- **Hybrid lesson solving**: combines passive `/sessions` JSON interception, Accessibility (ARIA) snapshots, and Set-of-Marks (SoM) vision tagging with automatic text/typing and scrollable-option handling.
- **Built-in LLM failover**: retries transient errors quickly and caches unsupported request parameters per model; supports dynamic free vision model discovery on OpenRouter.
- **Daily local scheduler**: optionally runs automatically once per day at a chosen local time while the launcher window remains open.
- **Persistent login**: stores your Duolingo browser session locally in `browser_data/` so you only log in once.

## Quick Start

### Prerequisites

- Python **3.10+**
- Google Gemini API key (recommended) or OpenRouter API key

### 1. Install Dependencies

```bash
python -m venv .venv
```

Activate the virtual environment:

- **Windows (PowerShell):**
  ```powershell
  .venv\Scripts\Activate.ps1
  ```
- **macOS / Linux:**
  ```bash
  source .venv/bin/activate
  ```

Install Python packages and Chromium for Playwright:

```bash
pip install -r requirements.txt
playwright install chromium
```

### 2. Launch the Dashboard

- **Windows:** double-click `run.bat` (or run `python launcher.py`).
- **macOS / Linux:** run `./run.sh` (or `python3 launcher.py`).

Your browser will open the local dashboard automatically. On your first run, leave **Headless browser** unchecked so you can log in to Duolingo once in the opened Chromium window.

## API Setup (Dashboard UI)

In the **API Setup** card:

1. **Google Gemini (Recommended)**
   - Click the **Google Gemini (Recommended)** preset button.
   - Paste your Google AI Studio API key into **LLM API Key** and click **Save Settings**.
   - Uses `https://generativelanguage.googleapis.com/v1beta/openai/` with `gemini-3.5-flash-lite` and configured fallback models.
2. **OpenRouter (Free Auto)**
   - Click the **OpenRouter (Free Auto)** preset button.
   - Paste your OpenRouter API key and click **Save Settings**.
   - Uses `https://openrouter.ai/api/v1` and automatically discovers available free vision-capable models if no specific `LLM_MODEL` is set (or if it fails).

Settings are saved atomically to `.env` (which is git-ignored). Leaving the API key field blank when saving keeps your existing saved key unchanged.

## Streak Modes (`STREAK_MODE`)

| Mode | Behavior |
| --- | --- |
| `safe` *(default)* | Opens unlocked path chests, skips optional Listen/Speak/Radio nodes via **DO THIS LATER**, and falls back to a completed normal lesson for Stories or unskippable audio/speaking nodes. |
| `practice_old` | Skips active chests and path progression; goes straight to practicing a completed normal lesson. |
| `progress` | Always works forward on the active path node (opens unlocked chests and skips optional audio nodes when available) and never falls back to completed old lessons. |

## Tips

- **Disable Listening & Speaking exercises:** Turning off Listening and Speaking exercises in your Duolingo profile settings significantly improves unattended reliability.
- **Optional Proxy:** If your network requires a proxy, uncomment `HTTP_PROXY`, `HTTPS_PROXY`, and `NO_PROXY` in `.env` (see `.env.example`).

## Limitations

- **Stories & audio-only exercises:** Story prompts or listening/speaking questions without readable text or a map skip button may fall back to a completed normal lesson (in `safe` mode) or pause for **Manual Handoff** until you finish the step in the browser.
- **Local scheduler:** The daily timer runs locally in the background and only triggers while `launcher.py` remains open.
- **UI changes:** Duolingo updates its web DOM periodically; if an unfamiliar exercise type stalls, the bot logs a diagnostic summary and pauses for Manual Handoff rather than looping indefinitely.

## Privacy & Security

- The launcher binds only to `127.0.0.1` and never exposes your raw `LLM_API_KEY` to the browser UI or logs (`[REDACTED]`).
- `.env`, `browser_data/`, `schedule.json`, and `run_proxy.bat` are excluded via `.gitignore`—never commit them.
