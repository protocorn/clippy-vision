import hashlib
import json
import threading
import time
import uuid

try:
    from core.distil import distil, should_distil
    from core.storage import (
        delete_oversized_sessions,
        get_events_for_window,
        get_sessions_needing_refresh,
        get_unsummarized_events,
        has_recent_content_hash,
        mark_session_vision_enriched,
        record_summarizer_skip,
        store_summary,
    )
except ImportError:
    from distil import distil, should_distil
    from storage import (
        delete_oversized_sessions,
        get_events_for_window,
        get_sessions_needing_refresh,
        get_unsummarized_events,
        has_recent_content_hash,
        mark_session_vision_enriched,
        record_summarizer_skip,
        store_summary,
    )
from core.accessibility_text import is_useful_accessibility_text, strip_ui_chrome
from core.chat_model import get_chat_model
from core.llm_gateway import Priority, gateway
from core.local_embeddings import embed_text
from core.model_residency import can_load_text, ensure_text_model
from core.privacy_settings import is_clippy_window

MODEL = get_chat_model()
INTERVAL_SEC = 60  # wake cadence; session length is controlled below
MIN_EVENTS = 1  # contentful events only (typing bursts never count)
RAW_LOOKBACK_SECONDS = 7 * 24 * 60 * 60
MAX_SESSION_GROUPS_PER_TICK = 3
MAX_VISION_REFRESHES_PER_TICK = 1
MAX_EVENTS_PER_WINDOW = 25
SESSION_GAP_SECS = 600  # merge events across process UUIDs within 10 min gaps
MAX_SESSION_DURATION_SECS = 30 * 60  # hard cap so backlog cannot form multi-hour sessions
MAX_PROMPT_CHARS = 7000
PER_EVENT_SCREEN_CHARS = 1200
DEDUP_LOOKBACK_SECS = 30 * 60
# Soft-skip cooldown so a bad "not real activity" verdict can be retried.
SKIP_RETRY_SECS = 3 * 60
RETRYABLE_SKIP_REASONS = frozenset({"model skipped", "not real activity"})
# Vision-refresh hot-loop guard: timeouts must not re-queue the same session every tick.
REFRESH_FAIL_MARK_AFTER = 3
REFRESH_BACKOFF_BASE_SECS = 120
REFRESH_BACKOFF_MAX_SECS = 30 * 60
_refresh_failures: dict[str, dict] = {}  # summary_id -> {count, retry_after}
_WINDOW_TITLE_SUFFIXES = (
    " - cursor",
    " - google chrome",
    " - microsoft edge",
    " - firefox",
    " - clippy vision",
    " - visual studio code",
    " - code",
)
SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "skip": {"type": "boolean"},
        "summary": {"type": "string"},
        "active_task": {"type": "string"},
        "entities": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "skip",
        "summary",
        "active_task",
        "entities"
    ],
}
SYSTEM_PROMPT = """You summarize computer activity from content-bearing events
(pastes, clipboard copies, screen text, and window titles that name a real file, page, or project).

Reading, browsing, and research count as real activity. Documentation, wikis,
product pages, release notes, Wikipedia, GitHub issues, and similar pages
must be summarized — do not skip them.

Skip only when there is no real page or document: an idle desktop, a lock
screen, a status bar, a bookmark bar, a file dialog, or empty window chrome.

Produce a JSON object with:
- skip: true only for idle or empty chrome as above, otherwise false
- summary: 2-4 sentence plain English description of what was on screen when skip is false, otherwise ""
- active_task: the concrete task or page when skip is false, otherwise ""
- entities: specific things from the content (file names, URLs, error messages, people, ticket IDs), otherwise []

Rules:
- Use past tense. Be specific.
- When a window title names the application and a file, project, or page, mention both. A file titled report.md in a Notes workspace, open in an editor, is the editor and Notes, not only Notes.
- Never treat typing speed, word counts, revision ratios, or bare app switches as the activity itself.
- Screen text is what was visible. Code, terminals, file lists, and pages made of short lines are the activity. Describe that, not the fact that a screenshot was taken.
- Never describe an idle screen. Set skip to true instead.
Respond ONLY with valid JSON, no other text."""
RETRY_SYSTEM_PROMPT = (
    SYSTEM_PROMPT
    + "\n\nThis window already has readable page or document text. "
    "Set skip to false and summarize what was on the page."
)


