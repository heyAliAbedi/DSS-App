"""
Duolingo Automation - Set-of-Mark (SoM) Vision Agent Engine (MVP)
Author: Expert Automation Engineer & Python Developer

Features:
- Leaf-only interactive element scanner (anti-overlap).
- Center-point badge placement with mathematical 25px anti-collision Y-shifting.
- Multi-click array support for fill-in-the-blank & word bank questions.
- Integrated OpenRouter (Nemotron) vision pipeline with robust JSON extraction.
"""

import os
import sys
import json
import re
import time
import base64
from pathlib import Path
from typing import Dict, Any, Union, Optional, List
from urllib.parse import urlsplit

import httpx
from PIL import Image
from dotenv import load_dotenv
from openai import (
    OpenAI,
    BadRequestError,
    UnprocessableEntityError,
    RateLimitError,
    InternalServerError,
    APITimeoutError,
    APIConnectionError,
)
from playwright.sync_api import Page

# ------------------------------------------------------------------------------
# 1. Environment & Configuration
# ------------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
DEFAULT_TAGGED_SCREENSHOT = BASE_DIR / "som_view.png"

load_dotenv(dotenv_path=ENV_PATH)

LLM_API_KEY = os.getenv("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "").strip()
LLM_FALLBACK_MODELS = [
    m.strip() for m in os.getenv("LLM_FALLBACK_MODELS", "").split(",") if m.strip()
]

# Session-level model tracking & OpenRouter dynamic discovery cache
ACTIVE_MODEL: str = LLM_MODEL
FAILED_MODELS: set[str] = set()
NO_REASONING_EXTRA_BODY_MODELS: set[str] = set()
_OPENROUTER_DISCOVERY_DONE: bool = False
_OPENROUTER_DISCOVERED_MODELS: List[str] = []

TEXT_SOLVER_SYSTEM_PROMPT = """You are an expert Duolingo exercise solver. You will be given the exercise type, the full prompt text (with [BLANK] markers where words must be inserted), and a numbered dictionary of clickable answer choices.

Your task is to select the correct answer choice(s) in the exact click order needed to solve the exercise.

RULES:
- For fill-in-the-blank / word-bank: select the words in the exact sequence they fill the blanks.
- For multiple-choice: select the single correct answer.
- For matching: select pairs in order.
- Do NOT select "CHECK" or "CONTINUE" buttons.
- CRITICAL: Keep the 'reasoning' field strictly under 25 words (1 single sentence). Do not write long explanations. Output valid JSON immediately.

Respond ONLY with a valid JSON object (no markdown):
{
  "reasoning": "Brief explanation under 25 words.",
  "target_tags": [3, 1, 5]
}"""

SOM_SYSTEM_PROMPT = """You are an expert GUI automation agent playing Duolingo using the Set-of-Mark (SoM) method.
You are looking at a cropped screenshot of the Duolingo interface where interactive answer choices are marked with distinct numeric tags (e.g., [1], [2], [3]), along with the Accessibility Tree text and raw Network Ground-Truth Text when available.
Your task is to identify the correct tag number(s) to click for continuing the path, answering the question, or completing the exercise.

CRITICAL INSTRUCTIONS:
- PRIORITIZE the 'NETWORK GROUND-TRUTH TEXT' for exact sentence wording, blanks, and expected solutions whenever provided! It contains 100% accurate sentence text with [BLANK] markers.
- If Network text is not provided, use BOTH the cropped screenshot (to visually count every blank underline ____ from left to right) and Accessibility Tree text.
- For 'Fill in the blanks' exercises, the number of tag IDs in 'target_tags' MUST equal the exact number of blanks, ordered strictly from left to right.
- For single-click answers or dashboard navigation, provide an array with the single tag ID: [4].
- Do NOT click bottom-bar control buttons like "CHECK" or "CONTINUE" (these are handled automatically).
- CRITICAL: Never write long analyses or second-guess options. Output valid JSON immediately with 'reasoning' strictly under 20 words.

Respond ONLY with a valid JSON object (no markdown code blocks) matching this exact schema:
{
  "reasoning": "Brief explanation under 20 words.",
  "action": "click",
  "target_tags": [3, 1]
}"""

# Strict system prompt for Step 2 of dashboard entry (popup start button)
POPUP_START_SYSTEM_PROMPT = """You are looking at a popup for a Duolingo lesson. Identify the correct tag for the main 'START' or 'CONTINUE' button that begins the exercise (often showing +XP). 
CRITICAL CONSTRAINT: You MUST completely IGNORE any tags on promotional banners such as 'START MY FREE MONTH', 'FREE', or 'SUPER'. Do not click ads.
Keep the 'reasoning' field concise (maximum 2 short sentences) so the JSON response is never truncated.

Respond ONLY with a valid JSON object (no markdown code blocks) matching this exact schema:
{
  "reasoning": "Explain why this tag is the actual lesson start button and not an ad.",
  "action": "click",
  "target_tags": [<integer_tag_id>]
}"""

TYPING_SOLVER_SYSTEM_PROMPT = """You are an expert Duolingo exercise solver handling a typing/free-text exercise.
You will be given the visible challenge text, Accessibility Tree, and a cropped screenshot of the exercise.
Determine the exact answer string that must be typed into the active text input box.

RULES:
- For fill-in-the-blank typing boxes inside a sentence, output ONLY the missing word(s), NOT the whole sentence.
- For full translation/writing prompts, output the complete translated sentence.
- Do NOT include explanations, quotes around the answer, or extra text.
- CRITICAL: Never write long analyses. Output valid JSON immediately.

Respond ONLY with a valid JSON object (no markdown code blocks) matching this exact schema:
{
  "action": "type",
  "text": "<exact answer to type>"
}"""


# ------------------------------------------------------------------------------
# 1.5. Passive Network Interception & Ground-Truth Session Capture
# ------------------------------------------------------------------------------
SESSION_CHALLENGES: List[Dict[str, Any]] = []
_LAST_SESSION_KEY: Optional[str] = None
_SESSION_CAPTURED_AT: float = 0.0
_LAST_SESSION_COMPLETION_AT: float = 0.0
_INTERCEPTOR_ATTACHED_PAGES = set()


def reconstruct_sentence_from_tokens(tokens: list) -> str:
    """
    Reconstructs clean sentence string from Duolingo's displayTokens array,
    replacing isBlank tokens with ' [BLANK] ' and formatting punctuation/apostrophes.
    Handles both clause spans with whitespace and individual word tokens seamlessly.
    """
    if not tokens or not isinstance(tokens, list):
        return ""

    parts = []
    for tok in tokens:
        if not isinstance(tok, dict):
            parts.append(str(tok))
            continue
        is_blank = tok.get("isBlank") or tok.get("is_blank") or tok.get("blank", False)
        if is_blank:
            parts.append(" [BLANK] ")
        else:
            txt = tok.get("text", "")
            parts.append(txt)

    result = []
    for p in parts:
        if not p:
            continue
        if result:
            prev = result[-1]
            if prev and prev[-1].isalnum() and p[0].isalnum() and not prev.endswith(" "):
                result.append(" ")
        result.append(p)

    raw = "".join(result)
    clean = re.sub(r"\s+", " ", raw).strip()
    clean = re.sub(r"\s*\[BLANK\]\s*", " [BLANK] ", clean).strip()
    clean = re.sub(r"\s+([.,?!:;])", r"\1", clean)
    clean = re.sub(r"([.,?!:;])(\w)", r"\1 \2", clean)
    clean = re.sub(r"(\w)\s*'\s*(\w)", r"\1'\2", clean)
    return clean


def _extract_choices(ch: Any) -> List[str]:
    """
    Recursively extracts candidate choice strings from all possible Duolingo choice fields:
    choices, tokens, options, wrongTokens, correctTokens, cards, challengeChoices,
    characterTokens, prompts, character, displayTokens, challengeResponseOptions, etc.
    Handles plain strings, nested dicts (text, phrase, learningLanguage, word, value),
    and lists. Deduplicates while preserving order.
    """
    CHOICE_KEYS = {
        "choices", "tokens", "options", "wrongtokens", "correcttokens",
        "cards", "challengechoices", "charactertokens", "wordbank", "distractors",
        "answers", "prompts", "character", "displaytokens", "challengeresponseoptions"
    }
    extracted: List[str] = []
    seen: set = set()

    def _add_str(s: str):
        if not isinstance(s, str):
            return
        s = s.strip()
        if s and s.lower() not in seen:
            seen.add(s.lower())
            extracted.append(s)

    def _extract_from_obj(obj: Any):
        if isinstance(obj, str):
            _add_str(obj)
        elif isinstance(obj, dict):
            val = (
                obj.get("text")
                or obj.get("phrase")
                or obj.get("learningLanguage")
                or obj.get("word")
                or obj.get("value")
                or obj.get("content")
                or obj.get("token")
                or obj.get("prompt")
                or obj.get("hint")
            )
            if isinstance(val, str):
                _add_str(val)

            for k, v in obj.items():
                if k.lower() in CHOICE_KEYS:
                    _extract_from_obj(v)
        elif isinstance(obj, (list, tuple)):
            for item in obj:
                _extract_from_obj(item)

    if isinstance(ch, dict):
        for k, v in ch.items():
            if k.lower() in CHOICE_KEYS:
                _extract_from_obj(v)

    return extracted


def _parse_challenge_json(ch: Dict[str, Any]) -> Dict[str, Any]:
    """Parses raw challenge dictionary into normalized ground-truth structure."""
    c_type = ch.get("type", "unknown")

    def _get_text(val: Any) -> str:
        if isinstance(val, str):
            return val.strip()
        if isinstance(val, dict):
            return (val.get("text") or val.get("phrase") or val.get("content") or "").strip()
        return ""

    prompt = _get_text(ch.get("prompt"))
    question = _get_text(ch.get("question"))
    passage = _get_text(ch.get("passage"))
    stimulus = _get_text(ch.get("stimulus"))

    prompts_text = ""
    if "prompts" in ch and isinstance(ch["prompts"], list):
        prompts_text = " ".join([_get_text(p) for p in ch["prompts"] if _get_text(p)])

    display_tokens = ch.get("displayTokens") or []
    if display_tokens and isinstance(display_tokens, list):
        sentence = reconstruct_sentence_from_tokens(display_tokens)
    else:
        sentence = (
            _get_text(ch.get("sentence"))
            or _get_text(ch.get("text"))
            or stimulus
            or question
            or passage
            or prompts_text
            or prompt
        )

    choices = _extract_choices(ch)

    correct_solutions = []
    if "correctSolutions" in ch and isinstance(ch["correctSolutions"], list):
        for s in ch["correctSolutions"]:
            txt = _get_text(s)
            if txt:
                correct_solutions.append(txt)
    elif "correctTokens" in ch and isinstance(ch["correctTokens"], list):
        for s in ch["correctTokens"]:
            txt = _get_text(s)
            if txt:
                correct_solutions.append(txt)
    elif "challengeResponseOptions" in ch and isinstance(ch["challengeResponseOptions"], list):
        for opt in ch["challengeResponseOptions"]:
            if isinstance(opt, dict) and (opt.get("correct") is True or opt.get("isCorrect") is True):
                txt = _get_text(opt)
                if txt and txt not in correct_solutions:
                    correct_solutions.append(txt)
    elif "solution" in ch and ch["solution"]:
        txt = _get_text(ch["solution"])
        if txt:
            correct_solutions.append(txt)
    elif "correctIndex" in ch and isinstance(ch["correctIndex"], int):
        idx = ch["correctIndex"]
        if 0 <= idx < len(choices):
            correct_solutions = [choices[idx]]
    elif "correctIndices" in ch and isinstance(ch["correctIndices"], list):
        for idx in ch["correctIndices"]:
            if isinstance(idx, int) and 0 <= idx < len(choices):
                correct_solutions.append(choices[idx])

    return {
        "id": ch.get("id"),
        "type": c_type,
        "prompt": prompt,
        "question": question,
        "passage": passage,
        "stimulus": stimulus,
        "sentence": sentence,
        "choices": choices,
        "correct_solutions": correct_solutions,
        "raw": ch,
    }


def setup_network_interceptor(page: Page) -> None:
    """
    Attaches a passive network listener to capture raw session JSON from Duolingo's
    /sessions API endpoint (HTTP 200). Never modifies or blocks requests.
    Logs concise, secret-free debug info for URLs matching 'sessions' or 'lesson'.
    """
    page_id = id(page)
    if page_id in _INTERCEPTOR_ATTACHED_PAGES:
        return
    _INTERCEPTOR_ATTACHED_PAGES.add(page_id)

    def _handle_session_response(response):
        try:
            raw_url = response.url or ""
            url_lower = raw_url.lower()
            if "sessions" not in url_lower and "lesson" not in url_lower and "stories" not in url_lower:
                return

            parsed_url = urlsplit(raw_url)
            if parsed_url.path.lower().endswith(
                (".mp3", ".wav", ".ogg", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".woff", ".woff2")
            ):
                return

            safe_path = f"{parsed_url.netloc}{parsed_url.path}"
            status = response.status
            content_type = (response.headers.get("content-type") or "").lower()
            is_json = "json" in content_type

            if status != 200 or not is_json:
                if "/sessions" in url_lower or "stories" in url_lower:
                    print(f"[*] [Network Debug] {status} {safe_path} (json={is_json}, challenges=0)")
                return

            data = response.json()
            if not isinstance(data, dict):
                if "/sessions" in url_lower or "stories" in url_lower:
                    print(f"[*] [Network Debug] {status} {safe_path} (json=True, non-dict payload)")
                return

            challenges_list = data.get("challenges") if isinstance(data.get("challenges"), list) else []
            adaptive_list = data.get("adaptiveChallenges") if isinstance(data.get("adaptiveChallenges"), list) else []
            print(
                f"[*] [Network Debug] {status} {safe_path} "
                f"(json=True, challenges={len(challenges_list)}, adaptive={len(adaptive_list)})"
            )

            # Record completion response timestamp (e.g., PUT/POST /sessions/<id> with no new challenges)
            if re.search(r"/sessions/[^/]+$", parsed_url.path.lower()) and not challenges_list and not adaptive_list:
                global _LAST_SESSION_COMPLETION_AT
                _LAST_SESSION_COMPLETION_AT = time.monotonic()

            raw_challenges = [*challenges_list, *adaptive_list]
            if not raw_challenges:
                return

            global SESSION_CHALLENGES, _LAST_SESSION_KEY, _SESSION_CAPTURED_AT
            session_id = data.get("id") or data.get("sessionId")
            first_id = raw_challenges[0].get("id") if isinstance(raw_challenges[0], dict) else None
            session_key = f"{session_id or parsed_url.path}:{first_id or len(raw_challenges)}"

            parsed_challenges: List[Dict[str, Any]] = []
            seen_keys = set()
            for ch in raw_challenges:
                if isinstance(ch, dict):
                    parsed = _parse_challenge_json(ch)
                    c_key = parsed.get("id") or (parsed.get("type"), parsed.get("sentence"), tuple(parsed.get("choices", [])))
                    if c_key not in seen_keys:
                        seen_keys.add(c_key)
                        parsed_challenges.append(parsed)

            if not parsed_challenges:
                return

            if session_key != _LAST_SESSION_KEY:
                # Fresh lesson session arrived: replace stale challenges cleanly
                SESSION_CHALLENGES = parsed_challenges
                _LAST_SESSION_KEY = session_key
                _SESSION_CAPTURED_AT = time.monotonic()
                print(
                    f"\n[+] [Network Interceptor] Captured {len(parsed_challenges)} challenges "
                    f"for new session! (Total stored: {len(SESSION_CHALLENGES)})"
                )
            else:
                existing_keys = {
                    c.get("id") or (c.get("type"), c.get("sentence"), tuple(c.get("choices", [])))
                    for c in SESSION_CHALLENGES
                }
                added = 0
                for parsed in parsed_challenges:
                    c_key = parsed.get("id") or (parsed.get("type"), parsed.get("sentence"), tuple(parsed.get("choices", [])))
                    if c_key not in existing_keys:
                        existing_keys.add(c_key)
                        SESSION_CHALLENGES.append(parsed)
                        added += 1
                _SESSION_CAPTURED_AT = time.monotonic()
                if added:
                    print(
                        f"\n[+] [Network Interceptor] Added {added} new challenges to active session "
                        f"(Total stored: {len(SESSION_CHALLENGES)})"
                    )
                else:
                    return

            for idx, c in enumerate(parsed_challenges[:3], 1):
                preview = c.get("sentence") or c.get("prompt") or c.get("type")
                print(f"    [{idx}] ({c.get('type')}): {preview}")
            if len(parsed_challenges) > 3:
                print(f"    ... and {len(parsed_challenges) - 3} more challenges.")
        except Exception:
            pass

    page.on("response", _handle_session_response)
    print("[+] [Network Interceptor] Passive network listener attached for /sessions API.")


def clear_session_challenges(only_if_older_than: Optional[float] = None) -> bool:
    """
    Clears stored session challenges.
    If only_if_older_than (seconds) is provided, preserves a freshly preloaded session
    so clicking START does not wipe challenges that just arrived.
    Returns True if cleared, False if preserved.
    """
    global SESSION_CHALLENGES, _LAST_SESSION_KEY, _SESSION_CAPTURED_AT
    if only_if_older_than is not None and _SESSION_CAPTURED_AT > 0:
        age = time.monotonic() - _SESSION_CAPTURED_AT
        if age < only_if_older_than:
            print(f"[*] [Network Interceptor] Preserving freshly captured session ({age:.1f}s old).")
            return False
    SESSION_CHALLENGES = []
    _LAST_SESSION_KEY = None
    _SESSION_CAPTURED_AT = 0.0
    return True


def is_recent_session_completion(max_age_sec: float = 10.0) -> bool:
    """Returns True if a /sessions/<id> completion payload arrived within max_age_sec."""
    if _LAST_SESSION_COMPLETION_AT <= 0:
        return False
    return (time.monotonic() - _LAST_SESSION_COMPLETION_AT) < max_age_sec


def _clean_word_for_matching(w: str) -> str:
    """Normalizes a word for fuzzy set matching."""
    w = re.sub(r"\d+", "", w or "")
    w = re.sub(r"[^\w\s]", "", w)
    return re.sub(r"\s+", " ", w).strip().lower()


NON_CLICK_CHALLENGE_TYPES = {
    "speak",
    "listen",
    "listentap",
    "listencomprehension",
    "listenisolation",
}


def match_network_challenge(tag_map: Dict[int, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Matches the active on-screen question against captured SESSION_CHALLENGES.
    STRICT RULES:
    1. Excludes non-click challenge types (speak, listen, listenTap, listenComprehension).
    2. Requires 100% on-screen choice coverage: every active choice label in tag_map.values()
       MUST exist in the candidate challenge's extracted choices/tokens.
    3. If no challenge achieves 100% coverage, returns None cleanly so Vision LLM
       relies on cropped screenshot rather than a false-positive network text.
    """
    if not SESSION_CHALLENGES or not tag_map:
        return None

    # Extract cleaned on-screen choice words
    screen_words = set()
    for item in tag_map.values():
        txt = item.get("text") or ""
        cleaned = _clean_word_for_matching(txt)
        if cleaned:
            screen_words.add(cleaned)

    if not screen_words:
        return None

    best_ch = None
    best_score = -1.0

    for ch in SESSION_CHALLENGES:
        # 1. Exclude non-click challenge types (speak, listen, etc.)
        c_type = (ch.get("type") or "").strip().lower()
        if any(t in c_type for t in NON_CLICK_CHALLENGE_TYPES):
            continue

        # Extract all candidate tokens/choices from challenge
        candidate_tokens = set()
        for c in ch.get("choices", []):
            norm = _clean_word_for_matching(c)
            if norm:
                candidate_tokens.add(norm)
                for part in norm.split():
                    if part:
                        candidate_tokens.add(part)

        text_blob = f"{ch.get('sentence', '')} {ch.get('stimulus', '')} {ch.get('prompt', '')} {ch.get('passage', '')}".lower()
        for w in re.findall(r"\b\w+\b", text_blob):
            candidate_tokens.add(w)

        # 2. STRICT: 100% On-Screen Choice Coverage
        # Every single choice in screen_words MUST exist in candidate_tokens!
        if not screen_words.issubset(candidate_tokens):
            continue

        # Score among valid 100% matches (higher ratio of screen choices to candidate tokens + blank bonus)
        jaccard = len(screen_words) / max(len(candidate_tokens), 1)
        has_blank_bonus = 0.5 if "[BLANK]" in ch.get("sentence", "") else 0.0
        score = jaccard + has_blank_bonus

        if score > best_score:
            best_score = score
            best_ch = ch

    if best_ch:
        print(f"\n[+] [Network Interceptor] Matched raw challenge JSON! (Coverage: 100%, ID: {best_ch.get('id', 'N/A')})")
        prompt_preview = best_ch.get("sentence") or best_ch.get("prompt") or best_ch.get("question")
        print(f"    Prompt/Sentence: {prompt_preview}")
        if best_ch.get("choices"):
            print(f"    Choices: {best_ch.get('choices')}")
        if best_ch.get("correct_solutions"):
            print(f"    Expected Solution: {best_ch.get('correct_solutions')}")
        return best_ch

    print("[*] [Network Interceptor] No challenge achieved 100% choice coverage. Falling back to cropped visual SoM.")
    return None


GENERIC_PROMPT_PHRASES = {
    "write this in english",
    "write this in",
    "translate this sentence",
    "fill in the blank",
    "fill in the blanks",
    "complete the sentence",
    "complete the chat",
    "type what you hear",
    "type the missing word",
    "read and respond",
}


def _normalize_text_for_matching(text: str) -> str:
    """Lowercases, strips [BLANK] markers and punctuation, and collapses whitespace."""
    t = (text or "").lower()
    t = t.replace("[blank]", " ")
    t = re.sub(r"[^\w\s']", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _is_generic_prompt_text(norm_text: str) -> bool:
    """Returns True if the normalized text is just a boilerplate Duolingo instruction."""
    if not norm_text:
        return True
    if norm_text in GENERIC_PROMPT_PHRASES:
        return True
    if norm_text.startswith("write this in ") and len(norm_text.split()) <= 4:
        return True
    return False


def match_network_typing_challenge(page_text: str) -> Optional[Dict[str, Any]]:
    """
    Matches an active typing/free-text challenge against captured SESSION_CHALLENGES
    using visible prompt/sentence text (used when tag_map has no choice buttons).
    Excludes non-click audio/speaking types and ignores boilerplate instructions.
    """
    if not SESSION_CHALLENGES or not page_text or not page_text.strip():
        return None

    norm_page = _normalize_text_for_matching(page_text)
    if not norm_page:
        return None
    page_words = set(re.findall(r"\b\w+\b", norm_page))

    best_ch = None
    best_score = 0.0

    for ch in SESSION_CHALLENGES:
        c_type = (ch.get("type") or "").strip().lower()
        if any(t in c_type for t in NON_CLICK_CHALLENGE_TYPES):
            continue

        raw_candidates = [
            ch.get("sentence") or "",
            ch.get("stimulus") or "",
            ch.get("question") or "",
            ch.get("passage") or "",
            ch.get("prompt") or "",
        ]

        # Build substantive phrases (full normalized text + non-blank segments if [BLANK] is present)
        phrases = []
        for cand in raw_candidates:
            if not cand:
                continue
            has_blank = "[BLANK]" in cand.upper()
            if has_blank:
                for seg in re.split(r"\[BLANK\]", cand, flags=re.IGNORECASE):
                    norm_seg = _normalize_text_for_matching(seg)
                    if norm_seg and not _is_generic_prompt_text(norm_seg):
                        if len(norm_seg.split()) >= 2 or len(norm_seg) >= 8:
                            phrases.append((norm_seg, True))
            norm_cand = _normalize_text_for_matching(cand)
            if norm_cand and not _is_generic_prompt_text(norm_cand):
                phrases.append((norm_cand, has_blank))

        if not phrases:
            continue

        ch_best = 0.0
        for phrase, from_blank_sentence in phrases:
            words = re.findall(r"\b\w+\b", phrase)
            if not words:
                continue

            # High-confidence verbatim substring match
            if (len(words) >= 2 or len(phrase) >= 8) and phrase in norm_page:
                score = 1.0 + min(len(phrase), 120) / 1000.0
                if from_blank_sentence:
                    score += 0.1
                if ch.get("correct_solutions"):
                    score += 0.2
                ch_best = max(ch_best, score)
                continue

            # Strong word-recall fallback (tolerates minor DOM punctuation/spacing differences)
            meaningful = {w for w in words if len(w) >= 2}
            if len(meaningful) >= 3:
                recall = len(meaningful.intersection(page_words)) / len(meaningful)
                if recall >= 0.85:
                    score = recall
                    if from_blank_sentence:
                        score += 0.05
                    if ch.get("correct_solutions"):
                        score += 0.15
                    ch_best = max(ch_best, score)

        if ch_best > best_score:
            best_score = ch_best
            best_ch = ch

    if best_ch and best_score >= 0.85:
        print(f"\n[+] [Network Interceptor] Matched typing challenge JSON! (Score: {best_score:.2f}, Type: {best_ch.get('type')}, ID: {best_ch.get('id', 'N/A')})")
        prompt_preview = best_ch.get("sentence") or best_ch.get("prompt") or best_ch.get("question")
        print(f"    Prompt/Sentence: {prompt_preview}")
        if best_ch.get("correct_solutions"):
            print(f"    Expected Solution: {best_ch.get('correct_solutions')[0]}")
        return best_ch

    print("[*] [Network Interceptor] No high-confidence typing challenge match found.")
    return None


def format_challenge_network_text(ch: Dict[str, Any]) -> str:
    """Formats ground-truth challenge information cleanly for the LLM prompt."""
    lines = []
    lines.append(f"Challenge Type: {ch.get('type')}")
    if ch.get("prompt"):
        lines.append(f"Prompt: {ch.get('prompt')}")
    if ch.get("stimulus"):
        lines.append(f"Stimulus: {ch.get('stimulus')}")
    if ch.get("passage"):
        lines.append(f"Passage: {ch.get('passage')}")
    if ch.get("question"):
        lines.append(f"Question: {ch.get('question')}")
    if ch.get("sentence"):
        lines.append(f"Sentence with Blanks: {ch.get('sentence')}")
    if ch.get("choices"):
        lines.append(f"Available Choices: {ch.get('choices')}")
    if ch.get("correct_solutions"):
        lines.append(f"Expected Solution: {ch.get('correct_solutions')}")
    return "\n".join(lines)


# ------------------------------------------------------------------------------
# 2. Anti-Collision Leaf SoM Tagger (JavaScript Injection)
# ------------------------------------------------------------------------------
JS_SOM_TAGGER = """
(mode) => {
    // 1. Clean up any existing overlay container and old data-som-id attributes
    const existing = document.getElementById('som-overlay-container');
    if (existing) existing.remove();
    document.querySelectorAll('[data-som-id]').forEach(el => el.removeAttribute('data-som-id'));

    const vpW = window.innerWidth;
    const vpH = window.innerHeight;

    // Exclude bottom bar, skip controls, and promotional subscription banners (dashboard only)
    const excludedKeywords = ['check', 'continue', 'got it', "can't listen now", "can't speak now", 'skip', 'free month', 'free trial', 'super duolingo', 'start my free month'];

    // Mode detection
    const explicitLesson = (mode === 'lesson');
    const explicitStory = (mode === 'story');
    const explicitDashboardMap = (mode === 'dashboard_map');
    const explicitPopup = (mode === 'dashboard_popup');
    const inLesson = explicitLesson || explicitStory || (!mode && !!document.querySelector('[data-test*="challenge"], [data-test="player-next"], [data-test="stories-player-continue"]'));

    // -------------------------------------------------------------------------
    // Dynamic DOM container helpers (NO hardcoded 1366x768 pixel cutoffs!)
    // -------------------------------------------------------------------------
    function getFullWidthBarContainer(anchorEl, minWidthFrac, maxHeightFrac) {
        if (!anchorEl) return null;
        let cur = anchorEl;
        while (cur && cur !== document.body && cur !== document.documentElement) {
            const r = cur.getBoundingClientRect();
            if (r.width >= vpW * minWidthFrac && r.height > 0 && r.height <= vpH * maxHeightFrac) {
                return cur;
            }
            cur = cur.parentElement;
        }
        return null;
    }

    function isDisabledElement(el) {
        if (!el) return false;
        if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true' || el.getAttribute('data-disabled') === 'true') {
            return true;
        }
        const parentBtn = el.closest('button, [role="button"], [data-test*="tap-token"], [data-test*="choice"]');
        if (parentBtn && (parentBtn.disabled === true || parentBtn.hasAttribute('disabled') || parentBtn.getAttribute('aria-disabled') === 'true' || parentBtn.getAttribute('data-disabled') === 'true')) {
            return true;
        }
        if (el.closest('[disabled], [aria-disabled="true"], [data-disabled="true"]')) {
            return true;
        }
        return false;
    }

    // Dashboard sidebar & map column detection
    function findDashboardSidebars() {
        const leftSidebars = [];
        const rightSidebars = [];

        const navCandidates = document.querySelectorAll('[data-test="global-nav"], nav, aside');
        navCandidates.forEach(el => {
            const s = window.getComputedStyle(el);
            if (s.display === 'none' || s.visibility === 'hidden') return;
            const r = el.getBoundingClientRect();
            if (r.height < vpH * 0.25 || r.width < 60) return;
            if (r.left <= 60 && r.width <= vpW * 0.30) {
                leftSidebars.push(el);
            } else if (r.right >= vpW - 60 && r.width <= vpW * 0.40) {
                rightSidebars.push(el);
            }
        });

        // Detect right-side stat/promo rail even without <aside> tag
        document.querySelectorAll('[data-test="streak-stat"], [data-test="gems-stat"], [data-test="lingot-stat"], [data-test="hearts-stat"]').forEach(stat => {
            let cur = stat.parentElement;
            while (cur && cur !== document.body) {
                const r = cur.getBoundingClientRect();
                if (r.width >= 150 && r.width <= vpW * 0.40 && r.left >= vpW * 0.55) {
                    rightSidebars.push(cur);
                }
                cur = cur.parentElement;
            }
        });

        // Compute dynamic horizontal bounds for center map column
        let minMapX = 0;
        let maxMapX = vpW;
        for (const el of leftSidebars) {
            const r = el.getBoundingClientRect();
            if (r.right < vpW * 0.40) {
                minMapX = Math.max(minMapX, r.right);
            }
        }
        for (const el of rightSidebars) {
            const r = el.getBoundingClientRect();
            if (r.left > vpW * 0.50) {
                maxMapX = Math.min(maxMapX, r.left);
            }
        }

        const mapContainer = document.querySelector(
            '[data-test="skill-tree"], [data-test*="skill-path"], [data-test*="learning-path"]'
        );

        return { leftSidebars, rightSidebars, minMapX, maxMapX, mapContainer };
    }

    // -------------------------------------------------------------------------
    // RULE 2: Popup Priority Detection (Dashboard)
    // If an open lesson popover/modal is detected on screen (containing "START +"),
    // ONLY tag interactive elements inside that active popup!
    // -------------------------------------------------------------------------
    let activePopup = null;
    if (!inLesson && !explicitDashboardMap) {
        const startButtons = Array.from(document.querySelectorAll('button, [role="button"], a')).filter(el => {
            const style = window.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden') return false;
            const txt = (el.innerText || '').toUpperCase();
            return (txt.includes('START +') || txt.includes('START+') || txt.includes('PRACTICE +') || txt.includes('PRACTICE+')) &&
                   !txt.includes('FREE') && !txt.includes('MONTH');
        });

        if (startButtons.length > 0) {
            let cur = startButtons[0].parentElement;
            while (cur && cur !== document.body) {
                const rect = cur.getBoundingClientRect();
                const isPopupContainer = cur.getAttribute('data-test')?.includes('popover') ||
                                         cur.getAttribute('role') === 'dialog' ||
                                         cur.getAttribute('role') === 'tooltip' ||
                                         (rect.width >= 120 && rect.width <= 600 && rect.height >= 50 && rect.height <= 500);
                if (isPopupContainer) {
                    activePopup = cur;
                    break;
                }
                cur = cur.parentElement;
            }
            if (!activePopup && startButtons[0].parentElement) {
                activePopup = startButtons[0].parentElement;
            }
        }

        // Also check for standard dialog/modal if present
        if (!activePopup) {
            const dialog = document.querySelector('[role="dialog"]:not([aria-hidden="true"]), [data-test="modal"]');
            if (dialog) {
                const style = window.getComputedStyle(dialog);
                if (style.display !== 'none' && style.visibility !== 'hidden') {
                    activePopup = dialog;
                }
            }
        }
    }

    // Dynamic in-lesson footer/header/word-bank/scroll containers
    const footerBar = inLesson ? (
        document.querySelector('[data-test="player-footer"]') ||
        getFullWidthBarContainer(
            document.querySelector('[data-test="player-next"], [data-test="player-skip"], [data-test="stories-player-continue"], [data-test="story-start"]'),
            0.5,
            0.35
        )
    ) : null;
    const footerRect = footerBar ? footerBar.getBoundingClientRect() : null;

    const headerBar = inLesson ? (
        document.querySelector('[data-test="player-header"]') ||
        getFullWidthBarContainer(document.querySelector('[data-test="quit-button"]'), 0.5, 0.22)
    ) : null;

    const challengeRoot = inLesson ? (
        explicitStory
            ? (document.querySelector('main') || document.body)
            : (document.querySelector('[data-test*="challenge"]') || document.querySelector('main') || document.body)
    ) : null;

    const wordBankEl = (inLesson && !explicitStory) ? document.querySelector('[data-test*="word-bank"]') : null;

    // Detect inner scrollable option containers inside the active challenge
    const scrollContainers = [];
    if (inLesson && challengeRoot) {
        const scCandidates = [challengeRoot, ...Array.from(challengeRoot.querySelectorAll('*'))];
        for (const sc of scCandidates) {
            if (sc === document.body || sc === document.documentElement) continue;
            const cs = window.getComputedStyle(sc);
            const overflowY = cs.overflowY || '';
            const overflowX = cs.overflowX || '';
            const isListbox = sc.getAttribute('role') === 'listbox';
            const canScrollY = (sc.scrollHeight > sc.clientHeight + 5) && (isListbox || overflowY === 'auto' || overflowY === 'scroll' || overflowY === 'overlay');
            const canScrollX = (sc.scrollWidth > sc.clientWidth + 5) && (isListbox || overflowX === 'auto' || overflowX === 'scroll' || overflowX === 'overlay');
            if (isListbox || canScrollY || canScrollX) {
                const hasOptions = sc.querySelector('[role="option"], [data-test*="choice"], [data-test*="tap-token"], button, [role="button"]');
                if (hasOptions) {
                    scrollContainers.push(sc);
                }
            }
        }
    }

    function findScrollOptionContainer(el) {
        return scrollContainers.find(sc => sc.contains(el)) || null;
    }

    function isInsideScrollOptionContainer(el) {
        return scrollContainers.some(sc => sc.contains(el));
    }

    function isVisibleInsideScrollBox(el, scRect) {
        if (!scRect) return true;
        const r = el.getBoundingClientRect();
        const cx = r.left + r.width / 2;
        const cy = r.top + r.height / 2;
        return cx >= scRect.left && cx <= scRect.right && cy >= scRect.top && cy <= scRect.bottom;
    }

    // Dashboard sidebar context
    const dashBounds = (!inLesson && !activePopup) ? findDashboardSidebars() : null;

    // -------------------------------------------------------------------------
    // 2. Scan for candidate interactive elements
    // -------------------------------------------------------------------------
    let rawCandidates = [];
    if (activePopup) {
        // POPUP PRIORITY: ONLY tag interactive elements inside the active popup
        rawCandidates = Array.from(activePopup.querySelectorAll(
            'button, [role="button"], a[href], [data-test*="start"], [data-test*="button"]'
        ));
        if (activePopup.tagName === 'BUTTON' || activePopup.getAttribute('role') === 'button') {
            rawCandidates.push(activePopup);
        }
    } else if (explicitPopup) {
        rawCandidates = [];
    } else if (explicitStory) {
        // STORY MODE: Scan active story body for clickable choice/radio/token controls
        const scopeRoot = challengeRoot || document.querySelector('main') || document.body;
        const storySelectors = [
            '[role="radio"]',
            '[role="option"]',
            '[data-test*="stories-choice"]',
            '[data-test*="choice"]',
            '[data-test*="tap-token"]',
            '[data-test*="token"]',
            'input[type="radio"]',
            'button',
            '[role="button"]'
        ].join(', ');
        rawCandidates = Array.from(scopeRoot.querySelectorAll(storySelectors)).filter(el => !isDisabledElement(el));
    } else if (inLesson) {
        // IN-LESSON: Target all interactive answer choices / word-bank tiles / listbox options
        const scopeRoot = challengeRoot || document;
        const selectors = [
            '[data-test="challenge-choice"]',
            '[data-test="challenge-tap-token"]',
            '[data-test*="challenge-choice"]',
            '[data-test*="tap-token"]',
            '[data-test*="word-bank"] button',
            '[data-test*="choices"] button',
            '[role="listbox"] [role="option"]',
            '[role="option"]'
        ].join(', ');
        const setEls = new Set(Array.from(scopeRoot.querySelectorAll(selectors)));
        // Also collect interactive options inside any scrollable inner option container
        for (const sc of scrollContainers) {
            sc.querySelectorAll('button, [role="button"], [role="option"], [data-test*="choice"], [data-test*="option"]').forEach(o => setEls.add(o));
        }
        rawCandidates = Array.from(setEls).filter(el => !isDisabledElement(el));
    } else {
        // DASHBOARD MAP-ONLY: Scan center learning path container (exclude sidebars)
        const pathScope = (dashBounds && dashBounds.mapContainer) ? dashBounds.mapContainer : document;
        const nodeSelector = [
            '[data-test*="skill-path-state"]',
            '[data-test*="path-level"]',
            '[data-test*="lesson-node"]',
            '[data-test*="skill"]',
            'button',
            '[role="button"]',
            'a[href]'
        ].join(', ');
        rawCandidates = Array.from(pathScope.querySelectorAll(nodeSelector));
    }

    // -------------------------------------------------------------------------
    // 3. Filter strictly to LEAF interactive elements + RULE 1: Hit-Test Check
    // -------------------------------------------------------------------------
    let leafCandidates = rawCandidates.filter(el => {
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;

        if (isDisabledElement(el)) return false;

        const rect = el.getBoundingClientRect();
        // Skip microscopic or oversized elements
        if (rect.width < 16 || rect.height < 16) return false;
        if (rect.width > vpW * 0.85 || rect.height > vpH * 0.65) return false;

        const dataTest = (el.getAttribute('data-test') || '').toLowerCase();
        const cx = Math.round(rect.left + rect.width / 2);
        const cy = Math.round(rect.top + rect.height / 2);
        const inScrollOpts = inLesson && isInsideScrollOptionContainer(el);

        // Must be in active viewport UNLESS inside an inner scrollable option container
        if (!inScrollOpts) {
            if (rect.bottom < 5 || rect.top > vpH - 5 || rect.right < 5 || rect.left > vpW - 5) return false;
        }

        if (explicitStory) {
            // =========================================================================
            // STORY MODE: Exclude header/quit, audio/speaker icon buttons, hints, footer Continue
            // =========================================================================
            if (dataTest === 'stories-player-continue' || dataTest === 'story-start' ||
                dataTest === 'player-next' || dataTest === 'player-skip' ||
                dataTest.includes('player-next') || dataTest.includes('player-skip') ||
                dataTest.includes('quit') || dataTest.includes('close')) {
                return false;
            }
            if (el.closest('[data-test="stories-player-continue"], [data-test="story-start"], [data-test="player-next"], [data-test="player-footer"], [data-test="quit-button"], [data-test="player-header"]')) {
                return false;
            }
            if (footerBar && footerBar.contains(el)) return false;
            if (footerRect && !inScrollOpts && cy >= footerRect.top) return false;
            if (headerBar && headerBar.contains(el)) return false;

            // Exclude audio replay / speaker / pronunciation hint controls
            const ariaLower = (el.getAttribute('aria-label') || '').toLowerCase();
            const txtTrim = (el.innerText || '').trim();
            if (dataTest.includes('audio') || dataTest.includes('sound') || dataTest.includes('speaker') ||
                dataTest.includes('replay') || dataTest.includes('hint')) {
                return false;
            }
            if (el.closest('[data-test*="hint"], [data-test*="sound"], [data-test*="speaker"], [data-test*="audio"], [data-test*="replay"]')) {
                return false;
            }
            if (ariaLower.includes('listen') || ariaLower.includes('audio') || ariaLower.includes('speaker') ||
                ariaLower.includes('replay') || ariaLower.includes('play') || ariaLower.includes('slow') ||
                ariaLower.includes('quit') || ariaLower.includes('close') || ariaLower.includes('exit')) {
                return false;
            }
            // Skip icon-only SVG buttons (e.g., speaker icons beside dialogue lines)
            if (!txtTrim && el.querySelector('svg') && el.getAttribute('role') !== 'radio' && el.getAttribute('role') !== 'option') {
                return false;
            }
            // Skip footer-like Continue/Skip buttons even without data-test
            const upperTxt = txtTrim.toUpperCase();
            if (upperTxt === 'CONTINUE' || upperTxt === 'NEXT' || upperTxt === 'SKIP') {
                return false;
            }
        } else if (inLesson) {
            // =========================================================================
            // IN-LESSON: Dynamic DOM-based exclusions (NO hardcoded pixel cutoffs, NO text filter!)
            // =========================================================================
            if (dataTest === 'player-next' || dataTest === 'player-skip' ||
                dataTest.includes('player-skip') || dataTest.includes('player-next')) {
                return false;
            }
            if (el.closest('[data-test="player-next"], [data-test="player-skip"], [data-test*="player-skip"], [data-test="player-footer"]')) {
                return false;
            }
            if (footerBar && footerBar.contains(el)) {
                return false;
            }
            if (footerRect && !inScrollOpts && cy >= footerRect.top) {
                return false;
            }

            // Exclude top player header bar and sound/speaker/quit controls by DOM container/selector
            if (headerBar && headerBar.contains(el)) {
                return false;
            }
            if (dataTest === 'quit-button' || dataTest.includes('quit') ||
                dataTest.includes('sound') || dataTest.includes('speaker') || dataTest.includes('audio')) {
                return false;
            }
            if (el.closest('[data-test="quit-button"], [data-test="player-header"], [data-test*="sound"], [data-test*="speaker"]')) {
                return false;
            }

            // Exclude words/tokens inside question prompt sentence or placed answer container
            if (el.closest('[data-test*="prompt"], [data-test*="sentence"], [data-test*="form-prompt"], ' +
                           '[data-test*="translate-prompt"], [data-test*="translate-input"], [data-test*="judge-text"], ' +
                           '[data-test*="chat"], [data-test*="selected"], [data-test*="answer"], ' +
                           '[class*="prompt"], [class*="sentence"], [data-test="challenge-header"]')) {
                return false;
            }

            // Exclude already-placed tap tokens outside the explicit word-bank container
            if (wordBankEl && dataTest.includes('tap-token') && !wordBankEl.contains(el)) {
                return false;
            }
        } else if (!activePopup) {
            // =========================================================================
            // DASHBOARD MAP-ONLY: Exclude skipped nodes, sidebars, promos, unit headers, nav
            // =========================================================================
            if (el.getAttribute('data-dss-skipped') === '1' || el.closest('[data-dss-skipped="1"]')) return false;
            if (dashBounds) {
                if (dashBounds.leftSidebars.some(sb => sb.contains(el))) return false;
                if (dashBounds.rightSidebars.some(sb => sb.contains(el))) return false;
                if (dashBounds.minMapX > 0 && cx < dashBounds.minMapX) return false;
                if (dashBounds.maxMapX < vpW && cx > dashBounds.maxMapX) return false;
            }

            const text = (el.innerText || el.getAttribute('aria-label') || '').trim().toLowerCase();
            if (excludedKeywords.some(kw => text === kw || text.startsWith(kw))) return false;
            if (dataTest === 'player-next') return false;

            // Ignore promotional banners and sidebar nav links
            if (text.includes('free') || text.includes('month') || text.includes('super')) return false;
            if (text.includes('guidebook') || text.includes('view all') || text.includes('section ')) return false;
            if (dataTest.includes('unit-header') || dataTest.includes('guidebook') || dataTest.includes('chest')) return false;
            if (dataTest.includes('hint') || dataTest.includes('quit') || dataTest.includes('sound') || dataTest.includes('speaker')) {
                return false;
            }
            if (el.closest('[data-test*="global-nav"], [data-test*="hint"], [data-test="quit-button"], [data-test="challenge-header"], [data-test*="hint-sentence"], [data-test*="sound"], [data-test*="guidebook"], [data-test*="unit-header"]')) {
                return false;
            }
        } else {
            // Active popup mode: keep popup CTA buttons, still ignore ads
            const text = (el.innerText || el.getAttribute('aria-label') || '').trim().toLowerCase();
            if (text.includes('free') || text.includes('month') || text.includes('super')) return false;
        }

        // LEAF CHECK: Exclude this candidate if it contains any OTHER candidate inside it
        const hasInteractiveChild = rawCandidates.some(other => other !== el && el.contains(other));
        if (hasInteractiveChild) return false;

        // RULE 1: Hit-Test Visibility Check (skip for clipped/off-view options inside scrollable option container)
        if (!inScrollOpts) {
            const topEl = document.elementFromPoint(cx, cy);
            if (!topEl || (topEl !== el && !el.contains(topEl))) {
                return false;
            }
        } else {
            const sc = findScrollOptionContainer(el);
            const scRect = sc ? sc.getBoundingClientRect() : null;
            const visibleInVp = rect.bottom >= 5 && rect.top <= vpH - 5 && rect.right >= 5 && rect.left <= vpW - 5;
            if (visibleInVp && isVisibleInsideScrollBox(el, scRect)) {
                const topEl = document.elementFromPoint(cx, cy);
                if (topEl && topEl !== el && !el.contains(topEl) && !scrollContainers.some(c => c.contains(topEl))) {
                    return false;
                }
            }
        }

        return true;
    });

    // Dynamic fallback (ONLY when no explicit [data-test*="word-bank"] exists, non-Story lessons):
    // Exclude upper-row already-placed tap tokens relative to bottom word-bank cluster
    if (inLesson && !explicitStory && !wordBankEl) {
        const tapEls = leafCandidates.filter(el => (el.getAttribute('data-test') || '').toLowerCase().includes('tap-token'));
        if (tapEls.length >= 2) {
            const ys = tapEls.map(el => {
                const r = el.getBoundingClientRect();
                return r.top + r.height / 2;
            });
            const maxY = Math.max(...ys);
            const minY = Math.min(...ys);
            if (maxY - minY > Math.max(90, vpH * 0.14)) {
                const refRect = challengeRoot ? challengeRoot.getBoundingClientRect() : { top: 0, height: vpH };
                const splitY = refRect.top + refRect.height * 0.5;
                const hasLower = ys.some(y => y >= splitY);
                if (hasLower) {
                    leafCandidates = leafCandidates.filter(el => {
                        const dt = (el.getAttribute('data-test') || '').toLowerCase();
                        if (!dt.includes('tap-token')) return true;
                        const r = el.getBoundingClientRect();
                        return (r.top + r.height / 2) >= splitY;
                    });
                }
            }
        }
    }

    // Dashboard Map-Only: If explicit path nodes exist, drop stray buttons outside path nodes
    if (!inLesson && !activePopup && leafCandidates.length > 0) {
        const explicitPathNodes = leafCandidates.filter(el => {
            const dt = (el.getAttribute('data-test') || '').toLowerCase();
            const aria = (el.getAttribute('aria-label') || '').toLowerCase();
            return dt.includes('skill-path-state') || dt.includes('path-level') || dt.includes('lesson-node') ||
                   aria.includes('start') || aria.includes('lesson') || aria.includes('unit');
        });
        if (explicitPathNodes.length > 0) {
            leafCandidates = explicitPathNodes;
        }
    }

    // 4. Create high-z-index overlay container
    const container = document.createElement('div');
    container.id = 'som-overlay-container';
    container.style.position = 'fixed';
    container.style.top = '0';
    container.style.left = '0';
    container.style.width = '100vw';
    container.style.height = '100vh';
    container.style.pointerEvents = 'none';
    container.style.zIndex = '2147483647';
    document.body.appendChild(container);

    const tags = [];
    const placedBadges = [];
    let tagId = 1;

    // High-contrast color palette
    const colors = [
        '#E60000', '#0066FF', '#00A854', '#FF9900',
        '#9900FF', '#FF0080', '#00CCCC', '#CC6600',
        '#10B981', '#6366F1', '#EC4899', '#F59E0B',
        '#0284C7', '#84CC16', '#D97706', '#E11D48'
    ];

    function hexToRgba(hex, alpha) {
        const r = parseInt(hex.slice(1, 3), 16);
        const g = parseInt(hex.slice(3, 5), 16);
        const b = parseInt(hex.slice(5, 7), 16);
        return `rgba(${r}, ${g}, ${b}, ${alpha})`;
    }

    function intersects(b1, b2) {
        return !(b2.x >= b1.x + b1.w || 
                 b2.x + b2.w <= b1.x || 
                 b2.y >= b1.y + b1.h || 
                 b2.y + b2.h <= b1.y);
    }

    for (const el of leafCandidates) {
        const rect = el.getBoundingClientRect();
        const cx = Math.round(rect.left + rect.width / 2);
        const cy = Math.round(rect.top + rect.height / 2);
        const inScrollOpts = inLesson && isInsideScrollOptionContainer(el);
        const sc = inScrollOpts ? findScrollOptionContainer(el) : null;
        const scRect = sc ? sc.getBoundingClientRect() : null;
        const inViewport = rect.bottom >= 5 && rect.top <= vpH - 5 && rect.right >= 5 && rect.left <= vpW - 5 &&
                           (!inScrollOpts || isVisibleInsideScrollBox(el, scRect));

        // Mark element so execute_som_clicks can scroll into view & refresh coordinates
        el.setAttribute('data-som-id', String(tagId));

        if (inViewport) {
            const color = colors[(tagId - 1) % colors.length];

            const box = document.createElement('div');
            box.style.position = 'absolute';
            box.style.left = `${rect.left}px`;
            box.style.top = `${rect.top}px`;
            box.style.width = `${rect.width}px`;
            box.style.height = `${rect.height}px`;
            box.style.border = `2px solid ${color}`;
            box.style.borderRadius = '6px';
            box.style.boxSizing = 'border-box';
            box.style.backgroundColor = 'transparent';
            box.style.pointerEvents = 'none';

            const badgeW = 34;
            const badgeH = 20;

            const candidatePositions = [
                { x: rect.left, y: rect.top - badgeH },
                { x: rect.right - badgeW, y: rect.top - badgeH },
                { x: rect.left, y: rect.bottom + 2 },
                { x: rect.right - badgeW, y: rect.bottom + 2 }
            ];

            for (let shift = 1; shift <= 6; shift++) {
                candidatePositions.push({ x: rect.left, y: rect.top - badgeH - (shift * 22) });
                candidatePositions.push({ x: rect.left + (shift * 20), y: rect.top - badgeH });
                candidatePositions.push({ x: rect.left, y: rect.bottom + 2 + (shift * 22) });
            }

            let chosenPos = null;
            for (const pos of candidatePositions) {
                const clampedX = Math.max(2, Math.min(vpW - badgeW - 2, pos.x));
                const clampedY = Math.max(2, Math.min(vpH - badgeH - 2, pos.y));
                const testBox = { x: clampedX, y: clampedY, w: badgeW, h: badgeH };
                if (!placedBadges.some(b => intersects(testBox, b))) {
                    chosenPos = testBox;
                    break;
                }
            }

            if (!chosenPos) {
                chosenPos = {
                    x: Math.max(2, Math.min(vpW - badgeW - 2, rect.left)),
                    y: Math.max(2, Math.min(vpH - badgeH - 2, rect.top - badgeH)),
                    w: badgeW,
                    h: badgeH
                };
            }

            placedBadges.push(chosenPos);

            const badge = document.createElement('div');
            badge.innerText = `[${tagId}]`;
            badge.style.position = 'absolute';
            badge.style.left = `${chosenPos.x}px`;
            badge.style.top = `${chosenPos.y}px`;
            badge.style.width = `${badgeW}px`;
            badge.style.height = `${badgeH}px`;
            badge.style.lineHeight = `${badgeH - 2}px`;
            badge.style.textAlign = 'center';
            badge.style.backgroundColor = hexToRgba(color, 0.9);
            badge.style.opacity = '0.9';
            badge.style.color = '#FFFFFF';
            badge.style.fontWeight = '900';
            badge.style.fontSize = '11px';
            badge.style.fontFamily = 'monospace, sans-serif';
            badge.style.borderRadius = '4px';
            badge.style.border = '1px solid #FFFFFF';
            badge.style.boxShadow = '0 2px 4px rgba(0,0,0,0.6)';
            badge.style.zIndex = '2147483647';
            badge.style.pointerEvents = 'none';
            badge.style.boxSizing = 'border-box';

            container.appendChild(box);
            container.appendChild(badge);
        }

        const rawLabel = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('data-test') || '')
            .slice(0, 80).replace(/\\s+/g, ' ').trim();
        const ariaLabel = (el.getAttribute('aria-label') || '').trim();
        const dtLower = (el.getAttribute('data-test') || '').toLowerCase();
        const txtLower = rawLabel.toLowerCase();
        const isLocked = dtLower.includes('locked') || ariaLabel.toLowerCase().includes('locked');
        const isCompleted = dtLower.includes('complete') || dtLower.includes('completed') || ariaLabel.toLowerCase().includes('completed');
        const isActiveNode = !isLocked && !isCompleted && (
            dtLower.includes('active') ||
            dtLower.includes('current') ||
            el.getAttribute('aria-current') === 'true' ||
            txtLower.includes('start') ||
            ariaLabel.toLowerCase().includes('start')
        );

        tags.push({
            tag_id: tagId,
            x: cx,
            y: cy,
            width: Math.round(rect.width),
            height: Math.round(rect.height),
            tag_name: el.tagName,
            text: rawLabel,
            aria_label: ariaLabel,
            data_test: el.getAttribute('data-test') || '',
            in_scroll_container: inScrollOpts,
            offscreen: !inViewport,
            is_active: isActiveNode,
            is_completed: isCompleted,
            is_locked: isLocked
        });

        tagId++;
    }

    return tags;
}
"""

JS_SOM_CLEANUP = """
() => {
    const existing = document.getElementById('som-overlay-container');
    if (existing) existing.remove();
}
"""

JS_FIND_AND_SCROLL_ACTIVE_NODE = """
(args) => {
    const skippedKeys = new Set((args && args.skippedKeys) || []);
    const vpW = window.innerWidth;
    const vpH = window.innerHeight;

    // Clear previous active candidate marker
    document.querySelectorAll('[data-som-id="active-candidate"]').forEach(el => el.removeAttribute('data-som-id'));

    // Exclude sidebars dynamically
    const sidebars = [];
    document.querySelectorAll('[data-test="global-nav"], nav, aside').forEach(el => {
        const s = window.getComputedStyle(el);
        if (s.display === 'none' || s.visibility === 'hidden') return;
        const r = el.getBoundingClientRect();
        if (r.height < vpH * 0.25 || r.width < 60) return;
        if ((r.left <= 60 && r.width <= vpW * 0.30) || (r.right >= vpW - 60 && r.width <= vpW * 0.40)) {
            sidebars.push(el);
        }
    });
    document.querySelectorAll('[data-test="streak-stat"], [data-test="gems-stat"], [data-test="lingot-stat"], [data-test="hearts-stat"]').forEach(stat => {
        let cur = stat.parentElement;
        while (cur && cur !== document.body) {
            const r = cur.getBoundingClientRect();
            if (r.width >= 150 && r.width <= vpW * 0.40 && r.left >= vpW * 0.55) {
                sidebars.push(cur);
            }
            cur = cur.parentElement;
        }
    });

    let minMapX = 0;
    let maxMapX = vpW;
    for (const el of sidebars) {
        const r = el.getBoundingClientRect();
        if (r.left <= 60 && r.right < vpW * 0.40) minMapX = Math.max(minMapX, r.right);
        if (r.right >= vpW - 60 && r.left > vpW * 0.50) maxMapX = Math.min(maxMapX, r.left);
    }

    const mapRoot = document.querySelector(
        '[data-test="skill-tree"], [data-test*="skill-path"], [data-test*="learning-path"]'
    ) || document.body;

    const candidates = Array.from(mapRoot.querySelectorAll(
        '[data-test*="skill-path-state"], [data-test*="path-level"], [data-test*="lesson-node"], [data-test*="chest"], button, [role="button"], a[href]'
    )).filter(el => {
        const s = window.getComputedStyle(el);
        if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
        if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') return false;
        if (el.getAttribute('data-dss-skipped') === '1' || el.closest('[data-dss-skipped="1"]')) return false;
        if (sidebars.some(sb => sb.contains(el))) return false;
        const r = el.getBoundingClientRect();
        if (r.width < 16 || r.height < 16) return false;
        const cx = r.left + r.width / 2;
        if (minMapX > 0 && cx < minMapX) return false;
        if (maxMapX < vpW && cx > maxMapX) return false;
        const txt = (el.innerText || el.getAttribute('aria-label') || '').toLowerCase();
        if (txt.includes('free') || txt.includes('month') || txt.includes('super') || txt.includes('shop')) return false;
        if (skippedKeys.size > 0) {
            const docY = r.top + r.height / 2 + window.scrollY;
            const normLbl = txt.replace(/\\s+/g, ' ').trim();
            const skey = `${Math.round(cx / 25)}|${Math.round(docY / 25)}|${normLbl}`;
            if (skippedKeys.has(skey)) return false;
        }
        return true;
    });

    let bestEl = null;
    let bestScore = -1;
    let bestMeta = null;

    for (const el of candidates) {
        const dt = (el.getAttribute('data-test') || '').toLowerCase();
        const aria = (el.getAttribute('aria-label') || '').toLowerCase();
        const txt = (el.innerText || '').trim().toLowerCase();
        const parentText = (el.parentElement ? (el.parentElement.innerText || '') : '').trim().toLowerCase();
        const combined = `${dt} ${aria} ${txt}`;

        if (dt.includes('locked') || aria.includes('locked') || dt.includes('guidebook') || dt.includes('unit-header')) {
            continue;
        }
        const isCompleted = dt.includes('complete') || dt.includes('completed') || dt.includes('opened') || dt.includes('claimed') ||
                            aria.includes('completed') || aria.includes('opened') || aria.includes('claimed');
        const hasSvg = !!el.querySelector('svg');
        const isChest = !isCompleted && (
            dt.includes('chest') ||
            aria.includes('chest') ||
            aria.includes('treasure') ||
            txt.includes('chest') ||
            (hasSvg && parentText.includes('chest') && !parentText.includes('quest'))
        );
        const hasStartBadge = txt === 'start' || txt.startsWith('start ') || aria.includes('start') ||
                              (parentText.includes('start') && !parentText.includes('free') && !parentText.includes('month') && dt.includes('skill-path'));
        const isActive = dt.includes('active') || dt.includes('current') || el.getAttribute('aria-current') === 'true';

        let score = 0;
        if (isChest) {
            score += 90;
            if (isActive) score += 60;
            if (dt.includes('unlocked') || aria.includes('unlocked') || aria.includes('open') || aria.includes('claim')) score += 40;
            if (dt.includes('skill-path')) score += 20;
        } else {
            if (isActive && !isCompleted) score += 100;
            if (hasStartBadge && !isCompleted) score += 80;
            if (!isCompleted && (dt.includes('skill-path-state') || dt.includes('path-level') || dt.includes('lesson-node'))) score += 30;
            if (dt.includes('skill-path-state-active')) score += 50;
        }

        if (score > bestScore && score >= 30) {
            bestScore = score;
            bestEl = el;
            bestMeta = {
                text: (el.innerText || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 80),
                data_test: el.getAttribute('data-test') || '',
                aria_label: el.getAttribute('aria-label') || '',
                is_chest: isChest,
                has_svg: hasSvg,
                score
            };
        }
    }

    if (bestEl) {
        bestEl.setAttribute('data-som-id', 'active-candidate');
        bestEl.scrollIntoView({ behavior: 'instant', block: 'center', inline: 'center' });
        const fr = bestEl.getBoundingClientRect();
        return {
            found: true,
            x: Math.round(fr.left + fr.width / 2),
            y: Math.round(fr.top + fr.height / 2),
            ...bestMeta
        };
    }

    // Scroll path container (or window) incrementally if active node not yet rendered
    let scrollTarget = mapRoot;
    while (scrollTarget && scrollTarget !== document.body && scrollTarget !== document.documentElement) {
        const cs = window.getComputedStyle(scrollTarget);
        if (scrollTarget.scrollHeight > scrollTarget.clientHeight + 20 && (cs.overflowY === 'auto' || cs.overflowY === 'scroll')) {
            break;
        }
        scrollTarget = scrollTarget.parentElement;
    }
    if (scrollTarget && scrollTarget !== document.body && scrollTarget !== document.documentElement) {
        const before = scrollTarget.scrollTop;
        scrollTarget.scrollBy(0, Math.round(scrollTarget.clientHeight * 0.7));
        return { found: false, scrolled: scrollTarget.scrollTop > before };
    }
    const beforeWin = window.scrollY;
    window.scrollBy(0, Math.round(vpH * 0.7));
    return { found: false, scrolled: window.scrollY > beforeWin };
}
"""


def scroll_to_active_lesson_node(
    page: Page,
    max_scrolls: int = 10,
    skipped_keys: Optional[set[str]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Locates the active/current lesson node inside the center learning-path map
    (excluding left/right sidebars and recently skipped nodes) and scrolls it
    into the center of the viewport.
    Incrementally scrolls the path container/window if the active node is off-screen.
    """
    print("[*] [Dashboard Scroll] Searching center path map for active/latest lesson node...")
    skipped_list = list(skipped_keys or set())
    for step in range(max_scrolls + 1):
        try:
            res = page.evaluate(JS_FIND_AND_SCROLL_ACTIVE_NODE, {"skippedKeys": skipped_list})
        except Exception as e:
            print(f"[!] [Dashboard Scroll] Note during scroll scan: {e}")
            return None

        if res and res.get("found"):
            time.sleep(0.35)
            label = res.get("text") or res.get("aria_label") or res.get("data_test") or "active node"
            print(f"[+] [Dashboard Scroll] Scrolled active lesson node into view: '{label}' (score={res.get('score')})")
            return res

        if not res or not res.get("scrolled"):
            break
        time.sleep(0.35)

    print("[*] [Dashboard Scroll] No dedicated active/START marker found; proceeding with current map view.")
    return None


NON_NORMAL_NODE_KEYWORDS = (
    "story",
    "radio",
    "listen",
    "speak",
    "audio",
    "mic",
    "headphone",
    "podcast",
    "chest",
    "trophy",
    "guidebook",
    "locked",
    "unit review",
    "jump",
)

POPUP_PRACTICE_SYSTEM_PROMPT = """You are looking at a popup for a completed normal Duolingo lesson.
Identify the correct tag for the regular 'PRACTICE' or 'REVIEW' button (often showing 'PRACTICE +5 XP').
CRITICAL CONSTRAINTS:
- Completely IGNORE 'LEGENDARY', 'SKIP', 'JUMP', 'SUPER', 'FREE', 'MONTH', 'STORY', 'RADIO', 'LISTEN', and 'SPEAK' buttons.
- Keep 'reasoning' under 20 words.

Respond ONLY with a valid JSON object (no markdown code blocks):
{
  "reasoning": "Brief explanation under 20 words.",
  "action": "click",
  "target_tags": [<integer_tag_id>]
}"""


AUDIO_OR_RADIO_KEYWORDS = (
    "radio",
    "listen",
    "speak",
    "audio",
    "mic",
    "headphone",
    "podcast",
)

LOCKED_OR_OTHER_KEYWORDS = (
    "locked",
    "guidebook",
    "trophy",
    "unit review",
    "jump",
)


def classify_path_node(node_meta: Optional[Dict[str, Any]]) -> str:
    """
    Classifies a Duolingo path node into distinct types:
    - "story": Stories (no map skip button)
    - "chest": Active unlocked path chest (never locked/completed/shop/promo)
    - "audio_or_radio": Radio/Listen/Speak/Audio/Podcast nodes
    - "locked_or_other": Locked, Guidebook, Trophy, Unit Review, Jump
    - "normal": Unlocked regular Lesson / Practice path node
    """
    if not node_meta:
        return "locked_or_other"

    combined = " ".join([
        str(node_meta.get("text") or ""),
        str(node_meta.get("aria_label") or ""),
        str(node_meta.get("data_test") or ""),
    ]).lower()

    if "locked" in combined or node_meta.get("is_locked"):
        return "locked_or_other"
    if "story" in combined:
        return "story"
    is_chest = bool(node_meta.get("is_chest")) or "chest" in combined or "treasure" in combined
    if is_chest:
        if any(bad in combined for bad in ("shop", "promo", "free", "super", "month", "opened", "claimed", "complete")):
            return "locked_or_other"
        return "chest"
    if any(kw in combined for kw in AUDIO_OR_RADIO_KEYWORDS):
        return "audio_or_radio"
    if any(kw in combined for kw in LOCKED_OR_OTHER_KEYWORDS):
        return "locked_or_other"
    return "normal"


def is_non_normal_lesson_node(node_meta: Optional[Dict[str, Any]]) -> bool:
    """Returns True if a path node is not a regular normal Lesson/Practice node."""
    return classify_path_node(node_meta) != "normal"


JS_FIND_COMPLETED_NORMAL_LESSON = """
(args) => {
    const triedKeys = new Set((args && args.triedKeys) || []);
    const vpW = window.innerWidth;
    const vpH = window.innerHeight;

    // Clear previous candidate marker
    document.querySelectorAll('[data-som-id="completed-candidate"]').forEach(el => el.removeAttribute('data-som-id'));

    // Exclude sidebars dynamically
    const sidebars = [];
    document.querySelectorAll('[data-test="global-nav"], nav, aside').forEach(el => {
        const s = window.getComputedStyle(el);
        if (s.display === 'none' || s.visibility === 'hidden') return;
        const r = el.getBoundingClientRect();
        if (r.height < vpH * 0.25 || r.width < 60) return;
        if ((r.left <= 60 && r.width <= vpW * 0.30) || (r.right >= vpW - 60 && r.width <= vpW * 0.40)) {
            sidebars.push(el);
        }
    });
    document.querySelectorAll('[data-test="streak-stat"], [data-test="gems-stat"], [data-test="lingot-stat"], [data-test="hearts-stat"]').forEach(stat => {
        let cur = stat.parentElement;
        while (cur && cur !== document.body) {
            const r = cur.getBoundingClientRect();
            if (r.width >= 150 && r.width <= vpW * 0.40 && r.left >= vpW * 0.55) {
                sidebars.push(cur);
            }
            cur = cur.parentElement;
        }
    });

    let minMapX = 0;
    let maxMapX = vpW;
    for (const el of sidebars) {
        const r = el.getBoundingClientRect();
        if (r.left <= 60 && r.right < vpW * 0.40) minMapX = Math.max(minMapX, r.right);
        if (r.right >= vpW - 60 && r.left > vpW * 0.50) maxMapX = Math.min(maxMapX, r.left);
    }

    const mapRoot = document.querySelector(
        '[data-test="skill-tree"], [data-test*="skill-path"], [data-test*="learning-path"]'
    ) || document.body;

    const blockedKeywords = [
        'story', 'radio', 'listen', 'speak', 'audio', 'mic', 'headphone',
        'podcast', 'chest', 'trophy', 'guidebook', 'locked', 'unit review', 'jump',
        'free', 'month', 'super'
    ];

    const candidates = Array.from(mapRoot.querySelectorAll(
        '[data-test*="skill-path-state"], [data-test*="path-level"], [data-test*="lesson-node"], button, [role="button"], a[href]'
    )).filter(el => {
        const s = window.getComputedStyle(el);
        if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
        if (el.disabled === true || el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true') return false;
        if (sidebars.some(sb => sb.contains(el))) return false;
        const r = el.getBoundingClientRect();
        if (r.width < 16 || r.height < 16) return false;
        const cx = r.left + r.width / 2;
        if (minMapX > 0 && cx < minMapX) return false;
        if (maxMapX < vpW && cx > maxMapX) return false;
        return true;
    });

    const scored = [];
    for (const el of candidates) {
        const dt = (el.getAttribute('data-test') || '').toLowerCase();
        const aria = (el.getAttribute('aria-label') || '').toLowerCase();
        const txt = (el.innerText || '').replace(/\\s+/g, ' ').trim().toLowerCase();
        const combined = `${dt} ${aria} ${txt}`;

        // Strictly exclude non-normal / locked / promo / chest / trophy / review / jump nodes
        if (blockedKeywords.some(kw => combined.includes(kw))) continue;
        if (dt.includes('unit-header')) continue;

        // Exclude currently active START node (we want a completed normal lesson)
        const isActiveStart = dt.includes('active') || el.getAttribute('aria-current') === 'true' || txt === 'start' || txt.startsWith('start ');
        if (isActiveStart) continue;

        const isCompleted = dt.includes('complete') || dt.includes('completed') || dt.includes('passed') ||
                            dt.includes('gold') || dt.includes('legendary') ||
                            aria.includes('completed') || aria.includes('passed') || aria.includes('practice') || aria.includes('review');
        if (!isCompleted) continue;

        const r = el.getBoundingClientRect();
        const key = `${dt}|${aria}|${txt}|${Math.round(r.top + window.scrollY)}`;
        if (triedKeys.has(key)) continue;

        const inView = r.bottom >= 5 && r.top <= vpH - 5;
        let score = 0;
        if (combined.includes('lesson')) score += 60;
        if (combined.includes('practice') || combined.includes('review')) score += 30;
        if (dt.includes('complete') || dt.includes('passed')) score += 25;
        if (dt.includes('legendary')) score -= 5; // prefer standard completed over legendary visually, though popup guard picks PRACTICE
        if (inView) score += 20;

        scored.push({ el, key, score, dt, aria, txt: (el.innerText || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 80) });
    }

    if (scored.length > 0) {
        scored.sort((a, b) => b.score - a.score);
        const pick = scored[0];
        pick.el.setAttribute('data-som-id', 'completed-candidate');
        pick.el.scrollIntoView({ behavior: 'instant', block: 'center', inline: 'center' });
        const fr = pick.el.getBoundingClientRect();
        return {
            found: true,
            key: pick.key,
            text: pick.txt,
            aria_label: pick.el.getAttribute('aria-label') || '',
            data_test: pick.el.getAttribute('data-test') || '',
            x: Math.round(fr.left + fr.width / 2),
            y: Math.round(fr.top + fr.height / 2),
            width: Math.round(fr.width),
            height: Math.round(fr.height),
            score: pick.score
        };
    }

    // No eligible completed normal lesson found yet -> scroll UP incrementally
    let scrollTarget = mapRoot;
    while (scrollTarget && scrollTarget !== document.body && scrollTarget !== document.documentElement) {
        const cs = window.getComputedStyle(scrollTarget);
        if (scrollTarget.scrollHeight > scrollTarget.clientHeight + 20 && (cs.overflowY === 'auto' || cs.overflowY === 'scroll')) {
            break;
        }
        scrollTarget = scrollTarget.parentElement;
    }
    if (scrollTarget && scrollTarget !== document.body && scrollTarget !== document.documentElement) {
        const before = scrollTarget.scrollTop;
        scrollTarget.scrollBy(0, -Math.round(scrollTarget.clientHeight * 0.7));
        return { found: false, scrolled: scrollTarget.scrollTop < before };
    }
    const beforeWin = window.scrollY;
    window.scrollBy(0, -Math.round(vpH * 0.7));
    return { found: false, scrolled: window.scrollY < beforeWin };
}
"""


def find_and_scroll_completed_normal_lesson(
    page: Page,
    tried_keys: Optional[set[str]] = None,
    max_up_scrolls: int = 8,
) -> Optional[Dict[str, Any]]:
    """
    Finds an eligible completed normal lesson on the center path map (strictly excluding
    Story, Radio, Listen, Speak, Chest, Trophy, Guidebook, Locked, Unit Review, Jump),
    scrolling UP incrementally when none are currently visible.
    Skips keys in tried_keys so rejected nodes are never retried in a loop.
    """
    tried = list(tried_keys or set())
    print("[*] [Streak-Safe] Searching center path map for a completed normal lesson...")
    for _ in range(max_up_scrolls + 1):
        try:
            res = page.evaluate(JS_FIND_COMPLETED_NORMAL_LESSON, {"triedKeys": tried})
        except Exception as e:
            print(f"[!] [Streak-Safe] Note scanning completed lessons: {e}")
            return None

        if res and res.get("found"):
            time.sleep(0.35)
            label = res.get("text") or res.get("aria_label") or res.get("data_test") or "completed lesson"
            print(f"[+] [Streak-Safe] Found completed normal lesson: '{label}' (score={res.get('score')})")
            return res

        if not res or not res.get("scrolled"):
            break
        time.sleep(0.35)

    print("[*] [Streak-Safe] No eligible completed normal lesson found on the map.")
    return None


def inject_som_tags(page: Page, mode: Optional[str] = None) -> Dict[int, Dict[str, Any]]:
    """
    Injects Set-of-Mark visual markers onto interactive leaf DOM elements.
    mode: 'lesson' for in-lesson choice-only tagging, 'dashboard' for map/popup tagging, or None for auto.
    Returns mapping: tag_id (int) -> element metadata with viewport (x, y).
    """
    mode_desc = f" [Mode: {mode}]" if mode else ""
    print(f"[*] [SoM Tagger] Scanning leaf elements and placing anti-collision tags{mode_desc}...")
    raw_tags: List[Dict[str, Any]] = page.evaluate(JS_SOM_TAGGER, mode)

    tag_map: Dict[int, Dict[str, Any]] = {}
    for item in raw_tags:
        tid = int(item["tag_id"])
        tag_map[tid] = item

    print(f"[+] [SoM Tagger] Successfully marked {len(tag_map)} leaf elements.")
    for tid, info in list(tag_map.items())[:6]:
        desc = f" ('{info['text']}')" if info.get("text") else ""
        print(f"    - Tag [{tid}] at ({info['x']}, {info['y']}){desc}")
    if len(tag_map) > 6:
        print(f"    ... and {len(tag_map) - 6} more tags.")

    return tag_map


def remove_som_tags(page: Page) -> None:
    """Removes the injected visual overlay container from the browser DOM."""
    try:
        page.evaluate(JS_SOM_CLEANUP)
    except Exception:
        pass


# ------------------------------------------------------------------------------
# 3. Vision LLM Pipeline & Safe JSON Parser
# ------------------------------------------------------------------------------
def encode_image_to_base64(image_path: Union[str, Path]) -> tuple[str, str]:
    """Encodes image to base64 data string."""
    file_path = Path(image_path).resolve()
    if not file_path.exists():
        raise FileNotFoundError(f"Image not found: {file_path}")

    ext = file_path.suffix.lower().lstrip(".")
    mime_type = f"image/{'png' if ext == 'png' else 'jpeg'}"

    with open(file_path, "rb") as f:
        encoded = base64.b64encode(f.read()).decode("utf-8")

    return encoded, mime_type


def clean_json_response(raw_text: str) -> Dict[str, Any]:
    """
    Safely extracts and parses JSON from the LLM response, stripping markdown backticks.
    Includes auto-repair for truncated JSON strings.
    """
    text = (raw_text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"\s*```\s*$", "", text, flags=re.MULTILINE)
    text = text.strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    # Greedy search for outermost JSON object
    match = re.search(r"\{[\s\S]+\}", text)
    if match:
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError:
            pass

    # Fallback non-greedy search
    match_ng = re.search(r"\{[\s\S]*?\}", text)
    if match_ng:
        try:
            return json.loads(match_ng.group(0))
        except json.JSONDecodeError:
            pass

    # Truncated JSON auto-repair (close unclosed brackets/braces)
    if "{" in text:
        brace_idx = text.find("{")
        sub = text[brace_idx:].strip()
        for suffix in ["]}", "}", "\"]\n}", "\"\n}"]:
            try:
                return json.loads(sub + suffix)
            except json.JSONDecodeError:
                pass

    raise ValueError(f"Failed to parse valid JSON from LLM output:\n{raw_text}")


def extract_target_tags_fallback(raw_text: str) -> Optional[List[int]]:
    """
    Lightweight regex fallback to recover target_tags if the model output was truncated
    before valid JSON could be closed or if JSON parsing failed.
    """
    if not raw_text:
        return None

    # Pattern 1: "target_tags" with array (with or without closing bracket)
    # e.g. "target_tags": [2, 1] or "target_tags": [2, 1
    m1 = re.search(r'["\']?target_tags["\']?\s*[:=]\s*\[\s*([0-9,\s]+)\]?', raw_text, re.IGNORECASE)
    if m1:
        nums = [int(n) for n in re.findall(r'\d+', m1.group(1))]
        if nums:
            return nums

    # Pattern 2: "target_tag" with single number or bracket
    # e.g. "target_tag": 2 or "target_tag": [2]
    m2 = re.search(r'["\']?target_tag["\']?\s*[:=]\s*\[?\s*(\d+)\s*\]?', raw_text, re.IGNORECASE)
    if m2:
        return [int(m2.group(1))]

    # Pattern 3: "tags": [2, 1] or tags: [2, 1]
    m3 = re.search(r'["\']?tags["\']?\s*[:=]\s*\[\s*([0-9,\s]+)\]?', raw_text, re.IGNORECASE)
    if m3:
        nums = [int(n) for n in re.findall(r'\d+', m3.group(1))]
        if nums:
            return nums

    # Pattern 4: target tags are [2, 1] or target tags: 2, 1
    m4 = re.search(r'target\s+tags?\s*(?:are|is|:)\s*\[?\s*([0-9,\s]+)\]?', raw_text, re.IGNORECASE)
    if m4:
        nums = [int(n) for n in re.findall(r'\d+', m4.group(1))]
        if nums:
            return nums

    return None


def _get_error_status_code(err: Exception) -> Optional[int]:
    """Safely extracts an HTTP status code from OpenAI/httpx/mock exceptions."""
    code = getattr(err, "status_code", None)
    if isinstance(code, int):
        return code
    resp = getattr(err, "response", None)
    if resp is not None:
        resp_code = getattr(resp, "status_code", None)
        if isinstance(resp_code, int):
            return resp_code
    return None


def _is_param_rejection_error(err: Exception) -> bool:
    """Returns True only for parameter-rejection errors (HTTP 400 / 422 / BadRequestError)."""
    status = _get_error_status_code(err)
    if status in (400, 422):
        return True
    if isinstance(err, (BadRequestError, UnprocessableEntityError)):
        return True
    return False


def _is_transient_llm_error(err: Exception) -> bool:
    """Returns True for transient errors worth retrying (429, 5xx, timeout, connection)."""
    status = _get_error_status_code(err)
    if status in (429, 500, 502, 503, 504):
        return True
    if isinstance(
        err,
        (
            RateLimitError,
            InternalServerError,
            APITimeoutError,
            APIConnectionError,
            httpx.TimeoutException,
            httpx.TransportError,
            TimeoutError,
            ConnectionError,
        ),
    ):
        return True
    return False


def _is_openrouter_base_url(base_url: str) -> bool:
    return "openrouter.ai" in (base_url or "").lower()


def _is_zero_price(val: Any) -> bool:
    if val is None or val == "":
        return False
    try:
        return float(val) == 0.0
    except (TypeError, ValueError):
        return False


def discover_openrouter_free_vision_models(force_refresh: bool = False) -> List[str]:
    """
    Fetches live models from OpenRouter (GET {LLM_BASE_URL}/models) and filters strictly
    for free AND vision/image-input, text-output chat models.
    Never falls back to text-only, paid, or audio/image-generation models.
    """
    global _OPENROUTER_DISCOVERY_DONE, _OPENROUTER_DISCOVERED_MODELS
    if not _is_openrouter_base_url(LLM_BASE_URL):
        return []
    if _OPENROUTER_DISCOVERY_DONE and not force_refresh:
        return [m for m in _OPENROUTER_DISCOVERED_MODELS if m not in FAILED_MODELS]

    models_url = f"{LLM_BASE_URL.rstrip('/')}/models"
    print(f"[*] [Model Discovery] Querying OpenRouter live models ({models_url})...")
    try:
        resp = httpx.get(models_url, timeout=15.0)
        resp.raise_for_status()
        payload = resp.json()
        raw_models = payload.get("data", []) if isinstance(payload, dict) else []
    except Exception as e:
        print(f"[!] [Model Discovery] Could not fetch OpenRouter models: {e}")
        return []

    candidates: List[tuple[int, str]] = []
    for m in raw_models:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        if not mid or mid in FAILED_MODELS:
            continue

        pricing = m.get("pricing") or {}
        if not (_is_zero_price(pricing.get("prompt")) and _is_zero_price(pricing.get("completion"))):
            continue

        arch = m.get("architecture") or {}
        in_mods = [str(x).lower() for x in (arch.get("input_modalities") or [])]
        out_mods = [str(x).lower() for x in (arch.get("output_modalities") or [])]
        modality = str(arch.get("modality") or "").lower()
        mod_in, _, mod_out = modality.partition("->")

        has_image_input = ("image" in in_mods) or ("image" in mod_in)
        has_text_output = ("text" in out_mods) or ("text" in mod_out)
        # Exclude non-chat audio/image generation outputs (e.g. text+image->text+audio)
        has_non_text_output = (
            ("audio" in out_mods)
            or ("image" in out_mods)
            or ("audio" in mod_out)
            or ("image" in mod_out)
        )
        if not has_image_input or not has_text_output or has_non_text_output:
            continue

        # Prefer fast standard :free vision models over heavy reasoning/omni models and meta-router
        mid_lower = mid.lower()
        is_slow_heavy = ("reasoning" in mid_lower) or ("omni" in mid_lower)
        if mid == "openrouter/free":
            priority = 4
        elif mid.endswith(":free") and not is_slow_heavy:
            priority = 0
        elif not is_slow_heavy:
            priority = 1
        elif mid.endswith(":free"):
            priority = 2
        else:
            priority = 3
        candidates.append((priority, mid))

    candidates.sort(key=lambda item: item[0])
    discovered: List[str] = []
    seen: set[str] = set()
    for _, mid in candidates:
        if mid not in seen:
            seen.add(mid)
            discovered.append(mid)

    _OPENROUTER_DISCOVERY_DONE = True
    _OPENROUTER_DISCOVERED_MODELS = discovered
    print(f"[+] [Model Discovery] Found {len(discovered)} free vision-capable OpenRouter model(s).")
    return [m for m in discovered if m not in FAILED_MODELS]


def _response_has_content(response: Any) -> bool:
    """Returns True if completion response has non-empty content or reasoning text."""
    try:
        choices = getattr(response, "choices", None) or []
        if not choices:
            return False
        msg = choices[0].message
        content = (getattr(msg, "content", None) or "").strip()
        reasoning = (getattr(msg, "reasoning", None) or "").strip()
        return bool(content or reasoning)
    except Exception:
        return False


def _call_single_model_with_retries(
    client: OpenAI,
    model_id: str,
    messages: List[Dict[str, Any]],
    temperature: float = 0.1,
    max_tokens: int = 3000,
    use_low_reasoning: bool = True,
    is_primary: bool = True,
    timeout_sec: float = 20.0,
) -> Any:
    """
    Calls one model with:
    - extra_body drop/retry ONLY on HTTP 400 / 422 / BadRequestError.
    - For active/primary model: at most 1 quick retry (2s) on transient 429/5xx or timeout (<=20s).
    - For fallback/discovered models: 0 retries on 429/5xx/timeout (fail over immediately).
    """
    send_extra_body = use_low_reasoning and (model_id not in NO_REASONING_EXTRA_BODY_MODELS)
    max_retries = 1 if is_primary else 0
    attempt = 0

    while True:
        kwargs: Dict[str, Any] = {
            "model": model_id,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "timeout": timeout_sec,
        }
        if send_extra_body:
            kwargs["extra_body"] = {"reasoning": {"effort": "low"}}

        try:
            response = client.chat.completions.create(**kwargs)
            if not _response_has_content(response):
                raise RuntimeError(f"Model '{model_id}' returned an empty response.")
            return response
        except Exception as err:
            if send_extra_body and _is_param_rejection_error(err):
                NO_REASONING_EXTRA_BODY_MODELS.add(model_id)
                print(
                    f"[*] [LLM] Note: extra_body reasoning effort rejected by '{model_id}' "
                    f"({err}). Caching model in NO_REASONING_EXTRA_BODY_MODELS and retrying without extra_body..."
                )
                send_extra_body = False
                continue

            if _is_transient_llm_error(err) and attempt < max_retries:
                is_timeout = isinstance(err, (APITimeoutError, httpx.TimeoutException, TimeoutError))
                if is_timeout and timeout_sec > 20.0:
                    raise
                attempt += 1
                delay = 2.0
                print(
                    f"[*] [LLM] Transient error from '{model_id}' ({err}). "
                    f"Retrying {attempt}/{max_retries} in {delay:.0f}s..."
                )
                time.sleep(delay)
                continue

            raise


def _create_chat_completion_with_fallback(
    messages: List[Dict[str, Any]],
    temperature: float = 0.1,
    max_tokens: int = 3000,
    use_low_reasoning: bool = True,
    label: str = "LLM",
) -> Any:
    """
    Reusable OpenAI-compatible chat completion helper with:
    - Session-level ACTIVE_MODEL and FAILED_MODELS tracking.
    - max_retries=0 on OpenAI SDK so hidden SDK retries never cause 3-minute hangs.
    - Fast timeouts (20s primary, 15s fallback/discovered).
    - Optional LLM_FALLBACK_MODELS list.
    - Lazy live discovery of free vision-capable OpenRouter models when primary fails
      or LLM_MODEL is empty (OpenRouter base URL only).
    """
    global ACTIVE_MODEL

    if not LLM_API_KEY:
        raise ValueError("Missing LLM_API_KEY! Please configure your .env file.")

    # max_retries=0 prevents hidden OpenAI SDK retry loops (default is 2 -> 3x hang!)
    primary_client = OpenAI(
        api_key=LLM_API_KEY,
        base_url=LLM_BASE_URL,
        http_client=httpx.Client(timeout=20.0),
        max_retries=0,
        default_headers={
            "HTTP-Referer": "https://github.com/duolingo-agent",
            "X-Title": "Duolingo-SoM-Agent",
        },
    )
    fallback_client = OpenAI(
        api_key=LLM_API_KEY,
        base_url=LLM_BASE_URL,
        http_client=httpx.Client(timeout=15.0),
        max_retries=0,
        default_headers={
            "HTTP-Referer": "https://github.com/duolingo-agent",
            "X-Title": "Duolingo-SoM-Agent",
        },
    )

    # Phase 1: Try current ACTIVE_MODEL (or LLM_MODEL), then explicit LLM_FALLBACK_MODELS
    primary_candidates: List[str] = []
    starting_model = ACTIVE_MODEL or LLM_MODEL
    for cand in [starting_model, *LLM_FALLBACK_MODELS]:
        if cand and cand not in FAILED_MODELS and cand not in primary_candidates:
            primary_candidates.append(cand)

    last_error: Optional[Exception] = None
    is_openrouter = _is_openrouter_base_url(LLM_BASE_URL)
    initial_model = starting_model

    for idx, model_id in enumerate(primary_candidates):
        is_primary = (idx == 0 and model_id == starting_model)
        client = primary_client if is_primary else fallback_client
        t_sec = 20.0 if is_primary else 15.0
        try:
            print(f"[*] [{label}] Requesting decision from '{model_id}' (timeout={t_sec:.0f}s)...")
            response = _call_single_model_with_retries(
                client=client,
                model_id=model_id,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                use_low_reasoning=use_low_reasoning,
                is_primary=is_primary,
                timeout_sec=t_sec,
            )
            if model_id != ACTIVE_MODEL:
                ACTIVE_MODEL = model_id
                if model_id != initial_model:
                    print(f"[+] Switched to working fallback model: {model_id}")
            return response
        except Exception as err:
            last_error = err
            if _get_error_status_code(err) == 401:
                print(
                    "\n[!] Authentication failed (HTTP 401). Please verify LLM_API_KEY in your .env file."
                )
                raise RuntimeError("LLM authentication failed (HTTP 401). Check LLM_API_KEY in .env.") from err
            FAILED_MODELS.add(model_id)
            print(f"[!] [{label}] Model '{model_id}' failed: {err}")

    # Phase 2: Dynamic OpenRouter discovery (ONLY when primary/fallbacks failed or LLM_MODEL empty)
    if is_openrouter:
        discovered_models = discover_openrouter_free_vision_models()
        for model_id in discovered_models:
            if model_id in FAILED_MODELS:
                continue
            try:
                print(f"[*] [{label}] Trying discovered OpenRouter vision model '{model_id}' (timeout=15s)...")
                response = _call_single_model_with_retries(
                    client=fallback_client,
                    model_id=model_id,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    use_low_reasoning=use_low_reasoning,
                    is_primary=False,
                    timeout_sec=15.0,
                )
                ACTIVE_MODEL = model_id
                print(f"[+] Switched to working OpenRouter vision model: {model_id}")
                return response
            except Exception as err:
                last_error = err
                if _get_error_status_code(err) == 401:
                    print(
                        "\n[!] Authentication failed (HTTP 401). Please verify LLM_API_KEY in your .env file."
                    )
                    raise RuntimeError("LLM authentication failed (HTTP 401). Check LLM_API_KEY in .env.") from err
                FAILED_MODELS.add(model_id)
                print(f"[!] [{label}] Discovered model '{model_id}' failed: {err}")

    # Phase 3: Friendly final error message (no secrets exposed)
    print("\n" + "!" * 65)
    print("[!] All configured and fallback LLM models failed.")
    print("    Please check your internet connection and LLM_API_KEY in .env,")
    print("    retry later (free-tier providers can be temporarily overloaded),")
    print("    or change LLM_MODEL / LLM_FALLBACK_MODELS in .env (e.g., switch to Gemini).")
    print("!" * 65)
    raise RuntimeError(
        f"All LLM model candidates failed. Last error: {last_error}"
    ) from last_error


def get_som_action(
    image_path: Union[str, Path],
    tag_map: Optional[Dict[int, Dict[str, Any]]] = None,
    aria_tree: Optional[str] = None,
    network_text: Optional[str] = None,
    system_prompt: Optional[str] = None,
    user_prompt: Optional[str] = None
) -> Dict[str, Any]:
    """
    Sends the tagged screenshot to the configured OpenAI-compatible Vision LLM and returns
    the parsed decision containing an array of 'target_tags'. Supports custom system/user prompts.
    Dynamically appends available tag IDs to ground the LLM and eliminate hallucinations.
    """
    base64_data, mime_type = encode_image_to_base64(image_path)

    active_system_prompt = system_prompt or SOM_SYSTEM_PROMPT
    active_user_prompt = user_prompt or (
        "Look at the marked Duolingo exercise screenshot and Accessibility Tree.\n"
        "Determine the correct target_tags in order to click.\n"
        "Respond ONLY with the JSON object."
    )

    # Prepend Network Ground-Truth Text if available (highest priority)
    if network_text and network_text.strip():
        ground_truth_block = (
            "--- NETWORK GROUND-TRUTH TEXT ---\n"
            f"{network_text.strip()}\n"
            "---------------------------------\n\n"
        )
        active_user_prompt = ground_truth_block + active_user_prompt

    # Prepend clean Accessibility Tree text if provided
    if aria_tree and aria_tree.strip():
        active_user_prompt = f"Accessibility Tree (Exercise Text):\n{aria_tree.strip()}\n\n" + active_user_prompt

    # Safeguard 2: Dynamically pass valid tag IDs and text labels to ground the LLM
    if tag_map:
        valid_tags_dict = {
            tid: (info.get("text") or info.get("tag_name") or "Element")
            for tid, info in tag_map.items()
        }
        tag_info_str = f"\n\nValid Tags: {valid_tags_dict}"
        tag_instruction = "\nCRITICAL: You MUST ONLY output tag IDs that exist in the Valid Tags dictionary."
        active_user_prompt += tag_info_str + tag_instruction

    messages = [
        {"role": "system", "content": active_system_prompt},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": active_user_prompt
                },
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime_type};base64,{base64_data}"}
                }
            ]
        }
    ]

    response = _create_chat_completion_with_fallback(
        messages=messages,
        temperature=0.1,
        max_tokens=3000,
        use_low_reasoning=True,
        label="LLM Vision",
    )

    choice = response.choices[0]
    raw_content = choice.message.content or ""
    reasoning_content = getattr(choice.message, "reasoning", "") or ""
    if not raw_content.strip() and reasoning_content:
        raw_content = reasoning_content

    full_output_text = f"{reasoning_content}\n{raw_content}".strip()

    try:
        action_data = clean_json_response(raw_content)
    except Exception as json_err:
        print(f"[!] [JSON Parse Error] {json_err}. Attempting regex fallback on LLM text...")
        fallback_tags = extract_target_tags_fallback(full_output_text)
        if fallback_tags is not None and len(fallback_tags) > 0:
            print(f"[+] [Regex Fallback] Successfully extracted target_tags: {fallback_tags}")
            action_data = {
                "action": "click",
                "target_tags": fallback_tags,
                "reasoning": "Recovered via regex fallback from LLM output."
            }
        else:
            raise

    # Multi-click extraction: support both 'target_tags' and fallback 'target_tag'
    raw_tags = action_data.get("target_tags")
    if raw_tags is None:
        single = action_data.get("target_tag")
        raw_tags = [single] if single is not None else []

    if not isinstance(raw_tags, list):
        raw_tags = [raw_tags]

    parsed_tags = []
    for item in raw_tags:
        match = re.search(r"\d+", str(item))
        if match:
            parsed_tags.append(int(match.group(0)))

    # Safeguard 1: Single-Tag Fast-Path Fallback
    if tag_map and len(tag_map) == 1:
        only_tag = list(tag_map.keys())[0]
        valid_in_parsed = [t for t in parsed_tags if t in tag_map]
        if not valid_in_parsed:
            print(f"[*] [Single-Tag Fast-Path] tag_map has only 1 available tag: [{only_tag}]. "
                  f"Overriding LLM hallucinated tags {parsed_tags} with [{only_tag}].")
            parsed_tags = [only_tag]

    action_data["target_tags"] = parsed_tags

    if "reasoning" in action_data:
        print(f"[*] [LLM Reasoning]: {action_data['reasoning']}")
    print(f"[+] [Target Tags to Click]: {action_data['target_tags']}")

    return action_data


