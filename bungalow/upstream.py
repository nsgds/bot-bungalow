"""Async client for OpenAI-compatible endpoints.

All upstream traffic goes through one shared ``httpx.AsyncClient`` created by
``make_client()`` and stored on ``app.state.http`` — nothing else in this
module builds a client, so tests inject an httpx transport in one place.

Endpoint rows store ``base_url`` WITHOUT the ``/v1`` suffix; this module
appends ``/v1/models`` and ``/v1/chat/completions``. When ``api_key`` is set it
is sent as ``Authorization: Bearer <key>``.
"""

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import httpx

from bungalow.config import Settings
from bungalow.log import logger

# Tokens held back from the clamp for chat-template overhead the char estimate
# cannot see.
CLAMP_MARGIN_TOKENS = 256
# Availability probes fail fast: a black-holed endpoint must not stall the
# picker or a send.
PROBE_TIMEOUT_S = 5.0
# Always applied, even when upstream_timeout_s is 0 (= no read timeout): a
# dead host must still fail fast — "no timeout" is about generation, not TCP.
CONNECT_TIMEOUT_S = 10.0
# Never send a cap below this: a degenerate clamp must still allow a reply.
CLAMP_FLOOR_TOKENS = 16
# Scrubbed upstream error bodies are hard-truncated to this many chars.
DETAIL_MAX_CHARS = 200
# Inline reasoning fallback tags (see split_reasoning / _ThinkStreamParser).
_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


class UpstreamUnreachable(Exception):
    """The endpoint could not be reached or spoken to (connect/DNS/read
    errors, timeouts, decode/redirect failures, unparseable base_url)."""


class UpstreamTimeout(UpstreamUnreachable):
    """An httpx timeout expired. Two sources: the idle gap between streamed
    chunks when ``upstream_timeout_s`` is positive (0, the default, disables
    that — Cancel is the escape), and the always-on connect timeout
    (``CONNECT_TIMEOUT_S``), which fires at any setting — a dead host fails
    fast even when generation is unbounded (audit §3). A subclass so every
    ``UpstreamUnreachable`` handler still applies; distinguished only so the
    user-facing notice can NAME the timeout instead of a generic
    "endpoint unreachable"."""


class UpstreamRejected(Exception):
    """The endpoint answered with an error status.

    ``detail`` is scrubbed before it is raised: the upstream body truncated to
    ``DETAIL_MAX_CHARS``, dropped entirely if it echoes any request message
    content (see bungalow.log — error bodies can echo the prompt).
    """

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"upstream rejected: {status} {detail}")
        self.status = status
        self.detail = detail