class SkipWindow:
    """Span was rejected or deduped. Cover it so the queue moves on."""

    def __init__(self, window_start: float, window_end: float, reason: str):
        self.window_start = window_start
        self.window_end = window_end
        self.reason = reason


def _window_title(event: dict) -> str:
    return " ".join(str(event.get("window_title") or "").split()).strip()


def _is_clippy_event(event: dict) -> bool:
    """Clippy's own windows (Settings, timeline) are not the user's activity."""
    return is_clippy_window(str(event.get("process_name") or ""), _window_title(event))


def _title_is_informative(title: str) -> bool:
    return bool(" ".join(title.split()).strip())


def _awaiting_screen_text(event: dict) -> bool:
    """A screenshot whose text may still be on the way. Leave it in the queue briefly."""
    if str(event.get("event_type") or "") != "screenshot_analysis":
        return False
    if str(event.get("vision_ocr_text") or "").strip():
        return False
    try:
        age = time.time() - float(event.get("timestamp") or 0)
    except (TypeError, ValueError):
        return False
    return age < 10 * 60


def _should_retire_without_summary(events: list[dict]) -> bool:
    if not events or _contentful_events(events):
        return False
    if any(_awaiting_screen_text(event) for event in events):
        return False
    return True


def _model_skipped(result: dict) -> bool:
    flag = result.get("skip")
    if isinstance(flag, str):
        skipped = flag.strip().casefold() in {"true", "1", "yes"}
    else:
        skipped = bool(flag)
    if skipped:
        return True
    text = " ".join(str(result.get("summary") or "").split()).strip()
    return not text


def _is_window_title_line(line: str) -> bool:
    low = line.casefold()
    if any(low.endswith(suffix) for suffix in _WINDOW_TITLE_SUFFIXES):
        return True
    # Screenshot-tab titles like "1786722150920_processed.jpg - Notes - Editor"
    if "_processed.jpg" in low or "_processed.png" in low:
        return True
    return False


def _strip_ui_chrome(text: str, *, drop_window_titles: bool = False) -> str:
    """Summarizer prompt filter: shared a11y chrome + optional window-title lines."""
    filtered = strip_ui_chrome(text)
    if not drop_window_titles:
        return filtered
    lines = []
    for raw in filtered.splitlines():
        line = " ".join(raw.split()).strip()
        if not line:
            continue
        if _is_window_title_line(line):
            continue
        lines.append(line)
    return "\n".join(lines)


def is_useful_screen_text(text: str) -> bool:
    """True when screen text has real content, not just window-manager chrome."""
    filtered = _strip_ui_chrome(text, drop_window_titles=True)
    return is_useful_accessibility_text(filtered)


def _screen_text_fingerprint(text: str) -> str:
    normalized = " ".join(_strip_ui_chrome(text).split()).casefold()
    return hashlib.sha1(normalized.encode("utf-8", errors="ignore")).hexdigest()


