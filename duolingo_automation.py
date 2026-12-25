"""
Duolingo Automation - Controller & In-Lesson SoM Agent (MVP)
Author: Expert Automation Engineer & Python Developer

Workflow:
1. Dashboard Entry: Uses SoM to click the active lesson node. Handles skip audio/speech
   popups and clicks the primary 'START +XP' button.
2. In-Lesson Loop:
   - Condition A: Skips Audio/Speech exercises ("CAN'T LISTEN/SPEAK NOW") and clicks CONTINUE.
   - Condition B: Human Handoff for typing questions (<input>, <textarea>). Pauses and waits.
   - Condition C: Click questions (word bank, multiple choice). Executes LLM multi-click sequence.
   - Static Buttons: Playwright automatically handles 'CHECK' and 'CONTINUE' (never via LLM).
3. Lesson Completion: Detects end screens, claims XP/rewards, and returns to dashboard.
"""

import argparse
import os
import sys
import time
import re
from pathlib import Path
from typing import Any, Dict, Optional
from playwright.sync_api import sync_playwright, BrowserContext, Page, TimeoutError as PlaywrightTimeoutError

from vision_agent import (
    inject_som_tags,
    remove_som_tags,
    get_som_action,
    execute_som_clicks,
    solve_challenge,
    solve_typing_challenge,
    solve_story_challenge,
    scroll_to_active_lesson_node,
    classify_path_node,
    is_non_normal_lesson_node,
    find_and_scroll_completed_normal_lesson,
    setup_network_interceptor,
    clear_session_challenges,
    is_recent_session_completion,
    POPUP_START_SYSTEM_PROMPT,
    POPUP_PRACTICE_SYSTEM_PROMPT,
)

# Project paths
BASE_DIR = Path(__file__).resolve().parent
BROWSER_DATA_DIR = BASE_DIR / "browser_data"
DEFAULT_SCREENSHOT_PATH = BASE_DIR / "som_view.png"
DUOLINGO_LEARN_URL = "https://www.duolingo.com/learn"
DEFAULT_STREAK_MODE = os.getenv("STREAK_MODE", "safe").strip().lower()
if DEFAULT_STREAK_MODE not in ("safe", "practice_old", "progress"):
    DEFAULT_STREAK_MODE = "safe"


# ------------------------------------------------------------------------------
# 1. Browser Lifecycle & Setup
# ------------------------------------------------------------------------------
def launch_browser(p, headless: bool = False) -> BrowserContext:
    """Launches Playwright Chromium with persistent session storage (maximized when headful)."""
    BROWSER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[*] Launching persistent Chromium (Headless: {headless})...")
    print(f"[*] Session directory: {BROWSER_DATA_DIR}")

    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-infobars",
    ]
    launch_kwargs = {
        "user_data_dir": str(BROWSER_DATA_DIR),
        "headless": headless,
        "args": args,
    }
    if headless:
        launch_kwargs["viewport"] = {"width": 1440, "height": 900}
    else:
        args.append("--start-maximized")
        launch_kwargs["no_viewport"] = True

    return p.chromium.launch_persistent_context(**launch_kwargs)


