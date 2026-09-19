"""Async client for OpenAI-compatible endpoints.

All upstream traffic goes through one shared ``httpx.AsyncClient`` created by
``make_client()`` and stored on ``app.state.http`` — nothing else in this
module builds a client, so tests inject an httpx transport in one place.

Endpoint rows store ``base_url`` WITHOUT the ``/v1`` suffix; this module
appends ``/v1/models`` and ``/v1/chat/completions``. When ``api_key`` is set it
is sent as ``Authorization: Bearer <key>``.
"""

import json
import re
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

import httpx

from bungalow import reasoning
from bungalow.attachments import IMAGE_TOKEN_ESTIMATE
from bungalow.config import Settings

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
    fast even when generation is unbounded. A subclass so every
    ``UpstreamUnreachable`` handler still applies; distinguished so the
    user-facing notice can NAME the timeout instead of a generic
    "endpoint unreachable".

    ``connect`` splits the two by what they prove: True for an
    ``httpx.ConnectTimeout`` — the host never answered, a definitive
    unreachability — and False for a read/write/pool timeout — the host was
    reached and went quiet, which says nothing about whether the model is
    up (a long prefill looks exactly like this). Availability flips on the
    first, not the second.
    """

    def __init__(self, message: str, *, connect: bool = False) -> None:
        super().__init__(message)
        self.connect = connect


class UpstreamRejected(Exception):
    """The endpoint answered with an error status.

    ``detail`` is scrubbed before it is raised: the upstream body truncated to
    ``DETAIL_MAX_CHARS``, dropped entirely if it echoes any request message
    content (see bungalow.log — error bodies can echo the prompt), falling
    back to the status's reason phrase under the same truncation.

    ``code`` is the body's ``error.code`` when the body is a JSON object
    of the shape ``{"error": {"code": <token>}}`` (a gateway's machine-readable
    reason, e.g. ``model_not_running`` / ``upstream_timeout`` /
    ``upstream_error``), else None. Accepted only as a short identifier
    token — see ``_error_code`` — so it cannot carry body text.
    """

    def __init__(self, status: int, detail: str, code: str | None = None) -> None:
        super().__init__(f"upstream rejected: {status} {detail}")
        self.status = status
        self.detail = detail
        self.code = code


# What ``UpstreamRejected.code`` may look like: an identifier token, bounded.
# A gateway's reason codes are snake_case words; anything else in that slot
# is treated as absent rather than relayed.
_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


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
    each gap between chunks — the optional idle-gap net. This client applies
    no total wall-clock bound (a send streams for as long as the model
    generates; Cancel is the escape); the admin-side callers that need one —
    the wizard, the context probe — impose it themselves with
    ``asyncio.wait_for``. ``connect`` stays ``CONNECT_TIMEOUT_S`` in both
    cases: a dead host must still fail fast."""
    idle = settings.upstream_timeout_s if settings.upstream_timeout_s > 0 else None
    return httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(idle, connect=CONNECT_TIMEOUT_S),
    )


def _text_fragments(content: Any) -> Iterator[str]:
    """The text a message's content carries: the string itself, or the
    ``text`` parts of an M2 content-parts list (image parts carry none)."""
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, Mapping) and part.get("type") == "text":
                yield str(part.get("text") or "")
            elif isinstance(part, str):
                yield part  # the _scrub_shape form: fragments already extracted
    elif content is not None:
        yield str(content)


def _image_parts(content: Any) -> int:
    if not isinstance(content, list):
        return 0
    return sum(
        1 for part in content if isinstance(part, Mapping) and part.get("type") == "image_url"
    )


def est_prompt_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """Character-count estimate (chars // 4) — the degraded fallback used when
    no ``usage`` ground truth exists; until M4's usage capture it is the only
    estimator. M2 content-parts lists sum their text parts (a data URL is not
    text and is not counted) and charge ``IMAGE_TOKEN_ESTIMATE`` per image
    part — rough, there to keep the clamp from treating an image as free.
    A replayed ``reasoning_content`` (rows with ``resend_reasoning``)
    counts like text — traces are often longer than answers."""
    chars = images = 0
    for message in messages:
        content = message.get("content", "")
        chars += sum(len(text) for text in _text_fragments(content))
        chars += len(message.get("reasoning_content") or "")
        images += _image_parts(content)
    return chars // 4 + images * IMAGE_TOKEN_ESTIMATE