def is_contentful_for_summary(event: dict) -> bool:
    """True when an event carries substance worth summarizing.

    Typing bursts / deviation stay in the DB for screenshot timing, but they must
    never enter the summarizer prompt. Bare context switches also stay out unless
    they already carry useful screen text.
    """
    et = str(event.get("event_type") or "").strip()
    if et in {"typing_burst", "deviation", "mouse_burst"}:
        return False
    if _is_clippy_event(event):
        # Capture already blacks out Clippy's windows; the event itself must not
        # reach a summary either, or Settings shows up as user activity.
        return False

    screen = event.get("vision_ocr_text") or ""
    has_screen = is_useful_screen_text(screen)
    summary = " ".join(str(event.get("summary") or "").split()).strip()

    if et in {"paste", "clipboard_change"}:
        # Need real copied/pasted text, not an empty shell.
        return len(summary) >= 24 or has_screen

    if et == "screenshot_analysis":
        return has_screen

    if et == "context_change":
        # App focus alone is noise; only keep switches that captured real screen text.
        return has_screen

    return has_screen or (len(summary) >= 40 and not summary.casefold().startswith("typed "))


def _contentful_events(events: list[dict]) -> list[dict]:
    return [event for event in events if is_contentful_for_summary(event)]


def _dedupe_repeated_events(events: list[dict]) -> list[dict]:
    """Drop a later screenshot or focus event that repeats screen text or the same summary."""
    seen_screen: set[str] = set()
    seen_summary: set[str] = set()
    kept: list[dict] = []
    for event in events:
        kind = str(event.get("event_type") or "").strip()
        screen = event.get("vision_ocr_text") or ""
        if kind in {"screenshot_analysis", "context_change"} and is_useful_screen_text(screen):
            fingerprint = _screen_text_fingerprint(screen)
            if fingerprint in seen_screen:
                continue
            seen_screen.add(fingerprint)
        summary_key = " ".join(str(event.get("summary") or "").split()).casefold()
        if kind in {"screenshot_analysis", "context_change"} and summary_key:
            if summary_key in seen_summary and not is_useful_screen_text(screen):
                continue
            seen_summary.add(summary_key)
        kept.append(event)
    return kept


def _select_events_for_prompt(events: list[dict]) -> list[dict]:
    """Keep an oldest-first contentful slice so backlog drains instead of chasing the newest tip."""
    contentful = _dedupe_repeated_events(_contentful_events(events))
    selected = (
        list(contentful[:MAX_EVENTS_PER_WINDOW])
        if len(contentful) > MAX_EVENTS_PER_WINDOW
        else list(contentful)
    )
    if len(selected) < 2:
        return selected
    start = selected[0]["timestamp"]
    clipped = [event for event in selected if event["timestamp"] - start <= MAX_SESSION_DURATION_SECS]
    return clipped if clipped else selected[:1]


def _build_prompt(events: list[dict]) -> str:
    selected = _select_events_for_prompt(events)
    lines = []
    seen_screen = set()
    budget = MAX_PROMPT_CHARS - len("Events:\n")

    for event in selected:
        line = f"{event.get('summary') or ''}"
        title = _window_title(event)
        if _title_is_informative(title):
            line = f"window: {title} | {line}"
        activity = event.get("vision_activity")
        if activity:
            line += f" | vision: {activity}"

        raw_screen = event.get("vision_ocr_text") or ""
        if is_useful_screen_text(raw_screen):
            fingerprint = _screen_text_fingerprint(raw_screen)
            if fingerprint not in seen_screen:
                seen_screen.add(fingerprint)
                captured = " ".join(_strip_ui_chrome(raw_screen).split())[:PER_EVENT_SCREEN_CHARS]
                if captured:
                    line += f" | screen text: {captured}"

        # Always keep the event summary line if it fits; drop screen text first when over budget.
        if len(line) + 1 > budget and " | screen text: " in line:
            line = line.split(" | screen text: ", 1)[0]
        if len(line) + 1 > budget:
            break
        lines.append(line)
        budget -= len(line) + 1

    return "Events:\n" + "\n".join(lines)


def _window_has_useful_screen_text(events: list[dict]) -> bool:
    return any(is_useful_screen_text(event.get("vision_ocr_text") or "") for event in events)


def _refresh_in_backoff(summary_id: str) -> bool:
    state = _refresh_failures.get(summary_id)
    if not state:
        return False
    return time.time() < float(state.get("retry_after", 0))