def make_client(
    settings: Settings,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Build the shared upstream client. ``transport=None`` means real HTTP;
    tests pass an ``httpx.MockTransport`` (see tests/fake_openai.py).

    ``upstream_timeout_s <= 0`` (the default) disables the read/write/pool
    timeouts entirely — generation has NO time bound; the visible elapsed
    timer and Cancel are the designed escape. A positive value becomes
    httpx's per-phase timeout: on a streamed response the read timeout bounds
    each gap between chunks — the optional idle-gap net. There is deliberately
    no total wall-clock bound on any path since M1.5 (always-stream).
    ``connect`` stays ``CONNECT_TIMEOUT_S`` in both cases: a dead host must
    still fail fast."""
    idle = settings.upstream_timeout_s if settings.upstream_timeout_s > 0 else None
    return httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(idle, connect=CONNECT_TIMEOUT_S),
    )


def est_prompt_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """Character-count estimate (chars // 4) — the degraded fallback used when
    no ``usage`` ground truth exists. In M0 it is the only estimator."""
    return sum(len(str(message.get("content", ""))) for message in messages) // 4


def _field(row: Mapping[str, Any], key: str, default: Any = None) -> Any:
    # Rows arrive as dicts or sqlite Rows; the latter raise IndexError, not
    # KeyError, and have no .get().
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _url(endpoint: Mapping[str, Any], path: str) -> str:
    return str(endpoint["base_url"]).rstrip("/") + path


def _headers(endpoint: Mapping[str, Any]) -> dict[str, str]:
    api_key = _field(endpoint, "api_key")
    if api_key:
        return {"Authorization": f"Bearer {api_key}"}
    return {}


def _scrubbed_detail(
    response: httpx.Response,
    messages: Sequence[Mapping[str, Any]] = (),
) -> str:
    body = response.text
    for message in messages:
        content = message.get("content")
        if not (isinstance(content, str) and content):
            continue
        # JSON error bodies echo the prompt escaped (\n, \"), not verbatim.
        if content in body or json.dumps(content)[1:-1] in body:
            body = ""
            break
    body = body[:DETAIL_MAX_CHARS].strip()
    return body or response.reason_phrase


async def list_models(
    endpoint: Mapping[str, Any],
    *,
    client: httpx.AsyncClient,
) -> list[str]:
    """Return the model ids from ``GET {base_url}/v1/models``.

    ``endpoint`` is an endpoints table row as a mapping (``base_url``,
    ``api_key``). Only ``data[*].id`` is read — the standard schema carries no
    other universal metadata, and engine extras are deliberately not sniffed.

    Raises ``UpstreamUnreachable`` on transport/protocol errors (including an
    unparseable stored ``base_url`` — a bad row must degrade, never 500) and
    ``UpstreamRejected`` on non-2xx responses. Uses ``PROBE_TIMEOUT_S``, not
    the client's generation timeout: this is the availability probe.
    """
    try:
        response = await client.get(
            _url(endpoint, "/v1/models"),
            headers=_headers(endpoint),
            timeout=httpx.Timeout(PROBE_TIMEOUT_S),
        )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise UpstreamUnreachable(str(exc)) from exc
    if response.is_error:
        raise UpstreamRejected(response.status_code, _scrubbed_detail(response))
    try:
        data = response.json()["data"]
        return [str(item["id"]) for item in data]
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamRejected(response.status_code, "malformed models response") from exc


def _output_cap(
    model_settings: Mapping[str, Any],
    messages: Sequence[Mapping[str, Any]],
    long_response: bool = False,
) -> int:
    active = "extended_max_output_tokens" if long_response else "max_output_tokens"
    cap = min(
        int(model_settings[active]),
        int(model_settings["context_length"]) - est_prompt_tokens(messages) - CLAMP_MARGIN_TOKENS,
    )
    return max(cap, CLAMP_FLOOR_TOKENS)


def resolve_fragments(
    endpoint: Mapping[str, Any],
    model_settings: Mapping[str, Any],
    reasoning_enabled: bool,
) -> dict[str, Any]:
    """Resolve the reasoning request-body fragment for one toggle state.

    Reads ``reasoning_on_json`` when ``reasoning_enabled`` else
    ``reasoning_off_json``: ``json.loads`` of the ``model_settings`` value when
    it is not NULL, otherwise the ``endpoint`` value — NULL on the override is
    the ONLY inherit signal ('' does not inherit; it is invalid JSON). Both are
    table rows as mappings; the endpoint columns default to ``'{}'`` (inert).

    A value that fails to parse, or parses to a non-object (array/string/...),
    yields ``{}`` plus ONE metadata-only warning on ``bungalow.log.logger``
    naming the source (endpoint or model_settings id + column) — never the
    fragment text, and never an exception: bad admin config must not break
    sends.
    """
    column = "reasoning_on_json" if reasoning_enabled else "reasoning_off_json"
    override = _field(model_settings, column)
    if override is not None:
        source, source_id, raw = "model_settings", _field(model_settings, "id"), override
    else:
        source, source_id, raw = "endpoint", _field(endpoint, "id"), _field(endpoint, column)
    if raw is None:
        return {}
    try:
        parsed: Any = json.loads(raw)
    except (TypeError, ValueError):
        parsed = None
    if not isinstance(parsed, dict):
        logger.warning(
            "ignoring invalid reasoning fragment: source=%s id=%s column=%s",
            source,
            source_id,
            column,
        )
        return {}
    return parsed


def split_reasoning(content: str) -> tuple[str, str | None]:
    """Extract a LEADING ``<think>...</think>`` block.

    Returns ``(content, reasoning)``:

    - ``content`` starting with ``<think>`` (leading whitespace tolerated):
      ``reasoning`` is the text up to the FIRST ``</think>``, surrounding
      whitespace stripped; the returned ``content`` is what follows the close
      tag, leading whitespace stripped.
    - Unclosed ``<think>`` (no ``</think>`` anywhere after it): everything
      after the tag is reasoning, returned ``content`` is ``""``.
    - No leading tag: ``(content, None)`` — a ``<think>`` later in the text is
      NOT reasoning and stays in place, untouched.
    - A block that strips to empty yields ``reasoning=None``.
    """
    lead = content.lstrip()
    if not lead.startswith(_THINK_OPEN):
        return content, None
    inner = lead[len(_THINK_OPEN) :]
    idx = inner.find(_THINK_CLOSE)
    if idx == -1:
        return "", inner.strip() or None
    reasoning = inner[:idx].strip()
    return inner[idx + len(_THINK_CLOSE) :].lstrip(), reasoning or None


def _request_body(
    endpoint: Mapping[str, Any],
    model_settings: Mapping[str, Any],
    messages: Sequence[Mapping[str, Any]],
    *,
    stream: bool,
    reasoning_enabled: bool,
    long_response: bool,
) -> dict[str, Any]:
    # The OFF fragment is merged too (some engines need an explicit disable);
    # fragment keys win over everything, the cap param included. Never
    # stream_options: usage capture is M4.
    cap_param = _field(endpoint, "output_cap_param") or "max_tokens"
    body: dict[str, Any] = {
        "model": model_settings["model"],
        "messages": list(messages),
        "stream": stream,
        cap_param: _output_cap(model_settings, messages, long_response),
    }
    body.update(resolve_fragments(endpoint, model_settings, reasoning_enabled))
    return body


def _parse_reasoning(message: Mapping[str, Any]) -> tuple[str, str | None]:
    # Both field names checked (engines disagree), first non-empty wins;
    # inline <think> is the fallback only when neither field carried anything.
    content = message.get("content") or ""
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    if reasoning:
        return content, str(reasoning).strip() or None
    return split_reasoning(content)


async def chat_completion(
    endpoint: Mapping[str, Any],
    model_settings: Mapping[str, Any],
    messages: Sequence[Mapping[str, Any]],
    *,
    client: httpx.AsyncClient,
    reasoning_enabled: bool = False,
    long_response: bool = False,
) -> dict[str, Any]:
    """Non-streaming ``POST {base_url}/v1/chat/completions``.

    PROBE/TOOL-ONLY since M1.5: sends always stream
    (``chat_completion_stream`` — the always-stream decision), so no route
    calls this for a user message. Kept working for the M3 admin verification
    probe ("Test model" step 2: minimal completion via the configured cap
    param) and any future tool-ish one-shot call.

    ``endpoint`` and ``model_settings`` are their table rows as mappings.
    Sends ``model=model_settings['model']``, ``messages``, ``stream=False``,
    and ALWAYS an explicit output cap — never relying on engine defaults —
    under the parameter named by ``endpoint['output_cap_param']``, with value::

        min(active_cap,
            model_settings['context_length'] - est_prompt_tokens(messages)
                - CLAMP_MARGIN_TOKENS)

    floored at ``CLAMP_FLOOR_TOKENS``, where ``active_cap`` is
    ``extended_max_output_tokens`` when ``long_response`` else
    ``max_output_tokens``.

    ``resolve_fragments(endpoint, model_settings, reasoning_enabled)`` is
    shallow-merged into the request body — fragment keys win, including over
    the cap param; the OFF fragment is merged too (some engines need an
    explicit disable). Never sends ``stream_options`` (usage capture is M4).

    Reasoning is post-parsed from ``choices[0].message.reasoning_content`` OR
    ``.reasoning`` (first non-empty wins, in that order), falling back to an
    inline leading ``<think>`` block in content via ``split_reasoning`` —
    regardless of ``reasoning_enabled``: responses carry reasoning wherever
    they like.

    Returns ``{"content": str, "reasoning": str | None, "finish_reason":
    str}`` — content with any inline think block already removed.

    No wall-clock bound (removed in M1.5 with always-stream): only the shared
    client's timeouts apply — the connect timeout, plus per-read timeouts
    when ``upstream_timeout_s`` is positive. A byte-trickling body can
    therefore run long; acceptable for a probe an admin is watching, which is
    exactly why routes must not use this for sends.

    Raises ``UpstreamUnreachable`` on transport/protocol errors and
    unparseable base_urls — ``UpstreamTimeout`` (a subclass) on httpx
    timeouts — and ``UpstreamRejected(status, scrubbed_detail)`` on non-2xx
    responses.
    """
    body = _request_body(
        endpoint,
        model_settings,
        messages,
        stream=False,
        reasoning_enabled=reasoning_enabled,
        long_response=long_response,
    )
    try:
        response = await client.post(
            _url(endpoint, "/v1/chat/completions"),
            json=body,
            headers=_headers(endpoint),
        )
    except httpx.TimeoutException as exc:
        raise UpstreamTimeout(str(exc)) from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise UpstreamUnreachable(str(exc)) from exc
    if response.is_error:
        raise UpstreamRejected(response.status_code, _scrubbed_detail(response, messages))
    try:
        choice = response.json()["choices"][0]
        content, reasoning = _parse_reasoning(choice["message"])
        return {
            "content": content,
            "reasoning": reasoning,
            "finish_reason": choice.get("finish_reason") or "stop",
        }
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise UpstreamRejected(response.status_code, "malformed completion response") from exc


def _partial_tag_suffix(text: str, tag: str) -> int:
    """Length of the longest suffix of ``text`` that is a proper prefix of
    ``tag`` — the piece that must be held back, not emitted, because the next
    delta could complete the tag."""
    for length in range(min(len(text), len(tag) - 1), 0, -1):
        if text.endswith(tag[:length]):
            return length
    return 0


class _ThinkStreamParser:
    """Streaming counterpart of ``split_reasoning``: splits a content-delta
    sequence into ``("reasoning"|"content", text)`` pieces. A partial
    ``<think>``/``</think>`` tag is never emitted — it is held until it
    resolves or ``finish()`` settles it (an unresolved open-tag prefix was
    never a tag, so it is content; text after an unclosed ``<think>`` is
    reasoning)."""

    def __init__(self) -> None:
        self._state = "deciding"  # deciding | think | content
        self._buffer = ""
        self._lstrip_content = False  # drop whitespace between </think> and content

    def feed(self, text: str) -> list[tuple[str, str]]:
        self._buffer += text
        return self._drain(final=False)

    def finish(self) -> list[tuple[str, str]]:
        return self._drain(final=True)

    def _drain(self, final: bool) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        while True:
            if self._state == "deciding":
                lead = self._buffer.lstrip()
                if lead.startswith(_THINK_OPEN):
                    # Whitespace before the tag and the tag itself are dropped,
                    # exactly as split_reasoning does.
                    self._buffer = lead[len(_THINK_OPEN) :]
                    self._state = "think"
                    continue
                if not final and _THINK_OPEN.startswith(lead):
                    return out  # could still become the open tag — hold
                self._state = "content"  # no leading tag: buffer is content as-is
                continue
            if self._state == "think":
                idx = self._buffer.find(_THINK_CLOSE)
                if idx != -1:
                    if self._buffer[:idx]:
                        out.append(("reasoning", self._buffer[:idx]))
                    self._buffer = self._buffer[idx + len(_THINK_CLOSE) :]
                    self._state = "content"
                    self._lstrip_content = True
                    continue
                if final:  # unclosed block: everything after <think> is reasoning
                    if self._buffer:
                        out.append(("reasoning", self._buffer))
                        self._buffer = ""
                    return out
                held = _partial_tag_suffix(self._buffer, _THINK_CLOSE)
                emit = self._buffer[: len(self._buffer) - held]
                if emit:
                    out.append(("reasoning", emit))
                    self._buffer = self._buffer[len(emit) :]
                return out
            if self._lstrip_content:
                self._buffer = self._buffer.lstrip()
                if self._buffer:
                    self._lstrip_content = False
            if self._buffer:
                out.append(("content", self._buffer))
                self._buffer = ""
            return out


async def chat_completion_stream(
    endpoint: Mapping[str, Any],
    model_settings: Mapping[str, Any],
    messages: Sequence[Mapping[str, Any]],
    *,
    client: httpx.AsyncClient,
    reasoning_enabled: bool,
    long_response: bool,
) -> AsyncIterator[dict[str, Any]]:
    """Streaming ``POST {base_url}/v1/chat/completions`` with ``stream:
    true``, relayed as OUR event vocabulary.

    An async generator — call sites use ``async for event in
    chat_completion_stream(...)``. Yields, in upstream order::

        {"type": "reasoning", "text": str}   # reasoning delta
        {"type": "content",   "text": str}   # content delta

    terminating with exactly one::

        {"type": "done", "content": str, "reasoning": str | None,
         "finish_reason": str}

    where ``content``/``reasoning`` are the full assembled texts (reasoning
    None when none arrived) — the caller persists from "done", never by
    re-concatenating deltas.

    Request body: as ``chat_completion`` (explicit clamped cap under
    ``output_cap_param``, extended cap when ``long_response``,
    ``resolve_fragments`` shallow-merged with fragment keys winning) plus
    ``stream: true``. Does NOT send ``stream_options`` (usage capture is M4).

    Response parsing: SSE ``data: ...`` lines until ``data: [DONE]`` (other
    lines and empty deltas ignored); per chunk reads
    ``choices[0].delta.reasoning_content`` OR ``.reasoning`` (→ "reasoning"
    events) OR ``.delta.content`` (→ "content" events). An inline leading
    ``<think>`` block in the content stream is buffer-parsed into "reasoning"
    events per the ``split_reasoning`` rules: a partial tag (e.g. ``"<thi"``)
    is NEVER emitted as content — hold it until the tag resolves or the
    stream ends.

    Errors: ``UpstreamUnreachable``/``UpstreamRejected`` (same mapping and
    detail scrubbing as ``chat_completion``) are raised BEFORE the first
    yield — surfacing at the first ``__anext__`` — when the request itself
    fails. An endpoint that cannot stream fails LOUDLY (PLAN non-goal):
    ``UpstreamRejected`` on a success response whose Content-Type is not
    ``text/event-stream`` (a shim ignoring ``stream: true``), or one whose
    body ends having carried zero ``data:`` lines — a real stream always has
    at least the role/finish/``[DONE]`` frames, so a genuinely empty
    completion never trips this. A mid-stream transport error (disconnect,
    idle timeout) raises
    ``UpstreamUnreachable`` in place of further events — ``UpstreamTimeout``
    when the idle gap between chunks expired. Never yields "done" after an
    error. The optional idle-gap watchdog is the shared ``client``'s httpx
    read timeout (a POSITIVE ``settings.upstream_timeout_s`` via
    ``make_client``; 0, the default, means none — the elapsed timer and
    Cancel are the timeout): on a streamed response it bounds each gap
    between reads. Deliberately never a total bound — that would kill long
    legitimate generations.
    """
    body = _request_body(
        endpoint,
        model_settings,
        messages,
        stream=True,
        reasoning_enabled=reasoning_enabled,
        long_response=long_response,
    )
    reasoning_parts: list[str] = []
    content_parts: list[str] = []
    finish_reason: str | None = None
    parser = _ThinkStreamParser()

    def collect(pieces: list[tuple[str, str]]) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for kind, text in pieces:
            (reasoning_parts if kind == "reasoning" else content_parts).append(text)
            events.append({"type": kind, "text": text})
        return events

    try:
        async with client.stream(
            "POST",
            _url(endpoint, "/v1/chat/completions"),
            json=body,
            headers=_headers(endpoint),
        ) as response:
            if response.is_error:
                await response.aread()  # streamed body must be read before .text
                raise UpstreamRejected(response.status_code, _scrubbed_detail(response, messages))
            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type != "text/event-stream":
                # PLAN non-goal: an endpoint that ignores stream:true and
                # answers a buffered JSON completion must fail LOUDLY — its
                # zero data: lines would otherwise relay as a clean, EMPTY
                # "done" the caller persists as success. Raised pre-yield, so
                # it surfaces at the first __anext__ like every request error.
                raise UpstreamRejected(
                    response.status_code,
                    "endpoint did not stream (non-SSE response to stream:true)",
                )
            saw_data = False
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                saw_data = True
                payload = line[len("data:") :].strip()
                if payload == "[DONE]":
                    break
                try:
                    choice = json.loads(payload)["choices"][0]
                    delta = choice.get("delta") or {}
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
                    reasoning_delta = delta.get("reasoning_content") or delta.get("reasoning")
                    content_delta = delta.get("content")
                except (KeyError, IndexError, TypeError, ValueError, AttributeError):
                    continue  # vendor extras / malformed chunks never kill a live stream
                if reasoning_delta:
                    for event in collect([("reasoning", str(reasoning_delta))]):
                        yield event
                if content_delta:
                    for event in collect(parser.feed(str(content_delta))):
                        yield event
            if not saw_data:
                # SSE headers over a frameless body is the same shim with a
                # better costume: a real stream always carries at least one
                # data: line (role chunk, finish chunk, or [DONE]).
                raise UpstreamRejected(
                    response.status_code,
                    "endpoint did not stream (no SSE data frames)",
                )
    except httpx.TimeoutException as exc:
        raise UpstreamTimeout(str(exc)) from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise UpstreamUnreachable(str(exc)) from exc
    for event in collect(parser.finish()):
        yield event
    yield {
        "type": "done",
        "content": "".join(content_parts),
        "reasoning": "".join(reasoning_parts).strip() or None,
        "finish_reason": finish_reason or "stop",
    }