# ------------------------------------------------------------------------------
# 4. Sequential Multi-Click Execution
# ------------------------------------------------------------------------------
def execute_som_clicks(
    page: Page,
    target_tags: List[int],
    tag_map: Dict[int, Dict[str, Any]]
) -> None:
    """
    Executes clicks sequentially for every tag ID in target_tags.
    Scrolls each target into view via [data-som-id] (if present) and clicks its
    fresh bounding-box center so off-view/scrolled options never use stale coordinates.
    Includes Single-Tag Fast-Path fallback if target_tags is invalid.
    """
    # Safeguard 1: Single-Tag Fast-Path
    if len(tag_map) == 1:
        only_tag = list(tag_map.keys())[0]
        valid_in_target = [t for t in target_tags if t in tag_map]
        if not valid_in_target:
            print(f"[*] [Single-Tag Fast-Path] Falling back to the only available Tag [{only_tag}].")
            target_tags = [only_tag]

    if not target_tags:
        print("[!] Warning: target_tags array is empty. No elements clicked.")
        return

    print(f"[*] [Execution] Executing {len(target_tags)} click(s) in sequence...")

    for tid in target_tags:
        if tid not in tag_map:
            print(f"[!] Warning: Tag [{tid}] not found in tag map. Skipping.")
            continue

        item = tag_map[tid]
        x, y = item["x"], item["y"]
        desc = item.get("text") or item.get("tag_name") or "Element"

        # Scroll into view and refresh bounding-box center whenever the DOM tag exists
        try:
            loc = page.locator(f'[data-som-id="{tid}"]').first
            if loc.count() > 0:
                loc.scroll_into_view_if_needed(timeout=3000)
                time.sleep(0.1)
                box = loc.bounding_box()
                if box and box["width"] > 0 and box["height"] > 0:
                    x = round(box["x"] + box["width"] / 2)
                    y = round(box["y"] + box["height"] / 2)
        except Exception as e:
            print(f"    [!] Note refreshing Tag [{tid}] coordinates: {e}. Using tagged coords.")

        print(f"    -> Clicking Tag [{tid}] ('{desc}') at ({x}, {y})")
        page.mouse.move(x, y)
        time.sleep(0.12)
        page.mouse.click(x, y)
        time.sleep(0.25)

    print("[+] [Execution] Sequence completed.")