def _note_refresh_failure(summary_id: str, err: BaseException) -> bool:
    """Record a failed vision refresh. Returns True if caller should give up (mark enriched)."""
    prev = _refresh_failures.get(summary_id) or {"count": 0, "retry_after": 0.0}
    count = int(prev["count"]) + 1
    delay = min(REFRESH_BACKOFF_MAX_SECS, REFRESH_BACKOFF_BASE_SECS * (2 ** (count - 1)))
    _refresh_failures[summary_id] = {
        "count": count,
        "retry_after": time.time() + delay,
    }
    print(
        f"  [SUMMARIZER] Refresh failed for {summary_id[:8]} "
        f"(attempt {count}/{REFRESH_FAIL_MARK_AFTER}): {err} — "
        f"backoff {delay:.0f}s"
    )
    return count >= REFRESH_FAIL_MARK_AFTER


def _clear_refresh_failure(summary_id: str) -> None:
    _refresh_failures.pop(summary_id, None)


def _activity_fingerprint(events: list[dict]) -> str:
    """Hash of the work itself: titles, clipboard text, and useful screen text."""
    parts: list[str] = []
    for event in events:
        if not is_contentful_for_summary(event):
            continue
        title = _window_title(event)
        if _title_is_informative(title):
            parts.append("title:" + title.casefold())
        event_type = str(event.get("event_type") or "")
        if event_type in {"paste", "clipboard_change"}:
            clip = " ".join(str(event.get("summary") or "").split()).casefold()
            if clip:
                parts.append("clip:" + clip)
        screen = event.get("vision_ocr_text") or ""
        if is_useful_screen_text(screen):
            parts.append("screen:" + " ".join(_strip_ui_chrome(screen).split()).casefold())
    blob = "\n".join(parts)
    if not blob:
        return ""
    return hashlib.sha1(blob.encode("utf-8", errors="ignore")).hexdigest()


def _covered_span(events: list[dict]) -> tuple[float, float]:
    """The stretch of activity, not the single event that happened to pass the filter."""
    stamps = [float(event["timestamp"]) for event in events]
    return min(stamps), max(stamps)


def _skip_span(events: list[dict], reason: str) -> SkipWindow:
    start, end = _covered_span(events)
    return SkipWindow(start, end, reason)


def skip_retry_expires_at(reason: str, now: float | None = None) -> float | None:
    """Soft-skip expiry, or None when the skip should stay permanent."""
    if reason not in RETRYABLE_SKIP_REASONS:
        return None
    return (now if now is not None else time.time()) + SKIP_RETRY_SECS


def _parse_summary_response(content) -> dict:
    return json.loads(content) if isinstance(content, str) else content


def _request_summary(prompt: str, system: str) -> dict:
    body = gateway.chat(
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ],
        model=MODEL, format=SUMMARY_SCHEMA, think=False,
        options={"temperature": 0}, priority=Priority.BACKGROUND,
        timeout=120,
    )
    return _parse_summary_response(body["message"]["content"])


