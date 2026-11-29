"""
utils/gemini_client.py — Shared LLM wrapper.
All AI services use these functions — never call the SDK directly elsewhere.

- Uses the *async* google-genai API so concurrent runs really run concurrently
  (the old sync call blocked the event loop and serialised every request).
- A process-wide semaphore bounds simultaneous requests.
- 429 / 5xx responses are retried with exponential backoff + jitter, then an
  optional fallback model is tried once.
- JSON calls use Gemini's native JSON mode, with a tolerant parser as backup.
- MOCK_LLM=1 swaps in a deterministic offline model (see mock_llm.py).
"""

import asyncio
import json
import random
import re
import time
from collections import deque

from fastapi import HTTPException

from app.config import settings

MODEL = settings.GEMINI_MODEL

_client = None
_semaphore: asyncio.Semaphore | None = None

# Usage counters — exposed on /health so you can see what a run cost.
stats = {"requests": 0, "retries": 0, "failures": 0, "mock": settings.MOCK_LLM}

RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# How long to admit a request wait when Google's RetryInfo asks for more.
MAX_SINGLE_PACE_WAIT_S = 60.0


class SlidingWindowLimiter:
    """Allow at most `limit` admits in any rolling `window_s`-second window.

    Reserves a real send instant for each request, first come first served.
    Reservations are kept in time order, so a new one goes no earlier than the
    last one already made, and no earlier than one full window after the
    reservation `limit` places before it. That keeps every rolling window at
    `limit` sends or fewer, even when many callers are queued at once (each
    waiter gets its own slot instead of all being released together).
    `limit <= 0` disables pacing entirely.
    """

    def __init__(self, limit: int, window_s: float = 60.0):
        self.limit = limit
        self.window_s = window_s
        self._deadlines: deque[float] = deque()   # reserved send instants (monotonic), sorted
        self._lock = asyncio.Lock()

    def _next_wait(self, now: float) -> float:
        """Reserve the earliest allowed send instant and return how long to wait for it."""
        if self.limit <= 0:
            return 0.0
        # Sends that left the window no longer count.
        while self._deadlines and self._deadlines[0] <= now - self.window_s:
            self._deadlines.popleft()
        due = now
        if self._deadlines:
            # Never jump ahead of someone already waiting.
            due = max(due, self._deadlines[-1])
        if len(self._deadlines) >= self.limit:
            # The send `limit` places back must be a full window older than this one.
            due = max(due, self._deadlines[-self.limit] + self.window_s)
        self._deadlines.append(due)
        return due - now

    async def acquire(self) -> None:
        if self.limit <= 0:
            return
        async with self._lock:
            wait = self._next_wait(time.monotonic())
        if wait > 0:
            await asyncio.sleep(wait)


def _retry_after(exc: Exception) -> float | None:
    """Pull the server's suggested retry delay for a 429, if it sent one.

    Gemini sets a ``Retry-After`` header and / or embeds ``retry in 7.9s`` in
    the error text. Using it beats guessing an exponential backoff, because the
    server knows exactly when its quota frees up.
    """
    resp = getattr(exc, "response", None)
    if resp is not None:
        headers = getattr(resp, "headers", None) or {}
        raw = headers.get("Retry-After")
        if raw is not None:
            try:
                return min(MAX_SINGLE_PACE_WAIT_S, float(raw))
            except (TypeError, ValueError):
                pass
    text = f"{getattr(exc, 'message', '')} {exc}"
    match = re.search(r"retry\s+(?:in\s+|delay\s*[:=]\s*)?(\d+(?:\.\d+)?)\s*s", text, re.IGNORECASE)
    if match:
        return min(MAX_SINGLE_PACE_WAIT_S, float(match.group(1)))
    return None


# Process-wide pace for the configured model rate. Rebuilt lazily so config
# changes (tests) take effect without a reload.
_pace = None
_pace_lock = asyncio.Lock()


async def _get_pace() -> SlidingWindowLimiter:
    global _pace
    limit = settings.LLM_MAX_REQUESTS_PER_MINUTE
    if _pace is None or _pace.limit != limit:
        async with _pace_lock:
            if _pace is None or _pace.limit != limit:
                _pace = SlidingWindowLimiter(limit)
    return _pace


# Timestamps of recent 429s, so the UI can warn that results may contain errored runs.
_rate_limit_events: list[float] = []