# ------------------------------------------------------------------------------
# 5. Multimodal ARIA-Snapshot & Cropped Vision SoM Challenge Solver
# ------------------------------------------------------------------------------
def get_challenge_aria_snapshot(page: Page) -> str:
    """
    Extracts clean accessibility tree text from the active challenge container
    using Playwright's native aria_snapshot(). Bypasses DOM token fragmentation.
    """
    selectors = [
        '[data-test*="challenge"]',
        '[data-test="challenge"]',
        'main',
        'body'
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.is_visible():
                snapshot = loc.aria_snapshot()
                if snapshot and snapshot.strip():
                    return snapshot.strip()
        except Exception:
            continue
    try:
        return page.aria_snapshot().strip()
    except Exception:
        return ""


def capture_and_crop_challenge_screenshot(
    page: Page,
    output_path: Union[str, Path]
) -> Path:
    """
    Captures full viewport screenshot (so all fixed SoM overlays are rendered),
    then crops tightly around the challenge container (with padding)
    to eliminate huge empty left/right white margins and maximize resolution.
    """
    out_path = Path(output_path).resolve()
    full_temp_path = out_path.parent / f"full_{out_path.name}"

    # Take full viewport screenshot with active SoM overlay badges
    page.screenshot(path=str(full_temp_path), full_page=False)

    try:
        challenge_loc = page.locator(
            '[data-test*="challenge"], [class*="challenge"], main'
        ).first

        if challenge_loc.is_visible():
            box = challenge_loc.bounding_box()
            if box:
                # Derive real CSS-to-screenshot dimensions (works with no_viewport=True & HiDPI)
                css_vp = page.evaluate("({width: window.innerWidth, height: window.innerHeight})")
                css_w = max(1, float(css_vp.get("width") or 1))
                css_h = max(1, float(css_vp.get("height") or 1))

                with Image.open(full_temp_path) as img:
                    img_w, img_h = img.size
                    scale_x = img_w / css_w
                    scale_y = img_h / css_h

                    # Add proportional padding to preserve badges & underlines
                    pad_x = 30 * scale_x
                    pad_y = 35 * scale_y
                    left = max(0, int((box["x"] * scale_x) - pad_x))
                    top = max(0, int((box["y"] * scale_y) - pad_y))
                    right = min(img_w, int(((box["x"] + box["width"]) * scale_x) + pad_x))
                    bottom = min(img_h, int(((box["y"] + box["height"]) * scale_y) + pad_y))

                    crop_w = right - left
                    crop_h = bottom - top
                    if crop_w >= 280 and crop_h >= 180:
                        cropped = img.crop((left, top, right, bottom))
                        cropped.save(out_path)
                        print(f"[+] [Screenshot Crop] Cropped challenge area: ({left}, {top}) to ({right}, {bottom}) [{crop_w}x{crop_h}px]")
                        cropped_ok = True
                    else:
                        cropped_ok = False
                if cropped_ok:
                    if full_temp_path.exists():
                        try:
                            full_temp_path.unlink()
                        except Exception:
                            pass
                    return out_path
    except Exception as e:
        print(f"[!] [Screenshot Crop] Note during crop: {e}. Falling back to full screenshot.")

    # Fallback to full screenshot
    if full_temp_path.exists():
        if full_temp_path != out_path:
            full_temp_path.replace(out_path)
    return out_path


def _get_visible_challenge_text(page: Page) -> str:
    """Extracts visible prompt text from the active challenge container."""
    for sel in ('[data-test*="challenge"]', '[data-test="challenge"]', 'main', 'body'):
        try:
            loc = page.locator(sel).first
            if loc.is_visible():
                txt = (loc.inner_text() or "").strip()
                if txt:
                    return txt
        except Exception:
            continue
    return ""


def _extract_typing_text_fallback(raw_text: str) -> str:
    """Fallback regex extractor for {"action": "type", "text": "..."} if JSON parsing fails."""
    if not raw_text:
        return ""
    m = re.search(r'["\']text["\']\s*:\s*"([^"]*)"', raw_text, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    m_single = re.search(r"['\"]text['\"]\s*:\s*'([^']*)'", raw_text, re.IGNORECASE)
    if m_single:
        return m_single.group(1).strip()
    return ""


def _request_typing_answer(
    prompt_text: str,
    aria_tree: str,
    image_path: Optional[Union[str, Path]] = None,
    system_prompt: Optional[str] = None
) -> str:
    """Requests the exact answer string to type from the OpenAI-compatible Vision LLM."""
    user_parts = []
    if prompt_text and prompt_text.strip():
        user_parts.append(f"Visible Challenge Text:\n{prompt_text.strip()}")
    if aria_tree and aria_tree.strip():
        user_parts.append(f"Accessibility Tree:\n{aria_tree.strip()}")
    user_parts.append('Respond ONLY with strict JSON: {"action": "type", "text": "<exact answer to type>"}')
    text_prompt = "\n\n".join(user_parts)

    content: List[Dict[str, Any]] = [{"type": "text", "text": text_prompt}]
    if image_path and Path(image_path).exists():
        base64_data, mime_type = encode_image_to_base64(image_path)
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:{mime_type};base64,{base64_data}"}
        })

    messages = [
        {"role": "system", "content": system_prompt or TYPING_SOLVER_SYSTEM_PROMPT},
        {"role": "user", "content": content}
    ]

    response = _create_chat_completion_with_fallback(
        messages=messages,
        temperature=0.1,
        max_tokens=1000,
        use_low_reasoning=True,
        label="Typing Solver",
    )

    choice = response.choices[0]
    raw_content = choice.message.content or ""
    reasoning_content = getattr(choice.message, "reasoning", "") or ""
    if not raw_content.strip() and reasoning_content:
        raw_content = reasoning_content

    try:
        data = clean_json_response(raw_content)
        ans = str(data.get("text") or "").strip()
        if ans:
            return ans
    except Exception as json_err:
        print(f"[!] [Typing Solver] JSON parse error: {json_err}. Attempting regex fallback...")

    return _extract_typing_text_fallback(f"{reasoning_content}\n{raw_content}")