def prepare_page(context: BrowserContext) -> Page:
    """Initializes page, stealth overrides, and passive network interception."""
    page = context.pages[0] if context.pages else context.new_page()
    page.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    """)
    setup_network_interceptor(page)
    return page


def is_logged_in(page: Page) -> bool:
    """Checks if the user is authenticated on Duolingo."""
    return "duolingo.com/learn" in page.url.lower() or "duolingo.com/lesson" in page.url.lower()


def wait_for_dashboard_load(page: Page, timeout_sec: int = 30):
    """Waits for Duolingo dashboard to render."""
    print("[*] Waiting for dashboard to render...")
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_sec * 1000)
    except Exception as e:
        print(f"[!] Warning: Load state timeout: {e}")

    selectors = [
        '[data-test="global-nav"]',
        '[data-test="streak-stat"]',
        '[data-test="skill-tree"]',
        '[data-test="unit-header"]',
    ]
    for sel in selectors:
        try:
            page.wait_for_selector(sel, timeout=5000)
            break
        except Exception:
            continue
    time.sleep(2)


# ------------------------------------------------------------------------------
# 2. Static Buttons (CHECK & CONTINUE)
# ------------------------------------------------------------------------------
def handle_check_and_continue(page: Page, timeout_sec: int = 6) -> bool:
    """
    Static Button Automation:
    Locates and clicks the 'CHECK' button, waits for evaluation feedback,
    and then locates and clicks 'CONTINUE' (or 'GOT IT').
    The LLM is NEVER used for these static buttons.
    """
    print("[*] [Static Buttons] Locating 'CHECK' button...")

    check_selectors = [
        '[data-test="player-next"]',
        'button:has-text("CHECK")',
        'button:has-text("Check")',
    ]

    check_clicked = False
    start_time = time.time()

    while time.time() - start_time < timeout_sec:
        for sel in check_selectors:
            loc = page.locator(sel).first
            if loc.is_visible() and loc.is_enabled():
                # Avoid clicking if text already switched to CONTINUE
                btn_text = (loc.inner_text() or "").strip().upper()
                if "CONTINUE" in btn_text or "GOT IT" in btn_text:
                    check_clicked = True
                    break
                loc.click()
                print("[+] [Static Buttons] Clicked 'CHECK'.")
                check_clicked = True
                break
        if check_clicked:
            break
        time.sleep(0.3)

    # Wait for the correct/incorrect feedback banner to show
    time.sleep(1.5)

    print("[*] [Static Buttons] Locating 'CONTINUE' button...")
    continue_selectors = [
        '[data-test="player-next"]',
        'button:has-text("CONTINUE")',
        'button:has-text("Continue")',
        'button:has-text("GOT IT")',
        'button:has-text("Got it")',
    ]

    continue_clicked = False
    start_time = time.time()

    while time.time() - start_time < timeout_sec:
        for sel in continue_selectors:
            loc = page.locator(sel).first
            if loc.is_visible() and loc.is_enabled():
                loc.click()
                print("[+] [Static Buttons] Clicked 'CONTINUE'.")
                continue_clicked = True
                break
        if continue_clicked:
            break
        time.sleep(0.3)

    time.sleep(1.5)
    return continue_clicked


# ------------------------------------------------------------------------------
# 3. Explicit Audio/Speech Skips & Typing Hand-off
# ------------------------------------------------------------------------------
def check_and_handle_audio_skips(page: Page) -> bool:
    """
    Condition A: Explicit Audio/Speech Skip.
    Detects 'CAN'T LISTEN NOW' or 'CAN'T SPEAK NOW' inside the lesson or popups.
    Clicks the skip button and immediately clicks 'CONTINUE'.
    """
    skip_locator = page.locator(
        'button:has-text("CAN\'T LISTEN NOW"), button:has-text("Can\'t listen now"), '
        'button:has-text("CAN\'T SPEAK NOW"), button:has-text("Can\'t speak now"), '
        '[data-test="player-skip-practice"], [data-test="player-skip-speaking"], '
        '[data-test="player-skip-listening"]'
    )

    try:
        count = skip_locator.count()
        for i in range(count):
            btn = skip_locator.nth(i)
            if btn.is_visible():
                txt = (btn.inner_text() or "").strip()
                print(f"\n[*] [Condition A] Audio/Speech prompt detected: '{txt}'. Skipping...")
                btn.click()
                time.sleep(1.0)

                # Advance past the skip confirmation
                cont = page.locator(
                    '[data-test="player-next"], button:has-text("CONTINUE"), button:has-text("Continue")'
                ).first
                if cont.is_visible() and cont.is_enabled():
                    cont.click()
                    time.sleep(1.5)
                return True
    except Exception as e:
        print(f"[!] Note checking skips: {e}")

    return False


def check_and_handle_typing(page: Page, max_attempts: int = 2) -> bool:
    """
    Condition B: Auto-Solve Typing Questions with Human Handoff Fallback.
    Detects visible text inputs (<input type="text">, <textarea>, [contenteditable="true"]).
    Attempts auto-solving up to max_attempts; falls back cleanly to manual human handoff
    if no answer is determined, CHECK fails to enable, or submission does not advance.
    """
    typing_selector = (
        'input[type="text"]:visible, textarea:visible, [contenteditable="true"]:visible, [data-test="challenge-text-input"]:visible'
    )
    typing_loc = page.locator(typing_selector)

    try:
        if typing_loc.count() == 0:
            return False
    except Exception:
        return False

    tried_answers = set()
    for attempt in range(1, max_attempts + 1):
        print(f"\n[*] [Condition B] Typing question detected. Auto-solve attempt {attempt}/{max_attempts}...")
        result = solve_typing_challenge(page, typing_loc.first)
        answer = (result.get("text") or "").strip()
        answer_key = answer.lower()

        if not answer or not result.get("success"):
            reason = result.get("reason") or "CHECK button not enabled"
            print(f"[!] [Condition B] Auto-solve did not succeed ({reason}). Falling back to manual handoff.")
            break

        if answer_key in tried_answers:
            print(f"[!] [Condition B] Answer '{answer}' was already tried. Avoiding loop and falling back to manual handoff.")
            break

        tried_answers.add(answer_key)
        handle_check_and_continue(page)

        if is_lesson_completed(page):
            print("[+] [Condition B] Lesson reached completion after typing auto-solve!")
            return True

        try:
            if page.locator(typing_selector).count() == 0:
                print("[+] [Condition B] Typing question solved and advanced!\n")
                return True
        except Exception:
            return True

        print(f"[!] [Condition B] Still on typing screen after submitting attempt {attempt}/{max_attempts}.")

    print("\n" + "!" * 65)
    print("[!] [Condition B] Human intervention required for typing question.")
    print("    Waiting for user to type answer and click CHECK / CONTINUE...")
    print("!" * 65)

    while True:
        page.wait_for_timeout(2000)

        # Check if lesson ended during human handoff
        if is_lesson_completed(page):
            print("[+] Lesson reached completion during human handoff!")
            return True

        # Check if the input field is gone (meaning user clicked Check and advanced)
        active_inputs = page.locator(typing_selector)
        try:
            if active_inputs.count() == 0:
                print("[+] [Human Handoff] Question solved! Resuming bot automation...\n")
                time.sleep(1.5)
                return True
        except Exception:
            return True


def is_lesson_completed(page: Page) -> bool:
    """Checks if the active lesson or story has completed."""
    current_url = page.url.lower()

    # Returned to main dashboard
    if "duolingo.com/learn" in current_url and "lesson" not in current_url and "stories" not in current_url:
        return True

    # End lesson / story UI markers
    end_indicators = [
        '[data-test="session-end-reward"]',
        '[data-test="end-lesson-continue"]',
        '[data-test="story-end-continue"]',
        '[data-test="stories-player-done"]',
        'button:has-text("CLAIM REWARD")',
        'button:has-text("REVIEW LESSON")',
        'h2:has-text("Lesson Complete")',
        'h2:has-text("Practice Complete")',
        'h2:has-text("Story Complete")',
        'h1:has-text("Story Complete")',
    ]
    for sel in end_indicators:
        try:
            if page.locator(sel).first.is_visible():
                return True
        except Exception:
            continue

    return False


def finalize_lesson(page: Page):
    """Clicks through any post-lesson or post-story reward screens until returned to /learn."""
    print("\n[+] [Lesson Complete] Processing end-of-lesson reward screens...")
    for _ in range(12):
        current_url = page.url.lower()
        if "duolingo.com/learn" in current_url and "lesson" not in current_url and "stories" not in current_url:
            break

        cont = page.locator(
            '[data-test="player-next"], [data-test="end-lesson-continue"], '
            '[data-test="story-end-continue"], [data-test="stories-player-done"], '
            '[data-test="stories-player-continue"], '
            'button:has-text("CONTINUE"), button:has-text("Continue"), '
            'button:has-text("CLAIM REWARD"), button:has-text("CLAIM XP")'
        ).first
        try:
            if cont.is_visible() and cont.is_enabled():
                cont.click(timeout=3000)
                time.sleep(2.0)
            else:
                time.sleep(1.0)
        except PlaywrightTimeoutError:
            time.sleep(1.0)
        except Exception:
            time.sleep(1.0)

    clear_session_challenges()
    print("[+] Successfully returned to Duolingo dashboard (/learn)!\n")


# ------------------------------------------------------------------------------
# 4. Dashboard Entry (SoM + Explicit Skips + Start Click)
# ------------------------------------------------------------------------------
def _is_listening_or_speaking_popup(page: Page) -> bool:
    """
    Checks if the currently open dashboard popup/modal is a listening or speaking lesson.
    Strictly checks actual popover/dialog/tooltip/modal containers or a visible
    'DO THIS LATER' button — never scans the full page 'body'.
    """
    try:
        do_later_btn = page.locator(
            'button:has-text("DO THIS LATER"), button:has-text("Do this later"), '
            '[role="button"]:has-text("DO THIS LATER"), [role="button"]:has-text("Do this later")'
        ).first
        if do_later_btn.is_visible():
            return True
    except Exception:
        pass

    popup_text_selectors = [
        '[data-test*="popover"]',
        '[role="dialog"]',
        '[role="tooltip"]',
        '[data-test="modal"]',
    ]
    for sel in popup_text_selectors:
        try:
            locs = page.locator(sel)
            count = min(locs.count(), 5)
            for i in range(count):
                loc = locs.nth(i)
                if loc.is_visible():
                    txt = (loc.inner_text() or "").upper()
                    if "DO THIS LATER" in txt:
                        return True
                    if "LISTEN +" in txt or "SPEAK +" in txt or "LISTEN+" in txt or "SPEAK+" in txt:
                        return True
        except Exception:
            continue
    return False


def _click_do_this_later(page: Page) -> bool:
    """Clicks 'DO THIS LATER' to skip listening/speaking path nodes."""
    do_later_loc = page.locator(
        'button:has-text("DO THIS LATER"), button:has-text("Do this later"), '
        '[role="button"]:has-text("DO THIS LATER"), [role="button"]:has-text("Do this later")'
    ).first
    try:
        if do_later_loc.is_visible():
            print("[*] [Skip Node] Clicking 'DO THIS LATER' to bypass listening/speaking node...")
            do_later_loc.click()
            time.sleep(2.0)
            return True
    except Exception as e:
        print(f"[!] Note clicking DO THIS LATER: {e}")
    return False


def _is_blocked_popup_content(page: Page) -> tuple[bool, str]:
    """
    Strictly checks actual popup/popover/dialog/tooltip/modal containers (never 'body')
    for non-normal lesson markers: STORY, RADIO, LISTEN +, SPEAK +, DO THIS LATER,
    or audio/speaking practice text.
    Returns (is_blocked, matched_reason).
    """
    try:
        do_later_btn = page.locator(
            'button:has-text("DO THIS LATER"), button:has-text("Do this later"), '
            '[role="button"]:has-text("DO THIS LATER"), [role="button"]:has-text("Do this later")'
        ).first
        if do_later_btn.is_visible():
            return True, "DO THIS LATER"
    except Exception:
        pass

    blocked_tokens = (
        "DO THIS LATER",
        "LISTEN +",
        "LISTEN+",
        "SPEAK +",
        "SPEAK+",
        "STORY",
        "RADIO",
        "AUDIO LESSON",
        "SPEAKING PRACTICE",
        "LISTENING PRACTICE",
    )
    popup_text_selectors = [
        '[data-test*="popover"]',
        '[role="dialog"]',
        '[role="tooltip"]',
        '[data-test="modal"]',
    ]
    for sel in popup_text_selectors:
        try:
            locs = page.locator(sel)
            count = min(locs.count(), 5)
            for i in range(count):
                loc = locs.nth(i)
                if loc.is_visible():
                    txt = (loc.inner_text() or "").upper()
                    for tok in blocked_tokens:
                        if tok in txt:
                            return True, tok
        except Exception:
            continue
    return False, ""


def _is_in_lesson_view(page: Page) -> bool:
    """Returns True when the browser has actually entered a lesson, practice session, or story."""
    url_lower = (page.url or "").lower()
    if "/lesson" in url_lower or "/stories" in url_lower:
        return True
    if "/practice" in url_lower and "/practice-hub" not in url_lower:
        return True

    for sel in (
        '[data-test="player-next"]',
        '[data-test="challenge-header"]',
        '[data-test="story-start"]',
        '[data-test="stories-player-continue"]',
    ):
        try:
            if page.locator(sel).first.is_visible():
                return True
        except Exception:
            continue
    return False


def _is_on_dashboard_learn(page: Page) -> bool:
    """Returns True if browser is on /learn or /practice-hub with no lesson markers visible."""
    url_lower = (page.url or "").lower()
    if _is_in_lesson_view(page):
        return False
    return ("/learn" in url_lower) or ("/practice-hub" in url_lower)


def _wait_until_in_lesson(page: Page, timeout_sec: float = 8.0, poll_sec: float = 0.5) -> bool:
    """Polls up to timeout_sec to confirm the page actually entered a lesson."""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if _is_in_lesson_view(page):
            return True
        time.sleep(poll_sec)
    return _is_in_lesson_view(page)


def _get_visible_popup_button_texts(page: Page) -> list[str]:
    """Returns a concise snippet of visible non-nav popup button texts for diagnostics (no secrets)."""
    try:
        return page.evaluate("""() => {
            const texts = [];
            const seen = new Set();
            const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
            for (const el of btns) {
                const s = window.getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') continue;
                if (el.closest('[data-test*="-nav"], [data-test="practice-hub-nav"], [data-test="home-nav"], [role="navigation"], nav, aside')) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 20 || r.height < 16 || r.bottom < 0 || r.top > window.innerHeight) continue;
                const cx = r.left + r.width / 2;
                if (cx < window.innerWidth * 0.18 || cx > window.innerWidth * 0.82) continue;
                const t = (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 40);
                if (t && !seen.has(t)) {
                    seen.add(t);
                    texts.push(t);
                }
                if (texts.length >= 6) break;
            }
            return texts;
        }""") or []
    except Exception:
        return []


def _try_click_popup_practice_button(page: Page) -> bool:
    """
    Clicks the regular PRACTICE / REVIEW button inside an open completed-lesson popup.
    Strictly excludes navigation/sidebar elements, non-button links, and promo/challenge labels
    (LEGENDARY, SKIP, JUMP, SUPER, FREE, MONTH, STORY, RADIO, LISTEN, SPEAK).
    """
    avoid_words = (
        "LEGENDARY", "SKIP", "JUMP", "SUPER", "FREE", "MONTH",
        "STORY", "RADIO", "LISTEN", "SPEAK",
    )
    popup_selectors = (
        '[data-test*="popover"]',
        '[role="dialog"]',
        '[role="tooltip"]',
        '[data-test="modal"]',
    )

    # 1. Deterministic DOM match inside known popup containers (button / role="button" only)
    container_matches = []
    for p_sel in popup_selectors:
        try:
            containers = page.locator(p_sel)
            for ci in range(min(containers.count(), 5)):
                box = containers.nth(ci)
                if not box.is_visible():
                    continue
                found = box.evaluate("""(container, avoidWords) => {
                    const vpW = window.innerWidth;
                    const btns = Array.from(container.querySelectorAll('button, [role="button"]'));
                    const out = [];
                    for (const el of btns) {
                        const s = window.getComputedStyle(el);
                        if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') continue;
                        if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') continue;
                        if (el.closest('[data-test*="-nav"], [data-test="practice-hub-nav"], [data-test="home-nav"], a[href*="/practice-hub"], a[href="/learn"], [role="navigation"], nav, aside')) continue;
                        if (el.matches('[data-test*="-nav"], [data-test="practice-hub-nav"], [data-test="home-nav"]')) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width < 30 || r.height < 20 || r.bottom < 0 || r.top > window.innerHeight) continue;
                        const cx = r.left + r.width / 2;
                        if (cx < vpW * 0.22 || cx > vpW * 0.78) continue;
                        const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().toUpperCase();
                        if (!txt || !(txt.includes('PRACTICE') || txt.includes('REVIEW'))) continue;
                        if (avoidWords.some(bad => txt.includes(bad))) continue;
                        out.push({
                            text: txt,
                            tag: el.tagName,
                            data_test: el.getAttribute('data-test') || '',
                            x: Math.round(cx),
                            y: Math.round(r.top + r.height / 2),
                            hasXp: txt.includes('+') && txt.includes('XP'),
                        });
                    }
                    return out;
                }""", list(avoid_words))
                container_matches.extend(found or [])
        except Exception:
            continue

    if container_matches:
        xp_matches = [m for m in container_matches if m.get("hasXp")]
        pick = xp_matches[0] if xp_matches else container_matches[0]
        page.mouse.click(pick["x"], pick["y"])
        print(
            f"[+] [Streak-Safe] Clicked safe popup button: '{pick['text']}' "
            f"(tag={pick['tag']}, data-test='{pick['data_test']}', at=({pick['x']}, {pick['y']}))"
        )
        return True

    # 1b. Direct center-column button scan (handles Duolingo popovers lacking role="dialog")
    try:
        direct_candidates = page.evaluate("""(avoidWords) => {
            const vpW = window.innerWidth;
            const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
            const matches = [];
            for (const el of btns) {
                const s = window.getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') continue;
                if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') continue;
                // Strictly exclude nav/sidebar elements and raw path nodes
                if (el.matches('[data-test*="-nav"], [data-test="practice-hub-nav"], [data-test="home-nav"], a[href*="/practice-hub"], a[href="/learn"]')) continue;
                if (el.closest('[data-test*="-nav"], [data-test="practice-hub-nav"], [data-test="home-nav"], a[href*="/practice-hub"], a[href="/learn"], [role="navigation"], nav, aside')) continue;
                const dt = (el.getAttribute('data-test') || '').toLowerCase();
                if (dt.includes('skill-path-state') || dt.includes('path-level') || dt.includes('lesson-node')) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 40 || r.height < 20 || r.bottom < 0 || r.top > window.innerHeight) continue;
                const cx = r.left + r.width / 2;
                if (cx < vpW * 0.22 || cx > vpW * 0.78) continue;
                const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().toUpperCase();
                if (!txt || txt.length > 40) continue;
                if (!(txt.includes('PRACTICE') || txt.includes('REVIEW'))) continue;
                if (avoidWords.some(bad => txt.includes(bad))) continue;
                matches.push({
                    text: txt,
                    tag: el.tagName,
                    data_test: el.getAttribute('data-test') || '',
                    x: Math.round(cx),
                    y: Math.round(r.top + r.height / 2),
                    hasXp: txt.includes('+') && txt.includes('XP'),
                });
            }
            return matches;
        }""", list(avoid_words))
        # Strongly prefer unambiguous "PRACTICE +X XP" / "REVIEW +X XP" over bare labels
        xp_matches = [m for m in direct_candidates if m.get("hasXp")]
        chosen_list = xp_matches if len(xp_matches) == 1 else (direct_candidates if len(direct_candidates) == 1 else [])
        if len(chosen_list) == 1:
            pick = chosen_list[0]
            page.mouse.click(pick["x"], pick["y"])
            print(
                f"[+] [Streak-Safe] Clicked safe popup button directly: '{pick['text']}' "
                f"(tag={pick['tag']}, data-test='{pick['data_test']}', at=({pick['x']}, {pick['y']}))"
            )
            return True
    except Exception:
        pass

    # 2. SoM fallback scoped to the popup (single safe PRACTICE/REVIEW tag clicks without LLM)
    try:
        tag_map_popup = inject_som_tags(page, mode="dashboard_popup")
        if not tag_map_popup:
            return False

        vp = page.evaluate("({w: window.innerWidth})")
        vp_w = vp.get("w", 1440) or 1440
        safe_tags = {
            tid: info
            for tid, info in tag_map_popup.items()
            if not any(bad in (info.get("text") or "").upper() for bad in avoid_words)
            and (info.get("tag_name") or "").upper() != "A"
            and "-nav" not in (info.get("data_test") or "").lower()
            and (vp_w * 0.22 <= info.get("x", 0) <= vp_w * 0.78)
        }
        if not safe_tags:
            remove_som_tags(page)
            return False

        practice_tags = {
            tid: info
            for tid, info in safe_tags.items()
            if "PRACTICE" in (info.get("text") or "").upper() or "REVIEW" in (info.get("text") or "").upper()
        }
        xp_practice_tags = {
            tid: info
            for tid, info in practice_tags.items()
            if "+" in (info.get("text") or "").upper() and "XP" in (info.get("text") or "").upper()
        }
        single_pick_pool = xp_practice_tags if len(xp_practice_tags) == 1 else practice_tags
        if len(single_pick_pool) == 1:
            only_tid = next(iter(single_pick_pool.keys()))
            info = single_pick_pool[only_tid]
            remove_som_tags(page)
            print(
                f"[+] [Streak-Safe] Clicked unambiguous popup button [{only_tid}] ('{info.get('text')}') "
                f"(tag={info.get('tag_name')}, data-test='{info.get('data_test')}', at=({info.get('x')}, {info.get('y')}))"
            )
            execute_som_clicks(page, [only_tid], single_pick_pool)
            return True

        screenshot_popup_path = BASE_DIR / "dashboard_popup_som.png"
        page.screenshot(path=str(screenshot_popup_path), full_page=False)
        action_data = get_som_action(
            screenshot_popup_path,
            tag_map=safe_tags,
            system_prompt=POPUP_PRACTICE_SYSTEM_PROMPT,
            user_prompt=(
                "Click ONLY the regular PRACTICE or REVIEW button (e.g., 'PRACTICE +5 XP'). "
                "Never click LEGENDARY, SKIP, JUMP, or SUPER buttons."
            ),
        )
        target_tags = [t for t in (action_data.get("target_tags") or []) if t in safe_tags]
        remove_som_tags(page)
        if not target_tags:
            return False
        info = safe_tags[target_tags[0]]
        print(
            f"[+] [Streak-Safe] Clicking popup PRACTICE button (Tag [{target_tags[0]}]): '{info.get('text')}' "
            f"(tag={info.get('tag_name')}, data-test='{info.get('data_test')}', at=({info.get('x')}, {info.get('y')}))"
        )
        execute_som_clicks(page, [target_tags[0]], safe_tags)
        return True
    except Exception as e:
        remove_som_tags(page)
        print(f"[!] [Streak-Safe] Popup PRACTICE fallback failed: {e}")
        return False


def _click_marked_active_node(page: Page, meta: Optional[Dict[str, Any]]) -> bool:
    """Clicks the node marked [data-som-id="active-candidate"] using fresh bbox coords."""
    try:
        loc = page.locator('[data-som-id="active-candidate"]').first
        if loc.count() > 0:
            loc.scroll_into_view_if_needed(timeout=3000)
            time.sleep(0.15)
            box = loc.bounding_box()
            if box and box["width"] > 0 and box["height"] > 0:
                page.mouse.click(round(box["x"] + box["width"] / 2), round(box["y"] + box["height"] / 2))
                return True
    except Exception as e:
        print(f"[!] [Dashboard] Note clicking active candidate: {e}")
    if meta and "x" in meta and "y" in meta:
        page.mouse.click(meta["x"], meta["y"])
        return True
    return False


def _dismiss_chest_reward(
    page: Page,
    poll_timeout_sec: float = 5.0,
    poll_interval_sec: float = 0.5,
    max_passes: int = 2,
) -> bool:
    """
    Waits for the chest opening animation and dismisses safe reward buttons
    (CONTINUE, CLAIM, GOT IT, AWESOME, OK, NO THANKS, MAYBE LATER, NOT NOW).
    Strictly avoids promo/shop buttons (TRY SUPER, FREE TRIAL, SUPER, SHOP, BUY, UPGRADE).
    Only presses Escape after the full polling window elapses with no safe button.
    """
    avoid_words = ("TRY SUPER", "FREE TRIAL", "START MY FREE", "SUPER", "SHOP", "BUY", "UPGRADE", "FREE MONTH")
    safe_words = ("CONTINUE", "CLAIM", "GOT IT", "AWESOME", "OK", "NO THANKS", "MAYBE LATER", "NOT NOW")
    dismissed_any = False

    def _find_safe_reward_button():
        return page.evaluate("""(args) => {
            const safeWords = args.safeWords;
            const avoidWords = args.avoidWords;
            const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
            for (const el of btns) {
                const s = window.getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') continue;
                if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') continue;
                if (el.closest('[data-test*="-nav"], [data-test="global-nav"], [role="navigation"], nav, aside')) continue;
                const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().toUpperCase();
                if (!txt || txt.length > 40) continue;
                if (avoidWords.some(bad => txt.includes(bad))) continue;
                if (safeWords.some(ok => txt === ok || txt.startsWith(ok + ' ') || txt.includes(ok))) {
                    const r = el.getBoundingClientRect();
                    if (r.width >= 30 && r.height >= 20 && r.bottom >= 0 && r.top <= window.innerHeight) {
                        return { text: txt, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
                    }
                }
            }
            return null;
        }""", {"safeWords": list(safe_words), "avoidWords": list(avoid_words)})

    for pass_idx in range(max_passes):
        wait_budget = poll_timeout_sec if pass_idx == 0 else 1.5
        start_ts = time.time()
        picked = None
        while time.time() - start_ts < wait_budget:
            try:
                picked = _find_safe_reward_button()
            except Exception as e:
                print(f"[!] [Chest] Note scanning reward button: {e}")
                picked = None
            if picked:
                break
            time.sleep(poll_interval_sec)

        if picked:
            page.mouse.click(picked["x"], picked["y"])
            elapsed = time.time() - start_ts
            print(f"[+] [Chest] Dismissed reward button: '{picked['text']}' (after {elapsed:.1f}s wait)")
            dismissed_any = True
            time.sleep(1.0)
        else:
            break

    if not dismissed_any:
        print(f"[*] [Chest] No safe reward button appeared after {poll_timeout_sec:.1f}s wait; pressing Escape to dismiss popup.")
        page.keyboard.press("Escape")
    return dismissed_any


def _find_and_click_map_skip_button(page: Page, wait_sec: float = 2.5, poll_sec: float = 0.4) -> bool:
    """
    Polls briefly for the audio/radio popover to render, then finds and clicks an explicit
    map skip button (DO THIS LATER, or a safe SKIP button that is NOT JUMP/SUPER/LEGENDARY/TRY/FREE/MONTH)
    across visible enabled button, [role="button"], or non-nav <a> elements (case-insensitive).
    """
    avoid_words = ("JUMP", "SUPER", "LEGENDARY", "TRY", "FREE", "MONTH")
    deadline = time.time() + max(0.0, wait_sec)

    while True:
        # 1. Highest priority: exact DO THIS LATER
        try:
            do_later_found = page.evaluate("""() => {
                const els = Array.from(document.querySelectorAll('button, [role="button"], a'));
                for (const el of els) {
                    const s = window.getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') continue;
                    if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') continue;
                    if (el.closest('[data-test*="-nav"], [data-test="global-nav"], [role="navigation"], nav, aside')) continue;
                    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().toUpperCase();
                    if (!txt.includes('DO THIS LATER')) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width >= 20 && r.height >= 16 && r.bottom >= 0 && r.top <= window.innerHeight) {
                        return { text: txt, tag: el.tagName, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
                    }
                }
                return null;
            }""")
            if do_later_found:
                page.mouse.click(do_later_found["x"], do_later_found["y"])
                print(
                    f"[+] [Skip Node] Clicked 'DO THIS LATER' "
                    f"(tag={do_later_found['tag']}, at=({do_later_found['x']}, {do_later_found['y']}))."
                )
                time.sleep(2.0)
                return True
        except Exception:
            pass

        # 2. Secondary: explicit popup SKIP button (never JUMP/SUPER/LEGENDARY/TRY/FREE/MONTH)
        try:
            picked = page.evaluate("""(avoidWords) => {
                const els = Array.from(document.querySelectorAll('button, [role="button"], a'));
                for (const el of els) {
                    const s = window.getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') continue;
                    if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') continue;
                    if (el.closest('[data-test*="-nav"], [data-test="global-nav"], [role="navigation"], nav, aside')) continue;
                    const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().toUpperCase();
                    if (!txt || txt.length > 35) continue;
                    if (!txt.includes('SKIP')) continue;
                    if (avoidWords.some(bad => txt.includes(bad))) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width >= 20 && r.height >= 16 && r.bottom >= 0 && r.top <= window.innerHeight) {
                        return { text: txt, tag: el.tagName, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
                    }
                }
                return null;
            }""", list(avoid_words))
            if picked:
                page.mouse.click(picked["x"], picked["y"])
                print(f"[+] [Skip Node] Clicked safe map skip button: '{picked['text']}'")
                time.sleep(2.0)
                return True
        except Exception:
            pass

        if time.time() >= deadline:
            break
        time.sleep(poll_sec)

    return False


def _mark_active_candidate_skipped(
    page: Page,
    meta: Optional[Dict[str, Any]],
    skipped_keys: set[str],
) -> None:
    """
    Marks the just-skipped node with data-dss-skipped="1" and records a short-lived
    spatial+label key (round(cx/25)|round(docY/25)|label) so it won't be re-clicked
    while the map animation finishes, without blocking unrelated nodes sharing the same label.
    """
    try:
        info = page.evaluate("""() => {
            const el = document.querySelector('[data-som-id="active-candidate"]');
            if (!el) return null;
            el.setAttribute('data-dss-skipped', '1');
            const r = el.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            const docY = r.top + r.height / 2 + window.scrollY;
            const lbl = (el.innerText || el.getAttribute('aria-label') || '').toLowerCase().replace(/\\s+/g, ' ').trim();
            return { key: `${Math.round(cx / 25)}|${Math.round(docY / 25)}|${lbl}`, lbl };
        }""")
        if info and info.get("key"):
            skipped_keys.add(info["key"])
            return
    except Exception:
        pass

    if meta and "x" in meta and "y" in meta:
        lbl = str(meta.get("text") or meta.get("aria_label") or "").lower().strip()
        lbl = re.sub(r"\s+", " ", lbl)
        skipped_keys.add(f"{round(meta['x'] / 25)}|{round(meta['y'] / 25)}|{lbl}")


def _wait_for_skip_transition(page: Page, popover_wait_sec: float = 2.0, settle_sec: float = 2.2) -> None:
    """Waits for the 'DO THIS LATER' popover to disappear and lets the unlock animation settle."""
    deadline = time.time() + popover_wait_sec
    while time.time() < deadline:
        try:
            still_open = page.locator(
                'button:has-text("DO THIS LATER"):visible, [role="button"]:has-text("DO THIS LATER"):visible'
            ).count() > 0
            if not still_open:
                break
        except Exception:
            break
        time.sleep(0.25)
    print(f"[*] [Skip Node] Waiting {settle_sec:.1f}s for node-unlock animation to settle...")
    time.sleep(settle_sec)


def _try_click_popup_start_button(page: Page) -> bool:
    """
    Deterministically clicks an unambiguous active-lesson START / START +X XP (or
    PRACTICE +X XP on active 'Practice' nodes) button inside the center column,
    strictly excluding sidebars/nav and LEGENDARY/SUPER/FREE/SKIP/JUMP/DO THIS LATER.
    """
    avoid_words = (
        "LEGENDARY", "SUPER", "FREE", "MONTH", "SKIP", "JUMP",
        "DO THIS LATER", "LISTEN", "SPEAK", "RADIO", "TRY",
    )
    try:
        candidates = page.evaluate("""(avoidWords) => {
            const vpW = window.innerWidth;
            const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
            const out = [];
            for (const el of btns) {
                const s = window.getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') continue;
                if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') continue;
                if (el.matches('[data-test*="-nav"], [data-test="practice-hub-nav"], [data-test="home-nav"], a[href*="/practice-hub"], a[href="/learn"]')) continue;
                if (el.closest('[data-test*="-nav"], [data-test="practice-hub-nav"], [data-test="home-nav"], a[href*="/practice-hub"], a[href="/learn"], [role="navigation"], nav, aside')) continue;
                const dt = (el.getAttribute('data-test') || '').toLowerCase();
                if (dt.includes('skill-path-state') || dt.includes('path-level') || dt.includes('lesson-node')) continue;
                const r = el.getBoundingClientRect();
                if (r.width < 40 || r.height < 20 || r.bottom < 0 || r.top > window.innerHeight) continue;
                const cx = r.left + r.width / 2;
                if (cx < vpW * 0.22 || cx > vpW * 0.78) continue;
                const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().toUpperCase();
                if (!txt || txt.length > 40) continue;
                if (avoidWords.some(bad => txt.includes(bad))) continue;
                const isStart = txt === 'START' || txt.startsWith('START ') || txt.startsWith('START+');
                const isPracticeXp = txt.includes('PRACTICE') && txt.includes('+') && txt.includes('XP');
                const isContinueXp = txt.includes('CONTINUE') && txt.includes('+') && txt.includes('XP');
                if (!(isStart || isPracticeXp || isContinueXp)) continue;
                out.push({
                    text: txt,
                    tag: el.tagName,
                    data_test: el.getAttribute('data-test') || '',
                    x: Math.round(cx),
                    y: Math.round(r.top + r.height / 2),
                    hasXp: txt.includes('+') && txt.includes('XP'),
                });
            }
            return out;
        }""", list(avoid_words))
        xp_matches = [m for m in candidates if m.get("hasXp")]
        chosen_list = xp_matches if len(xp_matches) == 1 else (candidates if len(candidates) == 1 else [])
        if len(chosen_list) == 1:
            pick = chosen_list[0]
            page.mouse.click(pick["x"], pick["y"])
            print(
                f"[+] [Step 2/2: Popup Button] Clicked unambiguous popup button directly: '{pick['text']}' "
                f"(tag={pick['tag']}, data-test='{pick['data_test']}', at=({pick['x']}, {pick['y']}))"
            )
            return True
    except Exception:
        pass
    return False


def handle_dashboard_entry(
    page: Page,
    max_attempts: int = 10,
    streak_mode: Optional[str] = None,
) -> bool:
    """
    2-Step AI Dashboard Entry (Double-SoM) with mode-specific routing:
    - 'practice_old': goes straight to completed normal lessons (no chests, no skips).
    - 'safe' (default): opens unlocked chests (max 2), skips Listen/Speak/Radio forward via
      DO THIS LATER (max 5), and falls back to a completed normal lesson ONLY on Story or
      unskippable Listen/Speak/Radio.
    - 'progress': opens unlocked chests (max 2), skips Listen/Speak/Radio forward (max 5),
      and NEVER falls back to completed old lessons.
    """
    mode = (streak_mode or DEFAULT_STREAK_MODE or "safe").strip().lower()
    if mode not in ("safe", "practice_old", "progress"):
        mode = "safe"

    print("\n" + "=" * 65)
    print(f"  DASHBOARD ENTRY: 2-STEP AI SET-OF-MARK (SoM) [Mode: {mode}]")
    print("=" * 65)

    # Attach network interceptor before starting lesson
    setup_network_interceptor(page)

    MAX_CHEST_OPENS = 2
    MAX_MAP_SKIPS = 5
    chest_opens = 0
    map_skips = 0
    tried_completed_keys: set[str] = set()
    skipped_node_keys: set[str] = set()
    use_completed_fallback = (mode == "practice_old")

    for attempt in range(1, max_attempts + 1):
        print(f"\n[*] [Dashboard Entry Attempt {attempt}/{max_attempts}] (mode={mode})")

        # Hard guarantee: 'progress' mode NEVER falls back to old completed lessons
        if mode == "progress":
            use_completed_fallback = False

        # In 'safe' and 'progress', inspect the active node first and classify it
        active_meta = None
        active_type = "normal"
        popup_already_open = False
        if not use_completed_fallback:
            print("[*] [Step 1/2: Path Node] Locating active/latest lesson node on the map...")
            active_meta = scroll_to_active_lesson_node(page, skipped_keys=skipped_node_keys)
            active_type = classify_path_node(active_meta) if active_meta else "normal"
            label = (active_meta or {}).get("text") or (active_meta or {}).get("aria_label") or "(unlabeled)"
            print(f"[*] [Path Node] Classified active node '{label}' as: {active_type}")

            # 1) Unlocked Chest handling (safe & progress only)
            if active_type == "chest":
                if chest_opens >= MAX_CHEST_OPENS:
                    print(f"[!] [Chest] Reached max chest opens ({MAX_CHEST_OPENS}). Stopping chest retries to prevent loops.")
                    if mode == "safe":
                        use_completed_fallback = True
                    else:
                        raise RuntimeError(f"Chest stayed active after {MAX_CHEST_OPENS} open attempts in progress mode.")
                else:
                    chest_opens += 1
                    print(f"[*] [Chest] Opening unlocked path chest ({chest_opens}/{MAX_CHEST_OPENS})...")
                    _click_marked_active_node(page, active_meta)
                    time.sleep(1.5)
                    _dismiss_chest_reward(page, poll_timeout_sec=5.0, poll_interval_sec=0.5)
                    print("[*] [Chest] Waiting 2.2s for closing animation and next path node to settle...")
                    time.sleep(2.2)
                    continue

            # 2) Audio / Radio / Listen / Speak handling: try skip forward FIRST
            if active_type == "audio_or_radio" and not use_completed_fallback:
                print("[*] [Skip Node] Clicking active Listen/Speak/Radio node and waiting for popup...")
                _click_marked_active_node(page, active_meta)
                if map_skips >= MAX_MAP_SKIPS:
                    skip_reason = f"skip cap reached ({MAX_MAP_SKIPS}/{MAX_MAP_SKIPS})"
                    skipped_ok = False
                else:
                    skipped_ok = _find_and_click_map_skip_button(page, wait_sec=2.5, poll_sec=0.4)
                    skip_reason = "no skip button found in popup"
                if skipped_ok:
                    map_skips += 1
                    _mark_active_candidate_skipped(page, active_meta, skipped_node_keys)
                    _wait_for_skip_transition(page, popover_wait_sec=2.0, settle_sec=2.2)
                    print(f"[+] [Skip Node] Skipped forward ({map_skips}/{MAX_MAP_SKIPS}). Re-scanning next active node...")
                    continue
                if skip_reason == "no skip button found in popup":
                    popup_btns = _get_visible_popup_button_texts(page)
                    print(f"[*] [Skip Node] Visible popup buttons: {popup_btns}")
                if mode == "safe":
                    print(f"[!] [Streak-Safe] Cannot skip forward ({skip_reason}). Dismissing and falling back to a completed normal lesson...")
                    page.keyboard.press("Escape")
                    time.sleep(0.8)
                    use_completed_fallback = True
                else:
                    print(f"[*] [Progress Mode] Cannot skip forward ({skip_reason}); proceeding with active node (never falling back to old lesson).")
                    # Popup is already open — jump straight to Step 2/2 START click below!
                    popup_already_open = True

            # 3) Story node handling: safe -> old lesson immediately; progress -> proceed forward
            if active_type == "story" and mode == "safe":
                print(f"[*] [Streak-Safe] Active node ('{label}') is a Story (no map skip button). Falling back to a completed normal lesson...")
                use_completed_fallback = True

        # --------------------------------------------------------------------------
        # Streak-Safe Completed Normal Lesson Path (NEVER used in 'progress' mode)
        # --------------------------------------------------------------------------
        if use_completed_fallback and mode != "progress":
            cand = find_and_scroll_completed_normal_lesson(page, tried_completed_keys)
            if cand:
                tried_completed_keys.add(cand["key"])
                cand_label = cand.get("text") or cand.get("aria_label") or cand.get("data_test") or "completed lesson"
                print(f"[*] [Streak-Safe] Opening completed normal lesson: '{cand_label}'")

                clicked_node = False
                try:
                    cand_loc = page.locator('[data-som-id="completed-candidate"]').first
                    if cand_loc.count() > 0:
                        cand_loc.scroll_into_view_if_needed(timeout=3000)
                        time.sleep(0.15)
                        box = cand_loc.bounding_box()
                        if box and box["width"] > 0 and box["height"] > 0:
                            page.mouse.click(round(box["x"] + box["width"] / 2), round(box["y"] + box["height"] / 2))
                            clicked_node = True
                except Exception as e:
                    print(f"[!] [Streak-Safe] Note clicking candidate node: {e}")

                if not clicked_node:
                    page.mouse.click(cand["x"], cand["y"])

                print("[*] [Step 2/2: Popup Guard] Waiting 2 seconds for popup to animate...")
                page.wait_for_timeout(2000)

                blocked, reason = _is_blocked_popup_content(page)
                if blocked:
                    print(f"[!] [Streak-Safe] Popup rejected (matched '{reason}'). Dismissing with Escape and trying next candidate...")
                    page.keyboard.press("Escape")
                    time.sleep(1.0)
                    continue

                if _try_click_popup_practice_button(page):
                    clear_session_challenges(only_if_older_than=30.0)
                    print("[*] [Streak-Safe] Verifying lesson entry (up to 8s)...")
                    if _wait_until_in_lesson(page, timeout_sec=8.0, poll_sec=0.5):
                        print("[+] [Streak-Safe] Confirmed inside lesson!")
                        return True
                    print(f"[!] [Streak-Safe] Failed to enter lesson after clicking PRACTICE (current URL: {page.url}). Retrying...")
                    if "/practice-hub" in (page.url or "").lower():
                        page.goto(DUOLINGO_LEARN_URL, wait_until="domcontentloaded", timeout=30000)
                        wait_for_dashboard_load(page)
                    else:
                        page.keyboard.press("Escape")
                        time.sleep(0.8)
                    continue

                print("[!] [Streak-Safe] No safe PRACTICE/REVIEW button found on popup. Dismissing and trying next candidate...")
                page.keyboard.press("Escape")
                time.sleep(1.0)
                continue

            # Zero eligible completed normal lessons left / found on map
            print("[*] [Streak-Safe] Zero eligible completed normal lessons available. Falling back safely to active node flow...")
            use_completed_fallback = False
            if active_meta is None:
                scroll_to_active_lesson_node(page)

        # --------------------------------------------------------------------------
        # Step 1: Click already-classified normal node directly; fallback to dashboard_map SoM
        # --------------------------------------------------------------------------
        if not popup_already_open:
            clicked_direct = False
            if active_type == "normal" and active_meta and active_meta.get("found"):
                label = active_meta.get("text") or active_meta.get("aria_label") or "active node"
                print(f"[*] [Step 1/2: Path Node] Clicking already-classified normal node directly: '{label}'")
                clicked_direct = _click_marked_active_node(page, active_meta)
                if clicked_direct:
                    print("[*] [Step 2/2: Popup Button] Waiting 1.8 seconds for popup to fully animate...")
                    page.wait_for_timeout(1800)

            if not clicked_direct:
                print("[*] [Step 1/2: Path Node] Tagging center learning-path map only...")
                tag_map_node = inject_som_tags(page, mode="dashboard_map")
                if not tag_map_node:
                    raise RuntimeError("No interactive nodes detected on the dashboard path!")

                screenshot_node_path = BASE_DIR / "dashboard_node_som.png"
                page.screenshot(path=str(screenshot_node_path), full_page=False)

                active_tags = [tid for tid, info in tag_map_node.items() if info.get("is_active")]
                completed_tags = [tid for tid, info in tag_map_node.items() if info.get("is_completed")]
                locked_tags = [tid for tid, info in tag_map_node.items() if info.get("is_locked")]
                node_hints = (
                    "Identify the current active lesson node (marked with START or unlocked active icon) "
                    "on the center learning path to click. "
                    "Prioritize active nodes over completed or locked nodes."
                )
                if active_tags or completed_tags or locked_tags:
                    node_hints += f" Node metadata — active: {active_tags}, completed: {completed_tags}, locked: {locked_tags}."

                action_data_node = get_som_action(
                    screenshot_node_path,
                    tag_map=tag_map_node,
                    user_prompt=node_hints
                )
                target_tags_node = action_data_node.get("target_tags", [])
                remove_som_tags(page)

                if not target_tags_node:
                    raise ValueError(f"No target_tags returned for dashboard node: {action_data_node}")

                node_tag = target_tags_node[0]
                print(f"[+] [Step 1/2: Path Node] Clicking active lesson node (Tag [{node_tag}])...")
                execute_som_clicks(page, [node_tag], tag_map_node)

                print("[*] [Step 2/2: Popup Button] Waiting 2 seconds for popup to fully animate...")
                page.wait_for_timeout(2000)

        # --------------------------------------------------------------------------
        # Step 2: Handle Popup (Skip Forward First -> Safe Fallback on Story/Unskippable)
        # --------------------------------------------------------------------------
        blocked, reason = _is_blocked_popup_content(page)
        if blocked:
            is_story_popup = ("STORY" in reason)
            if not is_story_popup and not popup_already_open and map_skips < MAX_MAP_SKIPS:
                if _find_and_click_map_skip_button(page):
                    map_skips += 1
                    _mark_active_candidate_skipped(page, active_meta, skipped_node_keys)
                    _wait_for_skip_transition(page, popover_wait_sec=2.0, settle_sec=2.2)
                    print(f"[+] [Skip Node] Skipped popup forward ({map_skips}/{MAX_MAP_SKIPS}). Re-scanning next active node...")
                    continue

            if mode == "safe":
                print(f"[!] [Streak-Safe] Active popup matched '{reason}' with no map skip available. Dismissing and switching to a completed normal lesson...")
                page.keyboard.press("Escape")
                time.sleep(0.8)
                use_completed_fallback = True
                continue
            else:
                print(f"[*] [Progress Mode] Active popup matched '{reason}' (no skip available); proceeding forward into active lesson.")

        # Check for speech/audio prompt in popup if present
        check_and_handle_audio_skips(page)

        # Deterministic fast-path for unambiguous START / START +X XP button (no LLM call)
        if _try_click_popup_start_button(page):
            clear_session_challenges(only_if_older_than=30.0)
            print("[*] [Dashboard Entry] Verifying lesson entry (up to 8s)...")
            if _wait_until_in_lesson(page, timeout_sec=8.0, poll_sec=0.5):
                print("[+] Confirmed inside lesson!")
                return True
            print(f"[!] [Dashboard Entry] Did not enter a lesson after clicking START (current URL: {page.url}). Retrying...")
            if "/practice-hub" in (page.url or "").lower():
                page.goto(DUOLINGO_LEARN_URL, wait_until="domcontentloaded", timeout=30000)
                wait_for_dashboard_load(page)
            else:
                page.keyboard.press("Escape")
                time.sleep(0.8)
            continue

        print("[*] [Step 2/2: Popup Button] Tagging popup elements with SoM...")
        tag_map_popup = inject_som_tags(page, mode="dashboard_popup")
        if not tag_map_popup:
            print("[!] [Step 2/2: Popup Button] No interactive elements found on the popup (likely mid-animation). Pressing Escape and retrying...")
            page.keyboard.press("Escape")
            time.sleep(1.0)
            continue

        screenshot_popup_path = BASE_DIR / "dashboard_popup_som.png"
        page.screenshot(path=str(screenshot_popup_path), full_page=False)

        print("[*] [Step 2/2: Popup Button] Requesting LLM decision with Valid Tags and STRICT NEGATIVE PROMPT...")
        action_data_popup = get_som_action(
            screenshot_popup_path,
            tag_map=tag_map_popup,
            system_prompt=POPUP_START_SYSTEM_PROMPT,
            user_prompt=(
                "You are looking at a popup for a Duolingo lesson. Identify the correct tag for the main 'START' or 'CONTINUE' button "
                "that begins the exercise (often showing +XP). Do NOT click any promotional banners or ads."
            )
        )
        target_tags_popup = action_data_popup.get("target_tags", [])
        remove_som_tags(page)

        # Safeguard 1: Single-Tag Fast-Path fallback
        if len(tag_map_popup) == 1:
            only_tag = list(tag_map_popup.keys())[0]
            if not target_tags_popup or target_tags_popup[0] not in tag_map_popup:
                print(f"[*] [Step 2/2: Fast-Path] tag_map_popup has only 1 tag [{only_tag}]. "
                      f"Overriding LLM output {target_tags_popup} with [{only_tag}].")
                target_tags_popup = [only_tag]

        if not target_tags_popup:
            raise ValueError(f"No target_tags returned for popup start button: {action_data_popup}")

        start_tag = target_tags_popup[0]
        # Only clear stale challenges older than 30s so a freshly preloaded /sessions payload is preserved
        clear_session_challenges(only_if_older_than=30.0)
        print(f"[+] [Step 2/2: Popup Button] Clicking popup START button (Tag [{start_tag}])...")
        execute_som_clicks(page, [start_tag], tag_map_popup)

        # Verify actual lesson entry (up to 8s) before leaving handle_dashboard_entry
        print("[*] [Dashboard Entry] Verifying lesson entry (up to 8s)...")
        if _wait_until_in_lesson(page, timeout_sec=8.0, poll_sec=0.5):
            print("[+] Confirmed inside lesson!")
            return True

        print(f"[!] [Dashboard Entry] Did not enter a lesson after clicking START (current URL: {page.url}). Retrying...")
        if "/practice-hub" in (page.url or "").lower():
            page.goto(DUOLINGO_LEARN_URL, wait_until="domcontentloaded", timeout=30000)
            wait_for_dashboard_load(page)
        else:
            page.keyboard.press("Escape")
            time.sleep(0.8)
        continue

    raise RuntimeError(
        f"Failed to enter a Duolingo lesson after {max_attempts} dashboard attempts (current URL: {page.url})."
    )


# ------------------------------------------------------------------------------
# 5. Core In-Lesson Loop & Unknown/Stalled Challenge Fallback
# ------------------------------------------------------------------------------
def _get_challenge_fingerprint(page: Page) -> str:
    """Returns a concise fingerprint of the currently visible challenge for stall detection."""
    try:
        info = page.evaluate("""() => {
            const root = document.querySelector('[data-test*="challenge"]') || document.querySelector('main') || document.body;
            const header = document.querySelector('[data-test="challenge-header"]');
            const hText = header ? (header.innerText || '').trim() : '';
            const bodyText = (root.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 180);
            const dt = root.getAttribute('data-test') || '';
            return `${dt}|${hText}|${bodyText}`;
        }""")
        return (info or "").strip()
    except Exception:
        return ""


def _log_unknown_challenge_diagnostic(page: Page, reason: str) -> None:
    """Logs concise, secret-free diagnostics for unsupported/stalled exercise types."""
    try:
        diag = page.evaluate("""() => {
            const root = document.querySelector('[data-test*="challenge"]') || document.querySelector('main') || document.body;
            const header = document.querySelector('[data-test="challenge-header"]');
            const heading = header ? (header.innerText || '').replace(/\\s+/g, ' ').trim() : '';
            const textPreview = (root.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 180);
            const dataTests = Array.from(new Set(
                Array.from(root.querySelectorAll('[data-test]'))
                    .map(el => el.getAttribute('data-test'))
                    .filter(Boolean)
            )).slice(0, 15);
            const hasSelect = !!root.querySelector('select');
            const hasScrollable = Array.from(root.querySelectorAll('*')).some(el => {
                if (el === document.body || el === document.documentElement) return false;
                const cs = window.getComputedStyle(el);
                const ov = (cs.overflowY || '') + ' ' + (cs.overflowX || '');
                return (el.scrollHeight > el.clientHeight + 5 || el.scrollWidth > el.clientWidth + 5) &&
                       (el.getAttribute('role') === 'listbox' || ov.includes('auto') || ov.includes('scroll'));
            });
            return { heading, textPreview, dataTests, hasSelect, hasScrollable };
        }""")
        print("\n" + "-" * 65)
        print(f"[!] [Diagnostic] {reason}")
        print(f"    Heading: {diag.get('heading') or '(none)'}")
        print(f"    Text preview: {diag.get('textPreview') or '(empty)'}")
        print(f"    data-test attrs: {diag.get('dataTests')}")
        print(f"    Has <select>: {diag.get('hasSelect')} | Has inner scrollable container: {diag.get('hasScrollable')}")
        print("-" * 65)
    except Exception as e:
        print(f"[!] [Diagnostic] Could not inspect challenge DOM: {e}")


def _wait_for_manual_challenge_resolution(page: Page, prev_fingerprint: str) -> None:
    """
    Pauses automation with a clear banner until the user completes the unknown/stalled
    challenge and clicks Continue (or the lesson finishes).
    """
    print("\n" + "!" * 65)
    print("[!] [Manual Handoff] Unsupported or stalled exercise detected.")
    print("    Please solve this exercise in the browser and click CHECK / CONTINUE.")
    print("    The bot will resume automatically once the screen changes...")
    print("!" * 65)

    while True:
        page.wait_for_timeout(2000)
        if is_lesson_completed(page):
            print("[+] [Manual Handoff] Lesson reached completion!")
            return
        cur_fp = _get_challenge_fingerprint(page)
        if cur_fp and cur_fp != prev_fingerprint:
            print("[+] [Manual Handoff] Screen changed! Resuming bot automation...\n")
            time.sleep(1.0)
            return


def _is_story_mode(page: Page) -> bool:
    """Detects Duolingo Story mode via URL or Story-specific controls."""
    if "stories" in (page.url or "").lower():
        return True
    for sel in ('[data-test="stories-player-continue"]', '[data-test="story-start"]'):
        try:
            if page.locator(sel).first.is_visible():
                return True
        except Exception:
            continue
    return False


def _click_story_start_if_present(page: Page) -> bool:
    """Clicks [data-test="story-start"] safely on Story intro screens."""
    try:
        btn = page.locator('[data-test="story-start"]').first
        if btn.is_visible() and btn.is_enabled():
            print("[*] [Story Mode] Intro screen detected ('story-start'). Starting story...")
            btn.click(timeout=3000)
            time.sleep(1.5)
            return True
    except PlaywrightTimeoutError:
        print("[!] [Story Mode] 'story-start' became unavailable before click.")
    except Exception as e:
        print(f"[!] [Story Mode] Note clicking 'story-start': {e}")
    return False


def _safe_click_button(loc, label: str = "button", timeout_ms: int = 3000) -> bool:
    """Checks visibility + enabled state and clicks with a short timeout; never crashes on disabled."""
    try:
        if loc.is_visible() and loc.is_enabled():
            loc.click(timeout=timeout_ms)
            return True
    except PlaywrightTimeoutError:
        print(f"[*] [{label}] Button became disabled/unavailable before click.")
    except Exception as e:
        print(f"[*] [{label}] Click skipped ({e}).")
    return False


def _wait_for_story_continue_enabled(page: Page, max_wait_sec: float = 3.5, poll_sec: float = 0.5) -> bool:
    """Briefly polls [data-test="stories-player-continue"] in case line audio/animation is finishing."""
    btn = page.locator('[data-test="stories-player-continue"]').first
    deadline = time.time() + max_wait_sec
    while time.time() < deadline:
        try:
            if not btn.is_visible():
                return False
            if btn.is_enabled():
                return True
        except Exception:
            return False
        time.sleep(poll_sec)
    return False


def _scroll_story_to_bottom(page: Page) -> None:
    """Scrolls the active scrollable story container (or window) to the bottom so questions are visible."""
    try:
        page.evaluate("""() => {
            const candidates = Array.from(document.querySelectorAll('main, [role="main"], div')).filter(el => {
                const cs = window.getComputedStyle(el);
                const ov = cs.overflowY || '';
                return el.scrollHeight > el.clientHeight + 20 && (ov === 'auto' || ov === 'scroll' || ov === 'overlay');
            });
            if (candidates.length > 0) {
                candidates.sort((a, b) => (b.scrollHeight - b.clientHeight) - (a.scrollHeight - a.clientHeight));
                candidates[0].scrollTop = candidates[0].scrollHeight;
            }
            window.scrollTo(0, document.body.scrollHeight);
        }""")
        time.sleep(0.35)
    except Exception:
        pass


def _wait_for_manual_story_resolution(page: Page, prev_fingerprint: str) -> None:
    """
    Manual handoff for untaggable/stalled Story questions.
    Waits until stories-player-continue becomes enabled, the screen changes, or the story finishes.
    """
    print("\n" + "!" * 65)
    print("[!] [Story Manual Handoff] Unsupported or untaggable Story question.")
    print("    Please answer this question in the browser.")
    print("    The bot will resume clicking Continue automatically once ready...")
    print("!" * 65)

    while True:
        page.wait_for_timeout(2000)
        if is_lesson_completed(page):
            print("[+] [Story Manual Handoff] Story reached completion!")
            return
        try:
            sc_btn = page.locator('[data-test="stories-player-continue"]').first
            if sc_btn.is_visible() and sc_btn.is_enabled():
                print("[+] [Story Manual Handoff] Continue is enabled again! Resuming...")
                time.sleep(0.5)
                return
        except Exception:
            pass
        cur_fp = _get_challenge_fingerprint(page)
        if cur_fp and cur_fp != prev_fingerprint:
            print("[+] [Story Manual Handoff] Story screen changed! Resuming...")
            time.sleep(0.5)
            return


def _is_all_challenge_controls_disabled(page: Page) -> bool:
    """
    Returns True when a visible challenge has choice/token buttons and ALL of them
    are disabled (typical during the brief lesson-end or grading transition).
    """
    try:
        return bool(page.evaluate("""() => {
            const root = document.querySelector('[data-test*="challenge"]') || document.querySelector('main');
            if (!root) return false;
            const controls = Array.from(root.querySelectorAll(
                '[data-test="challenge-choice"], [data-test="challenge-tap-token"], ' +
                '[data-test*="challenge-choice"], [data-test*="tap-token"], ' +
                '[data-test*="word-bank"] button, [data-test*="choices"] button'
            )).filter(el => {
                const s = window.getComputedStyle(el);
                if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
                const r = el.getBoundingClientRect();
                return r.width >= 16 && r.height >= 16;
            });
            if (controls.length === 0) return false;
            return controls.every(el => {
                if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true' || el.getAttribute('data-disabled') === 'true') {
                    return true;
                }
                const p = el.closest('button, [role="button"]');
                return !!(p && (p.disabled === true || p.hasAttribute('disabled') || p.getAttribute('aria-disabled') === 'true' || p.getAttribute('data-disabled') === 'true'));
            });
        }"""))
    except Exception:
        return False


def _wait_through_lesson_transition(page: Page, max_wait_sec: float = 8.0, poll_sec: float = 0.5) -> bool:
    """
    Polls briefly during a suspected lesson-end/grading transition for completion,
    an enabled CONTINUE button, or active enabled choices. Returns True if resolved.
    """
    deadline = time.time() + max_wait_sec
    while time.time() < deadline:
        if is_lesson_completed(page):
            return True
        try:
            cont = page.locator(
                '[data-test="player-next"], button:has-text("CONTINUE"), button:has-text("Continue")'
            ).first
            if cont.is_visible() and cont.is_enabled() and "CONTINUE" in (cont.inner_text() or "").upper():
                return True
        except Exception:
            pass
        try:
            has_enabled_choice = bool(page.evaluate("""() => {
                const root = document.querySelector('[data-test*="challenge"]') || document.querySelector('main');
                if (!root) return false;
                return Array.from(root.querySelectorAll(
                    '[data-test="challenge-choice"], [data-test="challenge-tap-token"], ' +
                    '[data-test*="challenge-choice"], [data-test*="tap-token"], ' +
                    '[data-test*="word-bank"] button, [data-test*="choices"] button'
                )).some(el => {
                    const s = window.getComputedStyle(el);
                    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
                    if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') return false;
                    const p = el.closest('button, [role="button"]');
                    if (p && (p.disabled === true || p.hasAttribute('disabled') || p.getAttribute('aria-disabled') === 'true')) return false;
                    return true;
                });
            }"""))
            if has_enabled_choice:
                return True
        except Exception:
            pass
        time.sleep(poll_sec)
    return False


def run_lesson_loop(page: Page, max_steps: int = 40):
    """
    Requirement 3: In-Lesson & Story Loop with Human Handoff.
    Coordinates Story intro/lines/questions, Condition A (audio skips), Condition B
    (typing solver/handoff), Condition C (SoM click/scroll/select questions), and
    manual fallback for unsupported or stalled exercises.
    """
    if _is_on_dashboard_learn(page):
        raise RuntimeError(
            f"Aborted run_lesson_loop: browser is still on dashboard ({page.url}) with no lesson markers visible."
        )

    print("\n" + "=" * 65)
    print("  STARTING IN-LESSON AUTOMATION LOOP")
    print("=" * 65)

    step = 1
    effective_max_steps = max_steps
    story_mode_announced = False
    last_failed_fingerprint = ""
    stalled_count = 0

    while step <= effective_max_steps:
        if not story_mode_announced and _is_story_mode(page):
            story_mode_announced = True
            if effective_max_steps < 120:
                effective_max_steps = 120
            print(f"[*] [Story Mode] Detected Duolingo Story! Step limit raised to {effective_max_steps}.")

        print(f"\n--- [Question Step {step}/{effective_max_steps}] ---")
        time.sleep(1.5)

        # Check for Lesson / Story Completion
        if is_lesson_completed(page):
            finalize_lesson(page)
            return True

        # Story Intro Screen: click [data-test="story-start"] cleanly
        if _click_story_start_if_present(page):
            if effective_max_steps < 120:
                effective_max_steps = 120
                story_mode_announced = True
            last_failed_fingerprint = ""
            stalled_count = 0
            step += 1
            continue

        # Condition A: Skip Audio / Speech
        if check_and_handle_audio_skips(page):
            print("[+] Handled Audio/Speech skip. Continuing...")
            last_failed_fingerprint = ""
            stalled_count = 0
            step += 1
            continue

        # Condition B: Typing Auto-Solve with Human Handoff Fallback
        if check_and_handle_typing(page):
            last_failed_fingerprint = ""
            stalled_count = 0
            step += 1
            continue

        # Story Continue Button handling (poll briefly when disabled; solve question if still disabled)
        story_cont_btn = page.locator('[data-test="stories-player-continue"]').first
        story_cont_visible = False
        try:
            story_cont_visible = story_cont_btn.is_visible()
        except Exception:
            story_cont_visible = False

        if story_cont_visible:
            if not story_mode_announced:
                story_mode_announced = True
                effective_max_steps = max(effective_max_steps, 120)
                print(f"[*] [Story Mode] Detected Duolingo Story! Step limit raised to {effective_max_steps}.")

            if story_cont_btn.is_enabled():
                print("[*] [Story Mode] Clicking enabled 'stories-player-continue'...")
                if _safe_click_button(story_cont_btn, label="Story Continue", timeout_ms=3000):
                    time.sleep(1.0)
                    last_failed_fingerprint = ""
                    stalled_count = 0
                    step += 1
                    continue

            # Disabled: wait briefly in case audio/line animation is finishing
            print("[*] [Story Mode] 'stories-player-continue' is disabled; waiting briefly...")
            if _wait_for_story_continue_enabled(page, max_wait_sec=3.5, poll_sec=0.5):
                if _safe_click_button(story_cont_btn, label="Story Continue", timeout_ms=3000):
                    print("[+] [Story Mode] Continue became enabled and was clicked.")
                    time.sleep(1.0)
                    last_failed_fingerprint = ""
                    stalled_count = 0
                    step += 1
                    continue

            # Still disabled -> Story interactive question
            print("[*] [Story Mode] Continue remained disabled; scrolling down to handle Story question...")
            _scroll_story_to_bottom(page)
            before_fp = _get_challenge_fingerprint(page)
            action_data = solve_story_challenge(page)
            target_tags = action_data.get("target_tags", [])
            tag_map = action_data.get("tag_map", {})

            if not target_tags:
                _log_unknown_challenge_diagnostic(page, "No taggable Story answer choices found.")
                _wait_for_manual_story_resolution(page, before_fp)
                last_failed_fingerprint = ""
                stalled_count = 0
                step += 1
                continue

            execute_som_clicks(page, target_tags, tag_map)
            time.sleep(0.8)

            if _wait_for_story_continue_enabled(page, max_wait_sec=2.5, poll_sec=0.5):
                _safe_click_button(story_cont_btn, label="Story Continue", timeout_ms=3000)
                time.sleep(1.0)
                last_failed_fingerprint = ""
                stalled_count = 0
            else:
                after_fp = _get_challenge_fingerprint(page)
                if not is_lesson_completed(page) and before_fp and after_fp == before_fp:
                    if before_fp == last_failed_fingerprint:
                        stalled_count += 1
                    else:
                        last_failed_fingerprint = before_fp
                        stalled_count = 1
                    if stalled_count >= 2:
                        _log_unknown_challenge_diagnostic(page, f"Story question stalled for {stalled_count} consecutive attempts.")
                        _wait_for_manual_story_resolution(page, before_fp)
                        last_failed_fingerprint = ""
                        stalled_count = 0
                else:
                    last_failed_fingerprint = ""
                    stalled_count = 0

            step += 1
            continue

        # Regular lesson: safely check if previous screen already has enabled CONTINUE ready
        cont_btn = page.locator(
            '[data-test="player-next"], button:has-text("CONTINUE"), button:has-text("Continue")'
        ).first
        try:
            cont_ready = (
                cont_btn.is_visible()
                and cont_btn.is_enabled()
                and "CONTINUE" in (cont_btn.inner_text() or "").upper()
            )
        except Exception:
            cont_ready = False

        if cont_ready:
            print("[*] Bottom bar is ready to CONTINUE. Advancing...")
            if _safe_click_button(cont_btn, label="Continue", timeout_ms=3000):
                time.sleep(1.5)
                last_failed_fingerprint = ""
                stalled_count = 0
                step += 1
                continue

        # Condition C: Supported Click / Scrollable / Select Questions
        before_fp = _get_challenge_fingerprint(page)
        print("[*] [Condition C] Supported click exercise. Running Multimodal Vision SoM...")
        action_data = solve_challenge(page)
        target_tags = action_data.get("target_tags", [])
        tag_map = action_data.get("tag_map", {})
        mode = action_data.get("mode", "vision")

        if mode == "select" and action_data.get("selected"):
            print("[+] [Select Solver] Dropdown option selected. Proceeding to CHECK/CONTINUE...")
        elif not target_tags:
            if _is_all_challenge_controls_disabled(page) or is_recent_session_completion():
                print("[*] [Transition Guard] Choices disabled or session just completed; waiting briefly for transition...")
                if _wait_through_lesson_transition(page, max_wait_sec=8.0, poll_sec=0.5):
                    print("[+] [Transition Guard] Transition resolved; skipping Manual Handoff.")
                    last_failed_fingerprint = ""
                    stalled_count = 0
                    step += 1
                    continue
            _log_unknown_challenge_diagnostic(page, "No target tags returned for active challenge.")
            _wait_for_manual_challenge_resolution(page, before_fp)
            last_failed_fingerprint = ""
            stalled_count = 0
            step += 1
            continue
        else:
            # Execute clicks using SoM tag_map (scrolls into view & refreshes coords)
            execute_som_clicks(page, target_tags, tag_map)
            time.sleep(0.5)

        # Requirement 5: Static Buttons (Locate CHECK, then CONTINUE)
        handle_check_and_continue(page)

        # Stall detection: if exact same challenge persists for 2 consecutive failed steps
        after_fp = _get_challenge_fingerprint(page)
        if not is_lesson_completed(page) and before_fp and after_fp == before_fp:
            if before_fp == last_failed_fingerprint:
                stalled_count += 1
            else:
                last_failed_fingerprint = before_fp
                stalled_count = 1
            if stalled_count >= 2:
                _log_unknown_challenge_diagnostic(page, f"Challenge stalled for {stalled_count} consecutive failed steps.")
                _wait_for_manual_challenge_resolution(page, before_fp)
                last_failed_fingerprint = ""
                stalled_count = 0
        else:
            last_failed_fingerprint = ""
            stalled_count = 0

        step += 1

    print("\n[*] Reached maximum step limit.")
    return False


# ------------------------------------------------------------------------------
# 6. Main Entry Point
# ------------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="Duolingo Automation - SoM MVP Controller")
    parser.add_argument("--login", action="store_true", help="Launch headful browser for manual login.")
    parser.add_argument("--headless", action="store_true", help="Run browser in headless mode.")
    parser.add_argument(
        "--streak-mode",
        choices=["safe", "practice_old", "progress"],
        default=DEFAULT_STREAK_MODE,
        help="Lesson selection mode: 'safe' (default, avoids Story/Radio/Listen/Speak), 'practice_old', or 'progress'.",
    )
    args = parser.parse_args()

    with sync_playwright() as p:
        context = launch_browser(p, headless=args.headless)
        page = prepare_page(context)

        try:
            print(f"[*] Navigating to {DUOLINGO_LEARN_URL}...")
            page.goto(DUOLINGO_LEARN_URL, wait_until="domcontentloaded", timeout=60000)

            # Login verification
            if args.login or not is_logged_in(page):
                print("\n" + "=" * 60)
                print("[!] ACTION REQUIRED: Log in to Duolingo in the browser window.")
                print("=" * 60 + "\n")
                input(">>> Press [ENTER] in this terminal AFTER you have logged in... ")
                page.goto(DUOLINGO_LEARN_URL, wait_until="domcontentloaded", timeout=30000)

            # Wait for dashboard
            wait_for_dashboard_load(page)

            # 1. Dashboard Entry
            handle_dashboard_entry(page, streak_mode=args.streak_mode)

            # 2. In-Lesson Automation Loop
            run_lesson_loop(page, max_steps=40)

            print("\n[+] Full lesson automation session completed successfully!")
            print("[*] Browser staying open for 5 seconds...")
            time.sleep(5)

        except Exception as err:
            print(f"\n[!] Error during agent run: {err}", file=sys.stderr)
            raise
        finally:
            remove_som_tags(page)
            print("[*] Flushing session data and closing context...")
            context.close()
            print("[+] Session preserved in ./browser_data. Done.\n")


if __name__ == "__main__":
    main()