def summarize_window(events: list[dict], session_id: str) -> dict | SkipWindow | None:
    contentful = _contentful_events(events)
    if len(contentful) < MIN_EVENTS:
        return None

    fingerprint = _activity_fingerprint(contentful)
    if fingerprint and has_recent_content_hash(fingerprint, DEDUP_LOOKBACK_SECS):
        return _skip_span(events, "duplicate activity")

    prompt = _build_prompt(events)
    if prompt.strip() == "Events:" or len(prompt) < 40:
        return _skip_span(events, "not real activity")

    result = _request_summary(prompt, SYSTEM_PROMPT)
    if _model_skipped(result) and _window_has_useful_screen_text(events):
        result = _request_summary(prompt, RETRY_SYSTEM_PROMPT)
    if _model_skipped(result):
        return _skip_span(events, "model skipped")

    now = time.time()
    summary_text = result.get("summary", "")

    # Embed the summary for semantic search at query time
    embedding = None
    if summary_text:
        try:
            embedding = embed_text(summary_text)
        except Exception:
            pass  # best-effort; retrieval.py will back-fill on first query

    selected = _select_events_for_prompt(events)
    if not selected:
        return None
    window_start, window_end = _covered_span(events)
    summary = {
        "summary_id": str(uuid.uuid4()),
        "session_id": session_id,
        "created_at": now,
        "window_start": window_start,
        "window_end": window_end,
        "summary": summary_text,
        "active_task": result.get("active_task"),
        "entities": result.get("entities", []),
        "event_count": len(events),
        "embedding": embedding,
        "content_hash": fingerprint or None,
    }
    return summary

def _group_events_by_time_window(
    events: list[dict],
    gap_seconds: float = SESSION_GAP_SECS,
    max_duration_secs: float = MAX_SESSION_DURATION_SECS,
) -> list[list[dict]]:
    """Merge unsummarized events across capture/API session_ids into activity windows."""
    if not events:
        return []
    groups: list[list[dict]] = []
    current = [events[0]]
    for event in events[1:]:
        gap_ok = event["timestamp"] - current[-1]["timestamp"] <= gap_seconds
        duration_ok = event["timestamp"] - current[0]["timestamp"] <= max_duration_secs
        if gap_ok and duration_ok:
            current.append(event)
        else:
            groups.append(current)
            current = [event]
    groups.append(current)
    return groups

def _refresh_vision_enriched_sessions():
    stale = get_sessions_needing_refresh()
    if not stale:
        return

    refreshed = 0
    for s in stale:
        summary_id = s["summary_id"]
        source_session_id = s["session_id"]
        if _refresh_in_backoff(summary_id):
            continue

        events = get_events_for_window(s["window_start"], s["window_end"])
        if len(_contentful_events(events)) < MIN_EVENTS:
            mark_session_vision_enriched(summary_id)
            _clear_refresh_failure(summary_id)
            continue

        # Chrome-only / empty a11y must not keep sessions in the refresh queue forever.
        if not _window_has_useful_screen_text(events):
            mark_session_vision_enriched(summary_id)
            _clear_refresh_failure(summary_id)
            print(
                f"  [SUMMARIZER] Skipping refresh {summary_id[:8]} — "
                "no useful screen text (UI chrome only)"
            )
            continue

        if refreshed >= MAX_VISION_REFRESHES_PER_TICK:
            break

        selected = _select_events_for_prompt(events)
        print(
            f"  [SUMMARIZER] Re-summarizing session {summary_id[:8]}... "
            f"with vision data ({len(selected)}/{len(events)} events)"
        )
        try:
            summary = summarize_window(events, source_session_id)
        except Exception as e:
            if _note_refresh_failure(summary_id, e):
                mark_session_vision_enriched(summary_id)
                _clear_refresh_failure(summary_id)
                print(
                    f"  [SUMMARIZER] Giving up vision refresh for {summary_id[:8]} "
                    f"after {REFRESH_FAIL_MARK_AFTER} failures — keeping prior summary"
                )
            break  # one LLM failure per tick; leave gateway for chat / catch-up

        if isinstance(summary, SkipWindow):
            mark_session_vision_enriched(summary_id)
            _clear_refresh_failure(summary_id)
            print(f"  [SUMMARIZER] Refresh skipped — {summary.reason}")
        elif summary:
            summary["summary_id"] = summary_id  # overwrite in-place via INSERT OR REPLACE
            if should_distil():
                distil()
            store_summary(summary, vision_enriched=True, embedding=summary.pop("embedding", None))
            _clear_refresh_failure(summary_id)
            print(f"  [SUMMARIZER] Refreshed — {summary['active_task']}")
            refreshed += 1
        else:
            mark_session_vision_enriched(summary_id)
            _clear_refresh_failure(summary_id)