def _is_check_button_enabled(page: Page, timeout_sec: float = 2.5) -> bool:
    """Polls briefly to verify that the CHECK button became enabled after typing."""
    selectors = (
        '[data-test="player-next"]',
        'button:has-text("CHECK")',
        'button:has-text("Check")',
    )
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.is_visible() and loc.is_enabled():
                    return True
            except Exception:
                continue
        time.sleep(0.2)
    return False


def fill_typing_input(page: Page, input_locator, answer: str, force_keyboard: bool = False) -> bool:
    """
    Reliably enters text into <input>, <textarea>, or [contenteditable="true"].
    Uses .fill() for native input/textarea and keyboard.type(..., delay=25) for contenteditable
    (or when force_keyboard=True) so React state updates and enables CHECK.
    """
    try:
        is_content_editable = False
        if not force_keyboard:
            is_content_editable = bool(input_locator.evaluate(
                "el => el.isContentEditable && el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA'"
            ))

        input_locator.click()
        time.sleep(0.1)

        if force_keyboard or is_content_editable:
            # Clear existing text across OSes, then type with delay for React listeners
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.press("Backspace")
            time.sleep(0.05)
            page.keyboard.type(answer, delay=25)
        else:
            input_locator.fill("")
            input_locator.fill(answer)

        return True
    except Exception as e:
        print(f"[!] [Typing Solver] Failed while typing into input: {e}")
        return False