def _record_rate_limit() -> None:
    import time
    now = time.time()
    _rate_limit_events.append(now)
    # keep the list short
    while _rate_limit_events and _rate_limit_events[0] < now - 3600:
        _rate_limit_events.pop(0)


def recent_rate_limits(window_s: int = 900) -> int:
    """How many 429 responses were seen in the last `window_s` seconds."""
    import time
    cutoff = time.time() - window_s
    return sum(1 for t in _rate_limit_events if t >= cutoff)


def _get_client():
    global _client
    if _client is None:
        from google import genai
        _client = genai.Client(api_key=settings.GEMINI_API_KEY)
    return _client


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(max(1, settings.LLM_MAX_CONCURRENCY))
    return _semaphore


def _status_code(exc: Exception) -> int | None:
    for attr in ("code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    return None


async def _call_model(model: str, prompt: str, json_mode: bool, temperature: float | None) -> str:
    from google.genai import types

    config_kwargs: dict = {}
    if json_mode:
        config_kwargs["response_mime_type"] = "application/json"
    if temperature is not None:
        config_kwargs["temperature"] = temperature
    config = types.GenerateContentConfig(**config_kwargs) if config_kwargs else None

    response = await _get_client().aio.models.generate_content(
        model=model,
        contents=prompt,
        config=config,
    )
    return (response.text or "").strip()


async def _generate(prompt: str, json_mode: bool = False, temperature: float | None = None) -> str:
    if settings.MOCK_LLM:
        from app.utils.mock_llm import mock_generate, should_fail
        stats["requests"] += 1
        if should_fail(settings.MOCK_LLM_ERROR_RATE):
            stats["failures"] += 1
            _record_rate_limit()
            raise HTTPException(status_code=429, detail="AI rate limit exceeded after retries (simulated by MOCK_LLM_ERROR_RATE).")
        return mock_generate(prompt, json_mode)

    models = [MODEL]
    if settings.GEMINI_FALLBACK_MODEL and settings.GEMINI_FALLBACK_MODEL != MODEL:
        models.append(settings.GEMINI_FALLBACK_MODEL)

    last_exc: Exception | None = None
    async with _get_semaphore():
        for model in models:
            for attempt in range(settings.LLM_MAX_RETRIES + 1):
                try:
                    # Every request Google sees counts against its per-minute quota,
                    # retries and fallback-model attempts included, so each one is paced.
                    await (await _get_pace()).acquire()
                    stats["requests"] += 1
                    return await _call_model(model, prompt, json_mode, temperature)
                except Exception as exc:  # SDK raises ClientError / ServerError / network errors
                    last_exc = exc
                    code = _status_code(exc)
                    if code == 429:
                        _record_rate_limit()
                    retryable = code in RETRYABLE_STATUS or code is None
                    if not retryable or attempt == settings.LLM_MAX_RETRIES:
                        break
                    stats["retries"] += 1
                    # Honour the server's own retry delay when it sent one
                    # (Google's 429s carry "retry in Xs"), otherwise exponential
                    # backoff + jitter.
                    backoff = (2 ** attempt) + random.uniform(0, 1)
                    delay = min(MAX_SINGLE_PACE_WAIT_S, max(backoff, _retry_after(exc) or 0.0))
                    await asyncio.sleep(delay)

    stats["failures"] += 1
    code = _status_code(last_exc) if last_exc else None
    if code == 429:
        raise HTTPException(status_code=429, detail="AI rate limit exceeded after retries. Wait ~30s and try again.")
    raise HTTPException(status_code=502, detail=f"AI API error: {last_exc}")


async def generate_text(prompt: str, temperature: float | None = None) -> str:
    """Send a plain text prompt and return the response string."""
    return await _generate(prompt, json_mode=False, temperature=temperature)


def parse_json_loose(raw: str) -> dict | list:
    """Parse JSON that may be wrapped in markdown fences or surrounded by prose."""
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        decoder = json.JSONDecoder()
        for i, ch in enumerate(raw):
            if ch in "[{":
                try:
                    value, _ = decoder.raw_decode(raw[i:])
                    return value
                except json.JSONDecodeError:
                    continue
        raise ValueError(f"LLM returned invalid JSON: {e}\nRaw output:\n{raw[:500]}")


async def generate_json(prompt: str) -> dict | list:
    """Send a prompt that expects JSON output and return the parsed value."""
    full_prompt = f"{prompt}\n\nRespond ONLY with valid JSON. No markdown, no explanation."
    raw = await _generate(full_prompt, json_mode=True)
    return parse_json_loose(raw)