def summarizer_loop():
    print("[summarizer] Summarizer started")

    while True:
        tick_start = time.time()
        failed = False
        try:
            if not can_load_text():
                if ensure_text_model():
                    print("  [SUMMARIZER] text model warmed — continuing")
                else:
                    print("  [SUMMARIZER] deferring — text model unavailable (warm failed or commit pressure)")
                    time.sleep(INTERVAL_SEC)
                    continue

            events = get_unsummarized_events(time.time() - RAW_LOOKBACK_SECONDS)
            groups = _group_events_by_time_window(events)
            for group in groups:
                if _should_retire_without_summary(group):
                    record_summarizer_skip(
                        group[0]["timestamp"],
                        group[-1]["timestamp"],
                        "not real activity",
                    )
            ready = [
                group for group in groups
                if len(_contentful_events(group)) >= MIN_EVENTS
            ]
            ready.sort(key=lambda items: items[0]["timestamp"])

            for session_events in ready[:MAX_SESSION_GROUPS_PER_TICK]:
                source_session_id = session_events[0]["session_id"]
                contentful_n = len(_contentful_events(session_events))
                print(
                    f"  [SUMMARIZER] Summarizing {min(contentful_n, MAX_EVENTS_PER_WINDOW)}"
                    f"/{contentful_n} contentful events "
                    f"(window from {source_session_id[:8]}, {len(session_events)} raw)"
                )
                try:
                    summary = summarize_window(session_events, source_session_id)
                except Exception as exc:
                    # Leave the window in the queue so a failed call is retried.
                    print(f"  [SUMMARIZER] Error summarizing window: {exc}")
                    continue
                if isinstance(summary, SkipWindow):
                    expires_at = skip_retry_expires_at(summary.reason)
                    record_summarizer_skip(
                        summary.window_start,
                        summary.window_end,
                        summary.reason,
                        expires_at=expires_at,
                    )
                    retry_note = " (will retry)" if expires_at else ""
                    print(f"  [SUMMARIZER] Skipped — {summary.reason}{retry_note}")
                elif summary:
                    store_summary(summary, vision_enriched=False, embedding=summary.pop("embedding", None))
                    print(f"  [SUMMARIZER] Done — {summary['active_task']}")
                    print(f"               {summary['summary'][:120]}...")

            pending = sum(
                len(group)
                for group in groups
                if not _contentful_events(group) and not _should_retire_without_summary(group)
            )
            if pending:
                print(
                    f"  [SUMMARIZER] {pending} event(s) remain without enough "
                    f"contentful signal (need ≥{MIN_EVENTS})"
                )

            _refresh_vision_enriched_sessions()
            try:
                from core.memory_consolidation import maybe_consolidate
                maybe_consolidate()
            except Exception as exc:
                print(f"  [MEMORY] consolidation skipped: {exc}")

        except Exception as e:
            print(f"  [SUMMARIZER] Error: {e}")
            failed = True

        elapsed = time.time() - tick_start
        sleep_for = INTERVAL_SEC if failed else max(0.0, INTERVAL_SEC - elapsed)
        if elapsed > 1:
            print(f"  [SUMMARIZER] Work took {elapsed:.0f}s, sleeping {sleep_for:.0f}s until next tick")
        time.sleep(sleep_for)

def start_summarizer() -> threading.Thread:
    try:
        removed = delete_oversized_sessions(MAX_SESSION_DURATION_SECS)
        if removed:
            print(f"[summarizer] Removed {removed} oversized session(s) (>{MAX_SESSION_DURATION_SECS / 60:.0f} min)")
    except Exception as exc:
        print(f"[summarizer] Oversized-session cleanup skipped: {exc}")
    t = threading.Thread(target=summarizer_loop, daemon=True, name="summarizer")
    t.start()
    return t