def solve_typing_challenge(page: Page, input_locator=None) -> Dict[str, Any]:
    """
    Solves a Duolingo typing/free-text challenge (Condition B):
    1. Extracts visible prompt text and ARIA snapshot.
    2. Matches against intercepted SESSION_CHALLENGES via match_network_typing_challenge.
       Uses correct_solutions[0] directly when available (skips LLM call).
    3. Otherwise sends prompt/ARIA/cropped screenshot to the Vision LLM for strict JSON:
       {"action": "type", "text": "<exact answer to type>"}.
    4. Types answer reliably into the active input and verifies CHECK becomes enabled.
    """
    print("\n[*] [Typing Solver] Starting free-text challenge solver...")

    if input_locator is None:
        input_locator = page.locator(
            'input[type="text"]:visible, textarea:visible, [contenteditable="true"]:visible, [data-test="challenge-text-input"]:visible'
        ).first

    aria_tree = get_challenge_aria_snapshot(page)
    visible_text = _get_visible_challenge_text(page)
    combined_text = f"{visible_text}\n{aria_tree}".strip()

    matched_challenge = match_network_typing_challenge(combined_text)
    answer = ""
    source = "none"

    if matched_challenge:
        solutions = matched_challenge.get("correct_solutions") or []
        if solutions and str(solutions[0]).strip():
            answer = str(solutions[0]).strip()
            source = "network"
            print(f"[+] [Typing Solver] Using network ground-truth answer directly: '{answer}'")

    if not answer:
        cropped_path = BASE_DIR / "lesson_typing_som.png"
        try:
            capture_and_crop_challenge_screenshot(page, cropped_path)
        except Exception as e:
            print(f"[!] [Typing Solver] Screenshot capture note: {e}")
            cropped_path = None
        try:
            answer = _request_typing_answer(visible_text, aria_tree, image_path=cropped_path)
            source = "llm"
            if answer:
                print(f"[+] [Typing Solver] LLM returned answer: '{answer}'")
        except Exception as e:
            print(f"[!] [Typing Solver] LLM request failed: {e}")
            return {
                "action": "type",
                "text": "",
                "success": False,
                "source": "llm",
                "matched_challenge": matched_challenge,
                "reason": str(e),
            }

    if not answer:
        print("[!] [Typing Solver] Could not determine an answer to type.")
        return {
            "action": "type",
            "text": "",
            "success": False,
            "source": source,
            "matched_challenge": matched_challenge,
            "reason": "empty_answer",
        }

    typed_ok = fill_typing_input(page, input_locator, answer, force_keyboard=False)
    if not typed_ok:
        return {
            "action": "type",
            "text": answer,
            "success": False,
            "source": source,
            "matched_challenge": matched_challenge,
            "reason": "type_error",
        }

    check_enabled = _is_check_button_enabled(page, timeout_sec=2.0)
    if not check_enabled:
        print("[*] [Typing Solver] CHECK not enabled after .fill(); retrying with keyboard.type(delay=25)...")
        if fill_typing_input(page, input_locator, answer, force_keyboard=True):
            check_enabled = _is_check_button_enabled(page, timeout_sec=2.5)

    if check_enabled:
        print("[+] [Typing Solver] Answer entered and CHECK button is enabled.")
    else:
        print("[!] [Typing Solver] CHECK button remained disabled after typing.")

    return {
        "action": "type",
        "text": answer,
        "success": check_enabled,
        "source": source,
        "matched_challenge": matched_challenge,
    }