def prompt_size(messages: Sequence[Mapping[str, Any]], measured: int | None) -> int:
    """The payload's token count as the gate and the clamp reckon it:
    ``measured`` — the engine's ``prompt_tokens`` for the request that
    produced the latest assistant reply, i.e. the exact count of everything
    BEFORE that reply — plus ``est_prompt_tokens`` of the reply itself and
    whatever follows it (the new turn, its attachments). Without a
    measurement (no reply yet, a pre-M4 row, usage never arrived, or a
    compaction since — the caller passes None) it is the estimate of the
    whole payload. Never below the whole-payload estimate either way: the
    measurement describes the prefix AS IT WAS SENT, and an admin turning on
    ``resend_reasoning`` or ``vision`` after that reply makes the same
    prefix carry traces or image data the count never saw (the estimate
    does see them). The meter (``_context_out``)
    reckons the same way, so the number the user sees is the number the gate
    refuses on; before M5.2 the gate estimated the WHOLE payload by ``chars
    // 4`` with no per-message template overhead, and on a 260-message
    conversation the drift ate the clamp margin many times over."""
    whole = est_prompt_tokens(messages)
    if measured is None:
        return whole
    latest = next(
        (i for i in range(len(messages) - 1, -1, -1) if messages[i].get("role") == "assistant"),
        None,
    )
    if latest is None:
        return whole
    return max(measured + est_prompt_tokens(messages[latest:]), whole)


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


class _BodyStream:
    """The request body as chunks (M8.10): everything but ``messages`` in one
    head, then each message as its own JSON, then the close. ``httpx`` gets
    an explicit Content-Length (summed from a first pass over the same
    chunks, each freed as it goes), so the wire carries an ordinary body,
    never chunked transfer — and the process never holds the whole
    serialised request: ``json=`` would have built it twice, as ``str`` and
    as ``bytes``, each a third larger than the images it carries, and kept
    the bytes alive for the response's life. The messages are dropped once
    the last chunk has gone out."""

    def __init__(self, body: Mapping[str, Any]) -> None:
        rest = {key: value for key, value in body.items() if key != "messages"}
        self._head = (json.dumps(rest)[:-1] + ', "messages": [').encode()
        self._messages: Sequence[Mapping[str, Any]] | None = list(body["messages"])
        self.length = sum(len(chunk) for chunk in self._chunks())

    def _chunks(self) -> Iterator[bytes]:
        yield self._head
        for index, message in enumerate(self._messages or ()):
            if index:
                yield b", "
            content = message.get("content")
            if not isinstance(content, list):
                yield json.dumps(message).encode()
                continue
            # A multipart message goes out part by part: a turn with eight
            # images would otherwise be serialised whole, twice its size at
            # the moment of encoding, on top of the history that holds it.
            rest = {key: value for key, value in message.items() if key != "content"}
            yield (json.dumps(rest)[:-1] + ', "content": [').encode()
            for part_index, part in enumerate(content):
                yield (", " if part_index else "").encode() + json.dumps(part).encode()
            yield b"]}"
        yield b"]}"

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks():
            yield chunk
        self._messages = None

    def headers(self, endpoint: Mapping[str, Any]) -> dict[str, str]:
        return {
            **_headers(endpoint),
            "Content-Type": "application/json",
            "Content-Length": str(self.length),
        }