def _solve_native_select_challenge(page: Page, aria_tree: str) -> Optional[Dict[str, Any]]:
    """
    Detects and solves challenges containing a visible native <select> dropdown.
    Passes all option texts + challenge context to network matcher / Vision LLM,
    then selects the chosen option via Playwright select_option().
    """
    select_loc = page.locator('[data-test*="challenge"] select:visible, select:visible').first
    try:
        if select_loc.count() == 0 or not select_loc.is_visible():
            return None
    except Exception:
        return None

    options = select_loc.evaluate("""(sel) => {
        return Array.from(sel.options).map((opt, idx) => ({
            index: idx,
            value: opt.value,
            text: (opt.textContent || opt.label || '').trim(),
            disabled: opt.disabled === true
        })).filter(o => !o.disabled && o.text.length > 0);
    }""")
    if not options:
        return None

    print(f"[*] [Select Solver] Detected native <select> with {len(options)} option(s).")
    tag_map: Dict[int, Dict[str, Any]] = {}
    for i, opt in enumerate(options, 1):
        tag_map[i] = {
            "tag_id": i,
            "x": 0,
            "y": 0,
            "tag_name": "OPTION",
            "text": opt["text"],
            "value": opt["value"],
            "option_index": opt["index"],
        }

    matched_challenge = match_network_challenge(tag_map)
    network_text = format_challenge_network_text(matched_challenge) if matched_challenge else None

    cropped_screenshot_path = BASE_DIR / "lesson_cropped_som.png"
    capture_and_crop_challenge_screenshot(page, cropped_screenshot_path)

    action_data = get_som_action(
        cropped_screenshot_path,
        tag_map=tag_map,
        aria_tree=aria_tree,
        network_text=network_text,
        system_prompt=SOM_SYSTEM_PROMPT,
        user_prompt=(
            "This exercise uses a dropdown <select> list. "
            "Choose the single best option tag ID from Valid Tags. Respond ONLY with the JSON object."
        ),
    )
    target_tags = action_data.get("target_tags") or []
    if not target_tags or target_tags[0] not in tag_map:
        return {"target_tags": [], "mode": "select", "tag_map": tag_map, "selected": False}

    chosen = tag_map[target_tags[0]]
    try:
        select_loc.select_option(label=chosen["text"])
    except Exception:
        select_loc.select_option(value=chosen["value"])

    print(f"[+] [Select Solver] Selected option [{target_tags[0]}] ('{chosen['text']}').")
    action_data["mode"] = "select"
    action_data["tag_map"] = tag_map
    action_data["matched_challenge"] = matched_challenge
    action_data["selected"] = True
    return action_data


def _normalize_choice_exact(text: str) -> str:
    """
    Normalizes a choice/solution string for exact unambiguous comparison:
    strips leading numeric choice indices (e.g. '1 ', '2. ', '3) '), strips punctuation,
    collapses whitespace, and lowercases.
    """
    t = (text or "").strip()
    t = re.sub(r"^\d+[\.\)\s]+", "", t)
    t = re.sub(r"[^\w\s']", " ", t)
    t = re.sub(r"\s+", " ", t).strip().lower()
    return t


def _match_unique_ground_truth_tag(
    matched_challenge: Optional[Dict[str, Any]],
    tag_map: Dict[int, Dict[str, Any]],
) -> Optional[int]:
    """
    Returns the tag ID iff matched_challenge has exactly 1 non-empty correct_solutions entry
    that matches EXACTLY 1 tag in tag_map after normalization. Otherwise returns None.
    """
    if not matched_challenge or not tag_map:
        return None
    solutions = [str(s).strip() for s in (matched_challenge.get("correct_solutions") or []) if str(s or "").strip()]
    if len(solutions) != 1:
        return None

    target_norm = _normalize_choice_exact(solutions[0])
    if not target_norm:
        return None

    matches = [
        tid
        for tid, info in tag_map.items()
        if _normalize_choice_exact(info.get("text") or "") == target_norm
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def solve_challenge(page: Page, context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Unified Multimodal ARIA-Snapshot + Cropped Vision SoM Pipeline for ALL Condition C exercises.

    Workflow:
    1. Extracts clean text via Playwright ARIA snapshot (locator.aria_snapshot()).
    2. Handles native <select> dropdowns directly via Playwright select_option().
    3. Injects clean, choice-only SoM tags (also capturing off-view options inside
       scrollable inner option containers).
    4. Captures and crops the screenshot tightly around the challenge container.
    5. Sends cropped image + ARIA tree + Valid Tags (all options) to Vision LLM.
    6. Returns action_data (keeping data-som-id attributes intact for execute_som_clicks
       to scroll into view & refresh coordinates; removes overlay badges cleanly).
    """
    print("\n[*] [Multimodal Vision SoM] Starting unified challenge solver...")

    # 1. Extract clean ARIA Tree snapshot
    aria_tree = get_challenge_aria_snapshot(page)
    if aria_tree:
        print("[*] [ARIA Snapshot] Extracted Accessibility Tree:")
        for line in aria_tree.splitlines()[:6]:
            print(f"    {line}")
        if len(aria_tree.splitlines()) > 6:
            print(f"    ... and {len(aria_tree.splitlines()) - 6} more lines.")

    # 1b. Native <select> dropdown handling
    select_result = _solve_native_select_challenge(page, aria_tree)
    if select_result is not None:
        return select_result

    # 2. Choice-only SoM Tagging (includes off-view options inside inner scroll containers)
    tag_map = inject_som_tags(page, mode="lesson")
    if not tag_map:
        print("[!] [Multimodal Vision SoM] No interactive choice tags placed.")
        return {"target_tags": [], "mode": "vision", "tag_map": {}}

    offscreen_scroll_opts = [t for t in tag_map.values() if t.get("in_scroll_container") and t.get("offscreen")]
    if offscreen_scroll_opts:
        print(f"[*] [Scrollable Options] Included {len(offscreen_scroll_opts)} off-view option(s) inside inner scroll container.")

    # Dynamic Network Challenge Matching (Ground Truth)
    matched_challenge = match_network_challenge(tag_map)
    exact_tid = _match_unique_ground_truth_tag(matched_challenge, tag_map)
    if exact_tid is not None:
        desc = tag_map[exact_tid].get("text") or ""
        print(f"[+] [Ground-Truth Shortcut] Exact unique match Tag [{exact_tid}] ('{desc}') — skipping Vision LLM call!")
        remove_som_tags(page)
        return {
            "action": "click",
            "target_tags": [exact_tid],
            "reasoning": "Exact unique match from intercepted network ground truth.",
            "mode": "vision",
            "tag_map": tag_map,
            "matched_challenge": matched_challenge,
            "shortcut": "network_exact",
        }

    network_text = None
    if matched_challenge:
        network_text = format_challenge_network_text(matched_challenge)

    # 3. Capture & Crop Screenshot around Challenge Area
    cropped_screenshot_path = BASE_DIR / "lesson_cropped_som.png"
    capture_and_crop_challenge_screenshot(page, cropped_screenshot_path)

    extra_prompt = None
    if any(t.get("in_scroll_container") for t in tag_map.values()):
        extra_prompt = (
            "Look at the marked Duolingo exercise screenshot, Accessibility Tree, and ALL Valid Tags below.\n"
            "Some options may sit inside a scrollable list below the visible area — consider ALL Valid Tags, "
            "not only the visible ones, when choosing target_tags.\n"
            "Respond ONLY with the JSON object."
        )

    # 4. Multimodal Vision LLM Decision
    action_data = get_som_action(
        cropped_screenshot_path,
        tag_map=tag_map,
        aria_tree=aria_tree,
        network_text=network_text,
        system_prompt=SOM_SYSTEM_PROMPT,
        user_prompt=extra_prompt,
    )
    action_data["mode"] = "vision"
    action_data["tag_map"] = tag_map
    action_data["matched_challenge"] = matched_challenge

    # 5. Clean up SoM visual overlay (keeps data-som-id for scroll-into-view click execution)
    remove_som_tags(page)

    return action_data


STORY_SYSTEM_PROMPT = """You are an expert GUI automation agent completing a Duolingo Story interactive question using Set-of-Mark (SoM) tags.
You are looking at the visible story screen (with numeric tags on clickable answer choices, radio options, or word tokens) and the Accessibility Tree text.

RULES:
- Read the story dialogue and question carefully, then pick the correct tag ID(s) from Valid Tags.
- For single-choice/multiple-choice questions, return one tag ID: [2].
- For tap-the-word / ordered phrase / matching questions, return the required tag IDs in click order.
- Do NOT pick audio replay, speaker, quit, or Continue buttons.
- Keep 'reasoning' strictly under 20 words.

Respond ONLY with a valid JSON object (no markdown code blocks):
{
  "reasoning": "Brief explanation under 20 words.",
  "action": "click",
  "target_tags": [2]
}"""


def solve_story_challenge(page: Page) -> Dict[str, Any]:
    """
    Story-mode interactive question solver (does not assume [data-test*="challenge"] exists).
    1. Captures ARIA snapshot of the visible story body (main -> body).
    2. Injects Story-scoped SoM tags excluding header/quit, audio/speaker icons, hints, and Continue.
    3. Captures a cropped/viewport screenshot and queries the Vision LLM.
    4. Removes overlay badges while keeping data-som-id intact for scroll-into-view clicks.
    """
    print("\n[*] [Story Solver] Scanning active Story interactive question...")

    aria_tree = ""
    for sel in ("main", "body"):
        try:
            loc = page.locator(sel).first
            if loc.is_visible():
                snap = loc.aria_snapshot()
                if snap and snap.strip():
                    aria_tree = snap.strip()
                    break
        except Exception:
            continue

    tag_map = inject_som_tags(page, mode="story")
    if not tag_map:
        print("[!] [Story Solver] No taggable Story answer choices found.")
        return {"target_tags": [], "mode": "story", "tag_map": {}}

    screenshot_path = BASE_DIR / "story_som.png"
    page.screenshot(path=str(screenshot_path), full_page=False)

    action_data = get_som_action(
        screenshot_path,
        tag_map=tag_map,
        aria_tree=aria_tree,
        system_prompt=STORY_SYSTEM_PROMPT,
        user_prompt=(
            "Look at the Duolingo Story screenshot and Accessibility Tree.\n"
            "Select the correct tag ID(s) from Valid Tags to answer the active Story question.\n"
            "Respond ONLY with the JSON object."
        ),
    )
    action_data["mode"] = "story"
    action_data["tag_map"] = tag_map
    remove_som_tags(page)
    return action_data


def extract_lesson_context(page: Page) -> Dict[str, Any]:
    """Deprecated shim: returns basic context with ARIA tree."""
    return {"aria_tree": get_challenge_aria_snapshot(page), "requires_vision": True}


def get_text_action(context: Dict[str, Any], system_prompt: Optional[str] = None) -> Dict[str, Any]:
    """Deprecated shim."""
    return {"target_tags": [], "action": "click", "reasoning": "Deprecated text-only solver."}