def _scrub_shape(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """What ``_scrubbed_detail`` needs of the messages — their text and any
    replayed trace, never an image part — so the caller can drop the real
    messages (and every data URL in them) the moment the body is sent
    (M8.10) and still scrub an error body afterwards."""
    return [
        {
            "content": list(_text_fragments(message.get("content"))),
            "reasoning_content": message.get("reasoning_content"),
        }
        for message in messages
    ]


def _scrubbed_detail(
    response: httpx.Response,
    messages: Sequence[Mapping[str, Any]] = (),
    endpoint: Mapping[str, Any] | None = None,
) -> str:
    body = response.text
    # Every text fragment counts — M2 content-parts and a replayed trace
    # included — and so does the endpoint's api_key: some proxies echo the
    # Authorization header in a 401 body, and since M3 the admin wizard
    # relays this line to an admin's browser. JSON error bodies echo text
    # escaped (\n, \"), not verbatim.
    secrets = [
        fragment
        for message in messages
        for fragment in _text_fragments(message.get("content"))
        if fragment
    ]
    secrets.extend(
        str(trace) for message in messages if (trace := message.get("reasoning_content"))
    )
    api_key = _field(endpoint, "api_key") if endpoint is not None else None
    if api_key:
        secrets.append(str(api_key))
    if any(secret in body or json.dumps(secret)[1:-1] in body for secret in secrets):
        body = ""
    body = body[:DETAIL_MAX_CHARS].strip()
    # The fallback is truncated too: h11 accepts a reason phrase of kilobytes,
    # and callers that parse this line (the context probe's engine hint) are
    # promised at most DETAIL_MAX_CHARS.
    return body or response.reason_phrase[:DETAIL_MAX_CHARS]


def _error_code(response: httpx.Response) -> str | None:
    """``error.code`` of a JSON error body (``{"error": {"code": ...}}``),
    when it is a string matching ``_ERROR_CODE_RE``; None for any other
    body, shape or type. Reads ``response.text``, so a streamed response
    must have been read first."""
    try:
        code = json.loads(response.text)["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return None
    if isinstance(code, str) and _ERROR_CODE_RE.match(code):
        return code
    return None


def _rejected(
    response: httpx.Response,
    messages: Sequence[Mapping[str, Any]] = (),
    endpoint: Mapping[str, Any] | None = None,
) -> UpstreamRejected:
    return UpstreamRejected(
        response.status_code, _scrubbed_detail(response, messages, endpoint), _error_code(response)
    )


def _prompt_tokens(payload: Any) -> int | None:
    """``usage.prompt_tokens`` of a completion body or a usage-bearing
    chunk, as a STORABLE int — anything else is None: the endpoint's JSON is
    its own, and a wrong count would drive the meter with garbage. Rejected:
    an absent key, a string, a bool, a float; a negative count (it would run
    the meter backwards); and one outside SQLite's INTEGER range — JSON has
    no integer ceiling, so a bignum passes ``isinstance`` and then aborts the
    assistant row's INSERT, which happens past the persistence barrier and
    would cost the user a reply they watched arrive. One guard at the trust
    boundary covers the streamed and buffered paths alike."""
    try:
        value = payload["usage"]["prompt_tokens"]
    except (KeyError, TypeError, IndexError):
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not 0 <= value < 2**63:
        return None
    return value


async def list_models(
    endpoint: Mapping[str, Any],
    *,
    client: httpx.AsyncClient,
) -> list[str]:
    """Return the model ids from ``GET {base_url}/v1/models``.

    ``endpoint`` is an endpoints table row as a mapping (``base_url``,
    ``api_key``). Only ``data[*].id`` is read — the standard schema carries no
    other universal metadata, and engine extras are deliberately not sniffed.

    Raises ``UpstreamUnreachable`` on transport/protocol errors that PROVE
    the endpoint is not there — a connect error or connect timeout, a DNS
    failure, an unparseable stored ``base_url`` (a bad row must degrade,
    never 500) — and ``UpstreamRejected`` on non-2xx responses. M4: a
    read/write/pool timeout on the probe is ``UpstreamTimeout(connect=False)``
    instead — the host answered the TCP handshake and then took longer than
    ``PROBE_TIMEOUT_S`` to list, which a busy engine does; callers treat that
    as inconclusive, not as absence (before M4 it collapsed into
    ``UpstreamUnreachable`` and a slow listing hid healthy models). Uses
    ``PROBE_TIMEOUT_S``, not the client's generation timeout: this is the
    availability probe.
    """
    try:
        response = await client.get(
            _url(endpoint, "/v1/models"),
            headers=_headers(endpoint),
            timeout=httpx.Timeout(PROBE_TIMEOUT_S),
        )
    except httpx.ConnectTimeout as exc:
        raise UpstreamUnreachable(str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise UpstreamTimeout(str(exc), connect=False) from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise UpstreamUnreachable(str(exc)) from exc
    if response.is_error:
        raise _rejected(response, (), endpoint)
    try:
        data = response.json()["data"]
        return [str(item["id"]) for item in data]
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamRejected(response.status_code, "malformed models response") from exc


def _output_cap(model_settings: Mapping[str, Any], size: int) -> int:
    # The gates reserve ``max_output_tokens + CLAMP_MARGIN_TOKENS`` and
    # reckon ``size`` the same way (prompt_size), so for an admitted payload
    # the second term is never the smaller one — the clamp is a guard for
    # callers that skipped a gate, no longer a silent degrade.
    cap = min(
        int(model_settings["max_output_tokens"]),
        int(model_settings["context_length"]) - size - CLAMP_MARGIN_TOKENS,
    )
    return max(cap, CLAMP_FLOOR_TOKENS)


def fragment_for_level(model_settings: Mapping[str, Any], level: str | None) -> dict[str, Any]:
    """The request-body fragment a reasoning level merges in.

    ``None`` is a plain request — ``{}``, nothing read from the row (the
    wizard's baseline form, and a row-less model). Otherwise the row's
    ``reasoning_fragments[level]`` via ``reasoning.config_from_row`` (a row the
    validator refuses degrades to Always on there). An unknown level raises
    ``ValueError``: callers validate against the row's levels first (the send
    route's 422), so this is a programming error, never a silent
    substitution.
    """
    if level is None:
        return {}
    config = reasoning.config_from_row(model_settings)
    try:
        return dict(config.fragments[level])
    except KeyError:
        raise ValueError(f"unknown reasoning level {level!r}") from None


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
    reasoning_level: str | None,
    output_cap: int | None = None,
    size: int | None = None,
    include_usage: bool = False,
    extra_body: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    # The level's fragment is merged whatever the level (an off form is a
    # fragment too — some engines need an explicit disable); fragment keys
    # win over everything, the cap param included, and ``extra_body`` wins
    # over the fragment — the wizard sends arbitrary forms through it. An
    # explicit ``output_cap`` bypasses the clamp — the caller vouches it fits,
    # which is how an admin-side caller sends a fixed small cap that does not
    # depend on the row's declared numbers; ``stream_options`` goes out only
    # when ``include_usage`` asks (the send path reads the endpoint's
    # ``send_include_usage`` for it since M4; the admin-side callers pass it).
    # ``size`` is the caller's prompt_size reckoning (the send path's, with
    # the measured prefix); None falls back to the whole-payload estimate.
    cap_param = _field(endpoint, "output_cap_param") or "max_tokens"
    body: dict[str, Any] = {
        "model": model_settings["model"],
        "messages": list(messages),
        "stream": stream,
        cap_param: (
            output_cap
            if output_cap is not None
            else _output_cap(
                model_settings, size if size is not None else est_prompt_tokens(messages)
            )
        ),
    }
    if include_usage:
        body["stream_options"] = {"include_usage": True}
    body.update(fragment_for_level(model_settings, reasoning_level))
    if extra_body:
        body.update(extra_body)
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
    reasoning_level: str | None = None,
    output_cap: int | None = None,
    size: int | None = None,
    extra_body: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Non-streaming ``POST {base_url}/v1/chat/completions``.

    ONE-SHOT ONLY: sends always stream (``chat_completion_stream``), so no
    route calls this for a user message. Its caller is the compaction task
    (``routes.conversations``), which needs one buffered summary rather
    than a relayed stream; any future tool-ish one-shot call belongs here
    too.

    ``endpoint`` and ``model_settings`` are their table rows as mappings.
    Sends ``model=model_settings['model']``, ``messages``, ``stream=False``,
    and ALWAYS an explicit output cap — never relying on engine defaults —
    under the parameter named by ``endpoint['output_cap_param']``, with value::

        min(model_settings['max_output_tokens'],
            model_settings['context_length'] - size - CLAMP_MARGIN_TOKENS)

    floored at ``CLAMP_FLOOR_TOKENS``, where ``size`` is the caller's
    ``prompt_size`` reckoning (``est_prompt_tokens(messages)`` when not
    given) — unless ``output_cap`` is given (compaction's summary budget),
    which is sent verbatim, below the floor included. One cap: the gates
    reserve it plus the margin, so an admitted send gets the whole cap.

    ``fragment_for_level(model_settings, reasoning_level)`` is shallow-merged
    into the request body — fragment keys win, including over the cap param;
    ``None`` is a plain request — and ``extra_body`` is merged LAST, over the
    fragment (no current caller passes one; kept for a one-shot caller that
    needs an arbitrary form). Sends no ``stream_options``: a buffered
    completion carries ``usage`` unasked.

    Reasoning is post-parsed from ``choices[0].message.reasoning_content`` OR
    ``.reasoning`` (first non-empty wins, in that order), falling back to an
    inline leading ``<think>`` block in content via ``split_reasoning`` —
    whatever the level: responses carry reasoning wherever they like.

    Returns ``{"content": str, "reasoning": str | None, "finish_reason":
    str, "prompt_tokens": int | None}`` — content with any inline think block
    already removed; ``prompt_tokens`` is the body's
    ``usage.prompt_tokens`` when it is an int, else None (``_prompt_tokens``).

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
        reasoning_level=reasoning_level,
        output_cap=output_cap,
        size=size,
        extra_body=extra_body,
    )
    stream = _BodyStream(body)
    scrub = _scrub_shape(messages)
    # M8.10: from here the encoder is the last holder of the images; they go
    # as the body goes, not when the (possibly long) completion returns.
    del body, messages
    try:
        response = await client.post(
            _url(endpoint, "/v1/chat/completions"),
            content=stream,
            headers=stream.headers(endpoint),
        )
    except httpx.TimeoutException as exc:
        raise UpstreamTimeout(str(exc), connect=isinstance(exc, httpx.ConnectTimeout)) from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise UpstreamUnreachable(str(exc)) from exc
    if response.is_error:
        raise _rejected(response, scrub, endpoint)
    try:
        payload = response.json()
        choice = payload["choices"][0]
        content, reasoning = _parse_reasoning(choice["message"])
        return {
            "content": content,
            "reasoning": reasoning,
            "finish_reason": choice.get("finish_reason") or "stop",
            "prompt_tokens": _prompt_tokens(payload),
        }
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise UpstreamRejected(response.status_code, "malformed completion response") from exc


@asynccontextmanager
async def _open_stream(
    endpoint: Mapping[str, Any],
    body: Mapping[str, Any],
    client: httpx.AsyncClient,
) -> AsyncIterator[httpx.Response]:
    """``POST /v1/chat/completions`` as a streamed response, with the httpx
    failure mapping both streamed callers share: a timeout — at connect, or
    the idle gap between chunks — is ``UpstreamTimeout`` (``connect=True``
    for the former, the host never answered; False for the latter, it was
    reached); any other transport or protocol error (mid-read included), and
    an unparseable stored base_url, is ``UpstreamUnreachable``. Exceptions
    raised inside the ``with`` body pass through the same mapping (they
    surface at the ``yield``)."""
    stream = _BodyStream(body)
    del body
    try:
        async with client.stream(
            "POST",
            _url(endpoint, "/v1/chat/completions"),
            content=stream,
            headers=stream.headers(endpoint),
        ) as response:
            yield response
    except httpx.TimeoutException as exc:
        raise UpstreamTimeout(str(exc), connect=isinstance(exc, httpx.ConnectTimeout)) from exc
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise UpstreamUnreachable(str(exc)) from exc


class _SSEChunks:
    """The SSE decoding both streamed callers share; each maps the chunks to
    its own output (the send path to our event vocabulary, the probe to a
    report), so a fix to the frame parsing lands once.

    Iterating yields every decoded ``data:`` payload as a dict, in order,
    until ``data: [DONE]`` or the body ends; other lines and undecodable or
    non-object payloads are skipped (vendor extras must not kill a live
    stream). ``frames`` counts every ``data:`` line seen, ``[DONE]`` and
    skipped payloads included — the probe reports it. Raises
    ``UpstreamRejected`` BEFORE the first chunk on an error status (body
    scrubbed of message text and the api_key) or a success that is not
    ``text/event-stream`` (a shim ignoring ``stream: true``), and after the
    last on a body that carried zero ``data:`` lines — the same shim in a
    better costume; a real stream has at least the role, finish or
    ``[DONE]`` frame, so a genuinely empty completion never trips it."""

    def __init__(
        self,
        response: httpx.Response,
        messages: Sequence[Mapping[str, Any]],
        endpoint: Mapping[str, Any],
    ) -> None:
        self._response = response
        self._messages = messages
        self._endpoint = endpoint
        self.frames = 0

    async def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
        response = self._response
        if response.is_error:
            await response.aread()  # streamed body must be read before .text
            raise _rejected(response, self._messages, self._endpoint)
        # The status is in: the scrub above was the last use of the messages,
        # so their images (M8.10) go now rather than at the stream's end.
        self._messages = ()
        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "text/event-stream":
            raise UpstreamRejected(
                response.status_code,
                "endpoint did not stream (non-SSE response to stream:true)",
            )
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            self.frames += 1
            payload = line[len("data:") :].strip()
            if payload == "[DONE]":
                break
            try:
                chunk = json.loads(payload)
            except ValueError:
                continue
            if isinstance(chunk, dict):
                yield chunk
        if self.frames == 0:
            raise UpstreamRejected(
                response.status_code,
                "endpoint did not stream (no SSE data frames)",
            )


def _delta_of(chunk: Mapping[str, Any]) -> tuple[str | None, str | None, str | None]:
    """``(reasoning delta, content delta, finish_reason)`` of ``choices[0]``
    — reasoning under ``reasoning_content`` OR ``reasoning`` (engines
    disagree; first non-empty wins), empties as None. All None for a chunk
    without a usable choice: the usage chunk's empty ``choices``, vendor
    extras, malformed shapes."""
    try:
        choice = chunk["choices"][0]
        delta = choice.get("delta") or {}
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        content = delta.get("content")
        finish = choice.get("finish_reason")
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return None, None, None
    return (
        str(reasoning) if reasoning else None,
        str(content) if content else None,
        str(finish) if finish else None,
    )


async def probe_stream(
    endpoint: Mapping[str, Any],
    model_settings: Mapping[str, Any],
    messages: Sequence[Mapping[str, Any]],
    *,
    client: httpx.AsyncClient,
    reasoning_level: str | None = None,
    output_cap: int | None = None,
    include_usage: bool = False,
    extra_body: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """ADMIN-SIDE streamed completion, consumed whole: the M3.5 configuration
    wizard (née the M3 probe) and, since M4, the context-length probe
    (``bungalow.contextprobe``, which sends every size through here with
    ``include_usage=True`` and its own small ``output_cap``). Not on the send
    path.

    Same request as ``chat_completion_stream`` — ``stream: true``, the cap
    under ``output_cap_param`` (``output_cap`` verbatim when given), the
    level's fragment (``None`` = plain), ``extra_body`` merged last — plus
    ``stream_options: {"include_usage": true}`` when ``include_usage``.
    Returns::

        {"content": str, "reasoning": str | None,
         "reasoning_source": "field" | "inline" | None,
         "finish_reason": str, "usage": dict | None, "frames": int}

    ``usage`` is the LAST top-level ``usage`` object seen in any chunk (the
    OpenAI shape is a final chunk with empty ``choices``); ``frames`` counts
    ``data:`` lines. Reasoning is assembled from the ``reasoning_content`` /
    ``reasoning`` deltas (``"field"``), else a leading inline ``<think>``
    block in the assembled content (``"inline"``, via ``split_reasoning``).

    Kept apart from ``chat_completion_stream`` on purpose: that generator is
    the send path, relays OUR event vocabulary, and keeps one number of the
    usage object (``prompt_tokens``, M4) where these callers need the whole
    object and the frame count — widening it for them would put their needs
    on every user send. The frame decoding and
    the failure mapping ARE shared (``_SSEChunks``, ``_open_stream``):
    ``UpstreamRejected`` on an error status, on a non-SSE success (a shim
    ignoring ``stream: true``) and on a frameless body; ``UpstreamTimeout`` /
    ``UpstreamUnreachable`` on transport failures.
    """
    body = _request_body(
        endpoint,
        model_settings,
        messages,
        stream=True,
        reasoning_level=reasoning_level,
        output_cap=output_cap,
        include_usage=include_usage,
        extra_body=extra_body,
    )
    reasoning_parts: list[str] = []
    content_parts: list[str] = []
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    async with _open_stream(endpoint, body, client) as response:
        chunks = _SSEChunks(response, messages, endpoint)
        async for chunk in chunks:
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
            reasoning_delta, content_delta, finish = _delta_of(chunk)
            if finish:
                finish_reason = finish
            if reasoning_delta:
                reasoning_parts.append(reasoning_delta)
            if content_delta:
                content_parts.append(content_delta)
    content = "".join(content_parts)
    reasoning: str | None = "".join(reasoning_parts).strip() or None
    source: str | None = "field" if reasoning else None
    if reasoning is None:
        content, reasoning = split_reasoning(content)
        source = "inline" if reasoning else None
    return {
        "content": content,
        "reasoning": reasoning,
        "reasoning_source": source,
        "finish_reason": finish_reason or "stop",
        "usage": usage,
        "frames": chunks.frames,
    }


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
    reasoning_level: str | None = None,
    size: int | None = None,
    extra_body: Mapping[str, Any] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Streaming ``POST {base_url}/v1/chat/completions`` with ``stream:
    true``, relayed as OUR event vocabulary.

    An async generator — call sites use ``async for event in
    chat_completion_stream(...)``. Yields, in upstream order::

        {"type": "reasoning", "text": str}   # reasoning delta
        {"type": "content",   "text": str}   # content delta

    terminating with exactly one::

        {"type": "done", "content": str, "reasoning": str | None,
         "finish_reason": str, "prompt_tokens": int | None}

    where ``content``/``reasoning`` are the full assembled texts (reasoning
    None when none arrived) — the caller persists from "done", never by
    re-concatenating deltas — and ``prompt_tokens`` is the engine's
    ``usage.prompt_tokens`` when a usage-bearing chunk arrived with an int
    there, else None.

    Request body: as ``chat_completion`` (explicit clamped cap under
    ``output_cap_param``, reckoned from ``size`` — the send path's
    ``prompt_size`` — the level's fragment shallow-merged with fragment keys
    winning, ``extra_body`` last)
    plus ``stream: true`` — and, M4, ``stream_options: {"include_usage":
    true}`` when the endpoint row's ``send_include_usage`` is set (the
    default since 001; the per-endpoint off-switch exists for shims that
    reject the key).

    Response parsing: SSE ``data: ...`` lines until ``data: [DONE]`` (other
    lines and empty deltas ignored); per chunk reads
    ``choices[0].delta.reasoning_content`` OR ``.reasoning`` (→ "reasoning"
    events) OR ``.delta.content`` (→ "content" events). An inline leading
    ``<think>`` block in the content stream is buffer-parsed into "reasoning"
    events per the ``split_reasoning`` rules: a partial tag (e.g. ``"<thi"``)
    is NEVER emitted as content — hold it until the tag resolves or the
    stream ends. A chunk carrying a top-level ``usage`` object — the OpenAI
    shape is a trailing chunk with EMPTY ``choices``, after the finish chunk
    and before ``[DONE]`` — is read for ``prompt_tokens`` and relayed as no
    event (its empty ``choices`` yield no delta); the last such chunk wins,
    and one that arrives unasked is read too — it is real data.

    Errors: ``UpstreamUnreachable``/``UpstreamRejected`` (same mapping and
    detail scrubbing as ``chat_completion``) are raised BEFORE the first
    yield — surfacing at the first ``__anext__`` — when the request itself
    fails. An endpoint that cannot stream fails LOUDLY, never silently:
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
        reasoning_level=reasoning_level,
        size=size,
        include_usage=bool(_field(endpoint, "send_include_usage", True)),
        extra_body=extra_body,
    )
    reasoning_parts: list[str] = []
    content_parts: list[str] = []
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    parser = _ThinkStreamParser()

    def collect(pieces: list[tuple[str, str]]) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for kind, text in pieces:
            (reasoning_parts if kind == "reasoning" else content_parts).append(text)
            events.append({"type": kind, "text": text})
        return events

    # An endpoint ignoring stream:true must fail LOUDLY, never relay as a
    # clean EMPTY "done" the caller persists as success: that is _SSEChunks'
    # rejection rules, raised pre-yield so they surface at the first
    # __anext__ like every request error.
    async with _open_stream(endpoint, body, client) as response:
        chunks = _SSEChunks(response, _scrub_shape(messages), endpoint)
        del body, messages
        async for chunk in chunks:
            # The usage chunk has empty choices, so _delta_of yields nothing
            # for it: read the count and move on — it is not a content chunk.
            if isinstance(chunk.get("usage"), dict):
                prompt_tokens = _prompt_tokens(chunk)
            reasoning_delta, content_delta, finish = _delta_of(chunk)
            if finish:
                finish_reason = finish
            if reasoning_delta:
                for event in collect([("reasoning", reasoning_delta)]):
                    yield event
            if content_delta:
                for event in collect(parser.feed(content_delta)):
                    yield event
    for event in collect(parser.finish()):
        yield event
    yield {
        "type": "done",
        "content": "".join(content_parts),
        "reasoning": "".join(reasoning_parts).strip() or None,
        "finish_reason": finish_reason or "stop",
        "prompt_tokens": prompt_tokens,
    }
