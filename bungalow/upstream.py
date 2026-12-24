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
import secrets
import string
import unicodedata
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import httpx

from bungalow import reasoning
from bungalow.attachments import IMAGE_TOKEN_ESTIMATE, picture_cost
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
# The idle gap an automatic turn's request may sit with nothing arriving:
# no person is watching it to press Stop.
AUTO_IDLE_TIMEOUT_S = 600.0
# Never send a cap below this: a degenerate clamp must still allow a reply.
CLAMP_FLOOR_TOKENS = 16
# Scrubbed upstream error bodies are hard-truncated to this many chars.
DETAIL_MAX_CHARS = 200
# Inline reasoning fallback tags (see split_reasoning / _ThinkStreamParser).
_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"
# Streamed tool calls: at most this many are kept per request (later indexes
# are counted, not kept), and a call whose arguments grow past the second is
# ``oversize`` — its arguments dropped but for a prefix the chip can show.
TOOL_CALLS_ACCUMULATED_MAX = 64
TOOL_ARGUMENTS_MAX_CHARS = 65_536
# Malformed or oversize arguments are kept this long, cleaned, for the chip
# and the loop guard — never replayed.
RAW_ARGUMENTS_MAX_CHARS = 2_000
TOOL_NAME_MAX_CHARS = 64
# Arguments nested deeper than this are malformed: no tool takes more than
# two levels, and nothing downstream should walk thousands.
TOOL_ARGUMENTS_MAX_DEPTH = 32
# The request keys the ``tools`` parameter owns: whatever a fragment or
# ``extra_body`` says, only the parameter reaches the wire, and a choice is
# never sent (engines default to auto; a forced choice is unreliable). Not
# inside ``chat_template_kwargs`` either, where a template reads them.
TOOL_BODY_KEYS = reasoning.TOOL_KEYS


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
    token — see ``_error_tokens`` — so it cannot carry body text.
    ``error_type`` is ``error.type`` under the same rule (llama.cpp names
    its refusals there, e.g. ``exceed_context_size_error``).
    """

    def __init__(
        self, status: int, detail: str, code: str | None = None, error_type: str | None = None
    ) -> None:
        super().__init__(f"upstream rejected: {status} {detail}")
        self.status = status
        self.detail = detail
        self.code = code
        self.error_type = error_type


class UpstreamStreamFailed(UpstreamRejected):
    """The endpoint reported an error inside a stream it had opened with a
    success status: a chunk with a non-null ``error`` and no usable
    ``choices``. ``status`` is the response's, ``code`` and ``error_type``
    are read as ``_error_tokens`` reads them, and ``detail`` is generic: no
    body text is carried."""


# The machine-readable names engines give a prompt over the window: OpenAI's
# ``error.code`` and llama.cpp's ``error.type``. The wording is never read.
CONTEXT_REFUSALS = frozenset({"context_length_exceeded", "exceed_context_size_error"})


def context_refusal(err: UpstreamRejected) -> bool:
    return 400 <= err.status < 500 and bool({err.code, err.error_type} & CONTEXT_REFUSALS)


# What ``UpstreamRejected.code`` may look like: an identifier token, bounded.
# A gateway's reason codes are snake_case words; anything else in that slot
# is treated as absent rather than relayed. A tool call's id and name are
# kept as the engine sent them only in the same shape. ``\Z``, not ``$``:
# ``$`` also matches before a final newline.
_ERROR_CODE_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_TOKEN_RE = _ERROR_CODE_RE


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


def _call_functions(message: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """The ``function`` objects of an assistant message's ``tool_calls``."""
    calls = message.get("tool_calls")
    if not isinstance(calls, list):
        return
    for call in calls:
        function = call.get("function") if isinstance(call, Mapping) else None
        if isinstance(function, Mapping):
            yield function


def est_prompt_tokens(
    messages: Sequence[Mapping[str, Any]], *, picture_tokens: int = IMAGE_TOKEN_ESTIMATE
) -> int:
    """Character-count estimate (chars // 4) — the degraded fallback used when
    no ``usage`` ground truth exists; until M4's usage capture it is the only
    estimator. M2 content-parts lists sum their text parts (a data URL is not
    text and is not counted) and charge ``picture_tokens`` per image part —
    the chat model's ``attachments.picture_cost`` wherever a model is known,
    the fixed ``IMAGE_TOKEN_ESTIMATE`` otherwise; there to keep the clamp
    from treating an image as free or undercounting a costly encoder.
    A replayed ``reasoning_content`` (rows with ``resend_reasoning``)
    counts like text — traces are often longer than answers — and so does
    every replayed tool call's name and arguments (a tool result is
    ``content``, whatever the role)."""
    chars = images = 0
    for message in messages:
        content = message.get("content", "")
        chars += sum(len(text) for text in _text_fragments(content))
        chars += len(message.get("reasoning_content") or "")
        for function in _call_functions(message):
            chars += len(str(function.get("name") or ""))
            chars += len(str(function.get("arguments") or ""))
        images += _image_parts(content)
    return chars // 4 + images * picture_tokens


def prompt_size(
    messages: Sequence[Mapping[str, Any]],
    measured: int | None,
    tools_tokens: int = 0,
    tail_tokens: int | None = None,
    *,
    picture_tokens: int = IMAGE_TOKEN_ESTIMATE,
) -> int:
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
    conversation the drift ate the clamp margin many times over.

    ``tools_tokens`` is the reckoning of the tools block the request carries
    (definitions plus the template allowance): the measured count already
    holds the block as it was sent, so it joins the whole-payload estimate
    only. ``tail_tokens`` replaces the estimate of the latest reply and what
    follows when the caller has it from rows — a flattened payload, whose
    latest assistant message merges a tool turn the measurement already
    counts. ``picture_tokens`` is what each picture counts for (the chat
    model's ``attachments.picture_cost``)."""
    whole = est_prompt_tokens(messages, picture_tokens=picture_tokens) + tools_tokens
    if measured is None:
        return whole
    if tail_tokens is None:
        latest = next(
            (
                i
                for i in range(len(messages) - 1, -1, -1)
                if messages[i].get("role") == "assistant"
            ),
            None,
        )
        if latest is None:
            return whole
        tail_tokens = est_prompt_tokens(messages[latest:], picture_tokens=picture_tokens)
    return max(measured + tail_tokens, whole)


# What ``result_tokens`` counts as a token each: an ASCII digit or
# punctuation mark (0x21-0x40, 0x5B-0x60, 0x7B-0x7E), or a character above
# U+02FF.
WHOLE_ASCII = frozenset(string.digits + string.punctuation)
_WHOLE_RE = re.compile("[!-@\\[-`{-~\u0300-\U0010ffff]")


def is_whole(ch: str) -> bool:
    return ch > "\u02ff" or ch in WHOLE_ASCII


def whole_chars(text: str) -> int:
    return len(text) - len(_WHOLE_RE.sub("", text))


def result_tokens(text: str) -> int:
    """A conservative token count for sizing a tool result: an ASCII digit
    or punctuation mark and every character above U+02FF as a whole token,
    the rest at a quarter each. Tokenizers split numbers and symbols one by
    one, so a CSV, JSON, CJK or emoji window counted by ``chars // 4`` would
    come out several times too small, and the next request would not fit."""
    whole = whole_chars(text)
    return -(-(len(text) - whole) // 4) + whole


def clean_model_text(text: str, limit: int) -> str:
    """Model output made safe to store and show: lone surrogates replaced,
    controls, format characters (bidi controls and U+FEFF among them) and
    line or paragraph separators dropped, clipped to ``limit`` characters."""
    kept = "".join(
        "\ufffd" if "\ud800" <= ch <= "\udfff" else ch
        for ch in text
        if unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp")
    )
    return kept[:limit]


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


def _replayed_arguments(message: Mapping[str, Any]) -> list[str]:
    """The ``arguments`` strings of a message's ``tool_calls``."""
    return [
        arguments
        for function in _call_functions(message)
        if isinstance(arguments := function.get("arguments"), str)
    ]


def _string_leaves(value: Any) -> Iterator[str]:
    """Every string in ``value``, walked with a stack (JSON nests far deeper
    than the recursion limit) over at most ``TOOL_ARGUMENTS_MAX_CHARS``
    items; anything past that stays opaque."""
    stack = [value]
    for _ in range(TOOL_ARGUMENTS_MAX_CHARS):
        if not stack:
            return
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, Mapping):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _nested_deeper(value: Any, limit: int) -> bool:
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            item = list(item.values())
        if isinstance(item, list) and item:
            if depth > limit:
                return True
            stack.extend((child, depth + 1) for child in item)
    return False


def _secrets_of(message: Mapping[str, Any]) -> Iterator[tuple[str, bool]]:
    """``(text, is_argument)`` for every string of a message an error body
    must not echo: its content fragments (any role, so tool results), a
    replayed trace, and each replayed call's arguments (the ``_scrub_shape``
    form carries them) — the raw string and, when it parses to an object,
    every string leaf, so a re-serialised echo of one value is caught too.
    A short leaf blanks more bodies; that costs only diagnostic detail,
    which is never relayed to users."""
    for fragment in _text_fragments(message.get("content")):
        if fragment:
            yield fragment, False
    if trace := message.get("reasoning_content"):
        yield str(trace), False
    for arguments in message.get("arguments") or ():
        if not isinstance(arguments, str):
            continue
        if arguments:
            yield arguments, True
        try:
            parsed = json.loads(arguments)
        except (ValueError, RecursionError):
            continue
        if isinstance(parsed, dict):
            for leaf in _string_leaves(parsed):
                if leaf:
                    yield leaf, True


def _scrub_shape(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """What ``_scrubbed_detail`` needs of the messages — their text, any
    replayed trace and the replayed tool-call arguments, never an image part
    — so the caller can drop the real messages (and every data URL in them)
    the moment the body is sent (M8.10) and still scrub an error body
    afterwards."""
    return [
        {
            "content": list(_text_fragments(message.get("content"))),
            "reasoning_content": message.get("reasoning_content"),
            "arguments": _replayed_arguments(message),
        }
        for message in messages
    ]


def _echoed(secret: str, body: str, *, argument: bool) -> bool:
    # JSON error bodies echo text escaped (\n, \"), not verbatim; an argument
    # string is already a JSON string inside the request, so an engine quoting
    # it escapes it twice.
    if secret in body or json.dumps(secret)[1:-1] in body:
        return True
    return argument and json.dumps(json.dumps(secret))[1:-1] in body


def _scrubbed_detail(
    response: httpx.Response,
    messages: Sequence[Mapping[str, Any]] = (),
    endpoint: Mapping[str, Any] | None = None,
) -> str:
    body = response.text
    # Every text fragment counts — M2 content-parts, a replayed trace and a
    # replayed tool call's arguments included — and so does the endpoint's
    # api_key: some proxies echo the Authorization header in a 401 body, and
    # since M3 the admin wizard relays this line to an admin's browser.
    found = [secret for message in messages for secret in _secrets_of(message)]
    api_key = _field(endpoint, "api_key") if endpoint is not None else None
    if api_key:
        found.append((str(api_key), False))
    if any(_echoed(secret, body, argument=argument) for secret, argument in found):
        body = ""
    body = body[:DETAIL_MAX_CHARS].strip()
    # The fallback is truncated too: h11 accepts a reason phrase of kilobytes,
    # and callers that parse this line (the context probe's engine hint) are
    # promised at most DETAIL_MAX_CHARS.
    return body or response.reason_phrase[:DETAIL_MAX_CHARS]


def _error_tokens(response: httpx.Response) -> tuple[str | None, str | None]:
    """``error.code`` and ``error.type`` of a JSON error body (``{"error":
    {"code": ...}}``), each when it is a string matching ``_ERROR_CODE_RE``;
    None for any other body, shape or type. Reads ``response.text``, so a
    streamed response must have been read first."""
    try:
        body = json.loads(response.text)
    except ValueError:
        return None, None
    return _error_fields(body)


def _error_fields(body: Any) -> tuple[str | None, str | None]:
    """``_error_tokens`` of a decoded body (or a stream's chunk)."""
    try:
        error = body["error"]
    except (KeyError, TypeError, IndexError):
        return None, None
    if not isinstance(error, dict):
        return None, None
    code, kind = error.get("code"), error.get("type")
    return (
        code if isinstance(code, str) and _ERROR_CODE_RE.match(code) else None,
        kind if isinstance(kind, str) and _ERROR_CODE_RE.match(kind) else None,
    )


def _rejected(
    response: httpx.Response,
    messages: Sequence[Mapping[str, Any]] = (),
    endpoint: Mapping[str, Any] | None = None,
) -> UpstreamRejected:
    return UpstreamRejected(
        response.status_code,
        _scrubbed_detail(response, messages, endpoint),
        *_error_tokens(response),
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
    return _usage_count(payload, "prompt_tokens")


def _completion_tokens(payload: Any) -> int | None:
    """``usage.completion_tokens``, under ``_prompt_tokens``' guard — what
    tells a call cut at the output cap from a finished one."""
    return _usage_count(payload, "completion_tokens")


def _usage_count(payload: Any, key: str) -> int | None:
    try:
        value = payload["usage"][key]
    except (KeyError, TypeError, IndexError):
        return None
    return _storable_int(value)


def _storable_int(value: Any) -> int | None:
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
    tools: Sequence[Mapping[str, Any]] | None = None,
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
    # the measured prefix); None falls back to the whole-payload estimate,
    # each picture at the row's cost.
    # ``tools`` goes last and owns TOOL_BODY_KEYS: never an empty list (vLLM
    # refuses one), never a choice, and each definition serialised with
    # sorted keys, so the router's re-encoding sends the same bytes.
    cap_param = _field(endpoint, "output_cap_param") or "max_tokens"
    body: dict[str, Any] = {
        "model": model_settings["model"],
        "messages": list(messages),
        "stream": stream,
        cap_param: (
            output_cap
            if output_cap is not None
            else _output_cap(
                model_settings,
                size
                if size is not None
                else est_prompt_tokens(messages, picture_tokens=picture_cost(model_settings)),
            )
        ),
    }
    if include_usage:
        body["stream_options"] = {"include_usage": True}
    body.update(fragment_for_level(model_settings, reasoning_level))
    if extra_body:
        body.update(extra_body)
    for key in TOOL_BODY_KEYS:
        body.pop(key, None)
    template_kwargs = body.get("chat_template_kwargs")
    if isinstance(template_kwargs, dict) and not template_kwargs.keys().isdisjoint(TOOL_BODY_KEYS):
        body["chat_template_kwargs"] = {
            key: value for key, value in template_kwargs.items() if key not in TOOL_BODY_KEYS
        }
    if tools:
        body["tools"] = json.loads(json.dumps(list(tools), sort_keys=True))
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
    ``prompt_size`` reckoning (``est_prompt_tokens`` of the messages, each
    picture at the row's cost, when not given) — unless ``output_cap`` is
    given (compaction's summary budget),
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


def _idle_timeout(client: httpx.AsyncClient, idle_timeout_s: float) -> httpx.Timeout:
    """The request's own timeout for an idle bound: the tighter of it and
    the client's read timeout (none when ``upstream_timeout_s`` is 0), with
    the client's connect bound."""
    configured = client.timeout.read
    idle = idle_timeout_s if configured is None else min(idle_timeout_s, configured)
    return httpx.Timeout(idle, connect=CONNECT_TIMEOUT_S)


@asynccontextmanager
async def _open_stream(
    endpoint: Mapping[str, Any],
    body: Mapping[str, Any],
    client: httpx.AsyncClient,
    idle_timeout_s: float | None = None,
) -> AsyncIterator[httpx.Response]:
    """``POST /v1/chat/completions`` as a streamed response, with the httpx
    failure mapping both streamed callers share: a timeout — at connect, or
    the idle gap between chunks — is ``UpstreamTimeout`` (``connect=True``
    for the former, the host never answered; False for the latter, it was
    reached); any other transport or protocol error (mid-read included), and
    an unparseable stored base_url, is ``UpstreamUnreachable``. Exceptions
    raised inside the ``with`` body pass through the same mapping (they
    surface at the ``yield``). ``idle_timeout_s`` bounds each gap for this
    request alone (``_idle_timeout``); None keeps the client's."""
    stream = _BodyStream(body)
    del body
    timeout: dict[str, Any] = (
        {"timeout": _idle_timeout(client, idle_timeout_s)} if idle_timeout_s is not None else {}
    )
    try:
        async with client.stream(
            "POST",
            _url(endpoint, "/v1/chat/completions"),
            content=stream,
            headers=stream.headers(endpoint),
            **timeout,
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
    ``[DONE]`` frame, so a genuinely empty completion never trips it. A
    chunk that reports a failure (``_stream_error``: an ``error`` and no
    usable ``choices``, a ``finish_reason`` of ``error``, or vLLM's
    ``object: error``) raises ``UpstreamStreamFailed`` where it arrives:
    what came before it is not a whole reply."""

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
                failed = _stream_error(chunk)
                if failed is not None:
                    raise UpstreamStreamFailed(
                        response.status_code,
                        "endpoint reported an error mid-stream",
                        *failed,
                    )
                yield chunk
        if self.frames == 0:
            raise UpstreamRejected(
                response.status_code,
                "endpoint did not stream (no SSE data frames)",
            )


def _has_choices(chunk: Mapping[str, Any]) -> bool:
    choices = chunk.get("choices")
    return isinstance(choices, list) and bool(choices)


def _stream_error(chunk: Mapping[str, Any]) -> tuple[str | None, str | None] | None:
    """A stream chunk that reports a failure, as ``(code, type)`` tokens
    (``_error_fields``), else None: an ``error`` with no usable
    ``choices``; a choice whose ``finish_reason`` is ``error`` (OpenRouter
    sends one beside its ``error``); vLLM's top-level ``{"object":
    "error", ...}``."""
    if chunk.get("object") == "error":
        return _error_fields({"error": chunk})
    if chunk.get("error") is not None and not _has_choices(chunk):
        return _error_fields(chunk)
    choices = chunk.get("choices")
    if isinstance(choices, list) and any(
        isinstance(choice, Mapping) and choice.get("finish_reason") == "error"
        for choice in choices
    ):
        return _error_fields(chunk)
    return None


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


class _ToolCallAccumulator:
    """The streamed ``choices[0].delta.tool_calls`` of one response, kept by
    ``index``. A delta without one goes to the call with the same non-empty
    id, else to the last call unless it brings an id of its own, else to a
    new call (engines that omit the index send one call at a time). Per
    call: a new non-empty ``function.name`` that starts with the kept one
    replaces it (llama.cpp re-sends the whole name as its parser grows it),
    any other is appended (OpenAI-style fragments); the last non-empty id
    wins; ``arguments`` fragments are concatenated in arrival order, up to
    ``TOOL_ARGUMENTS_MAX_CHARS`` — past it the call is ``oversize`` and keeps
    only a ``RAW_ARGUMENTS_MAX_CHARS`` prefix. At most
    ``TOOL_CALLS_ACCUMULATED_MAX`` calls are kept; ``dropped`` counts the
    indexes beyond."""

    def __init__(self) -> None:
        self._calls: dict[int, dict[str, Any]] = {}
        self._last: int | None = None
        self._dropped: set[int] = set()

    @property
    def dropped(self) -> int:
        return len(self._dropped)

    def feed(self, chunk: Mapping[str, Any]) -> None:
        try:
            deltas = chunk["choices"][0]["delta"]["tool_calls"]
        except (KeyError, IndexError, TypeError):
            return
        if not isinstance(deltas, list):
            return
        for delta in deltas:
            if isinstance(delta, Mapping):
                self._feed_one(delta)

    def _key_for(self, delta: Mapping[str, Any], call_id: str | None) -> int:
        index = delta.get("index")
        if isinstance(index, int) and not isinstance(index, bool):
            return index
        if call_id is not None:
            same = next((key for key, call in self._calls.items() if call["id"] == call_id), None)
            if same is not None:
                return same
        if self._last is not None and (call_id is None or not self._calls[self._last]["id"]):
            return self._last
        return max((*self._calls, *self._dropped), default=-1) + 1

    def _feed_one(self, delta: Mapping[str, Any]) -> None:
        raw_id = delta.get("id")
        call_id = raw_id if isinstance(raw_id, str) and raw_id else None
        key = self._key_for(delta, call_id)
        call = self._calls.get(key)
        if call is None:
            if len(self._calls) >= TOOL_CALLS_ACCUMULATED_MAX:
                self._dropped.add(key)
                return
            call = self._calls[key] = {
                "index": key,
                "id": "",
                "name": "",
                "arguments": "",
                "oversize": False,
            }
        self._last = key
        if call_id is not None:
            call["id"] = call_id
        function = delta.get("function")
        if not isinstance(function, Mapping):
            return
        name = function.get("name")
        if isinstance(name, str) and name:
            call["name"] = name if name.startswith(call["name"]) else call["name"] + name
        fragment = function.get("arguments")
        if isinstance(fragment, str) and fragment and not call["oversize"]:
            arguments = call["arguments"] + fragment
            if len(arguments) > TOOL_ARGUMENTS_MAX_CHARS:
                call["oversize"] = True
                arguments = arguments[:RAW_ARGUMENTS_MAX_CHARS]
            call["arguments"] = arguments

    def calls(self) -> list[dict[str, Any]]:
        """``[{index, id, name, arguments, oversize}]`` in index order."""
        return [dict(self._calls[key]) for key in sorted(self._calls)]


@dataclass(frozen=True)
class StepCall:
    """One tool call as it is stored and replayed. ``arguments`` is always
    replayable — the engine's exact string when it parses to a JSON object,
    else ``"{}"`` (both engines refuse a replayed string that does not
    parse) — with the raw text, cleaned and clipped, in ``raw_arguments``
    for the chip and the loop guard only; ``parsed`` is the object, None
    when the call was malformed or ``oversize``. ``name`` is ``"unknown"``
    when the engine sent none; ``id`` is the engine's when it has the
    identifier shape and was not used before in the turn, else a fresh
    ``call_<24 hex>``."""

    index: int
    id: str
    name: str
    arguments: str
    raw_arguments: str | None
    parsed: dict[str, Any] | None
    oversize: bool

    def stored(self) -> dict[str, Any]:
        """The ``messages.tool_calls`` entry."""
        entry: dict[str, Any] = {"id": self.id, "name": self.name, "arguments": self.arguments}
        if self.raw_arguments is not None:
            entry["raw_arguments"] = self.raw_arguments
        return entry


@dataclass(frozen=True)
class StepCalls:
    """What a step's ``done`` asks for: ``final`` (no calls — an answer),
    ``cut`` (calls that must never run: no finish chunk arrived, the finish
    was ``length``, or usage shows the output cap reached) or ``calls``."""

    outcome: str
    calls: tuple[StepCall, ...]

    @property
    def final(self) -> bool:
        return self.outcome == "final"

    @property
    def cut(self) -> bool:
        return self.outcome == "cut"


def _call_name(raw: Any) -> str:
    name = raw if isinstance(raw, str) else ""
    if _TOKEN_RE.match(name):
        return name
    return clean_model_text(name, TOOL_NAME_MAX_CHARS).strip() or "unknown"


def step_calls(done: Mapping[str, Any], used_ids: Iterable[str] = ()) -> StepCalls:
    """The one predicate the tool loop and the wizard share. Calls are cut
    when present with ``finish_raw`` None (the stream just ended), ``length``,
    or ``completion_tokens >= output_cap`` — vLLM reports ``tool_calls``
    whatever the real finish was and closes a cut call into valid JSON, so
    only usage shows it; without usage such a cut can't be seen. Any other
    finish with calls — ``stop`` included — is ``calls``. ``used_ids`` are
    the call ids already stored in the turn."""
    raw_calls = [call for call in done.get("tool_calls") or () if isinstance(call, Mapping)]
    if not raw_calls:
        return StepCalls("final", ())
    finish = done.get("finish_raw")
    completion, cap = done.get("completion_tokens"), done.get("output_cap")
    reached_cap = isinstance(completion, int) and isinstance(cap, int) and completion >= cap
    outcome = "cut" if finish is None or finish == "length" or reached_cap else "calls"
    used = set(used_ids)
    calls: list[StepCall] = []
    for raw in raw_calls:
        call_id = raw.get("id")
        if not (isinstance(call_id, str) and _TOKEN_RE.match(call_id)) or call_id in used:
            call_id = f"call_{secrets.token_hex(12)}"
        used.add(call_id)
        text = raw.get("arguments") if isinstance(raw.get("arguments"), str) else ""
        oversize = bool(raw.get("oversize"))
        parsed: Any = None
        if not oversize:
            try:
                parsed = json.loads(text)
            except (ValueError, RecursionError):
                parsed = None
        if isinstance(parsed, dict) and not _nested_deeper(parsed, TOOL_ARGUMENTS_MAX_DEPTH):
            arguments, raw_arguments = text, None
        else:
            parsed = None
            arguments = "{}"
            raw_arguments = clean_model_text(text, RAW_ARGUMENTS_MAX_CHARS)
        calls.append(
            StepCall(
                index=int(raw.get("index") or 0),
                id=call_id,
                name=_call_name(raw.get("name")),
                arguments=arguments,
                raw_arguments=raw_arguments,
                parsed=parsed,
                oversize=oversize,
            )
        )
    return StepCalls(outcome, tuple(calls))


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
    tools: Sequence[Mapping[str, Any]] | None = None,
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
         "finish_reason": str, "usage": dict | None, "frames": int,
         "tool_calls": list, "finish_raw": str | None,
         "completion_tokens": int | None, "output_cap": int | None}

    ``usage`` is the LAST top-level ``usage`` object seen in any chunk (the
    OpenAI shape is a final chunk with empty ``choices``); ``frames`` counts
    ``data:`` lines. Reasoning is assembled from the ``reasoning_content`` /
    ``reasoning`` deltas (``"field"``), else a leading inline ``<think>``
    block in the assembled content (``"inline"``, via ``split_reasoning``).
    ``tools`` is sent as the send path sends it; ``tool_calls``,
    ``finish_raw`` (None when no finish chunk arrived), ``completion_tokens``
    and ``output_cap`` are what ``step_calls`` reads.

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
        tools=tools,
    )
    cap = _storable_int(body.get(_field(endpoint, "output_cap_param") or "max_tokens"))
    reasoning_parts: list[str] = []
    content_parts: list[str] = []
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    completion_tokens: int | None = None
    accumulator = _ToolCallAccumulator()
    async with _open_stream(endpoint, body, client) as response:
        chunks = _SSEChunks(response, _scrub_shape(messages), endpoint)
        async for chunk in chunks:
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
                completion_tokens = _completion_tokens(chunk)
            accumulator.feed(chunk)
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
        "tool_calls": accumulator.calls(),
        "finish_raw": finish_reason,
        "completion_tokens": completion_tokens,
        "output_cap": cap,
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
    tools: Sequence[Mapping[str, Any]] | None = None,
    ticks: bool = False,
    idle_timeout_s: float | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Streaming ``POST {base_url}/v1/chat/completions`` with ``stream:
    true``, relayed as OUR event vocabulary.

    An async generator — call sites use ``async for event in
    chat_completion_stream(...)``. Yields, in upstream order::

        {"type": "started"}                  # the first SSE chunk of any kind
        {"type": "reasoning", "text": str}   # reasoning delta
        {"type": "content",   "text": str}   # content delta

    terminating with exactly one::

        {"type": "done", "content": str, "reasoning": str | None,
         "finish_reason": str, "finish_raw": str | None,
         "prompt_tokens": int | None, "completion_tokens": int | None,
         "output_cap": int | None, "tool_calls": list}

    where ``content``/``reasoning`` are the full assembled texts (reasoning
    None when none arrived) — the caller persists from "done", never by
    re-concatenating deltas — and ``prompt_tokens`` is the engine's
    ``usage.prompt_tokens`` when a usage-bearing chunk arrived with an int
    there, else None. ``started`` is internal, never relayed: it tells the
    caller the response is open even when a step opens with tool-call
    deltas alone. ``finish_raw`` is the engine's finish value, None when no
    finish chunk arrived (``finish_reason`` keeps the ``"stop"`` default
    that is persisted); ``completion_tokens`` is usage's; ``output_cap`` the
    cap the body carried; ``tool_calls`` the streamed calls
    (``_ToolCallAccumulator.calls``, empty when none) — ``step_calls``
    reads all four. ``tools`` is sent as ``_request_body`` documents.
    ``ticks`` adds an internal ``{"type": "tick"}`` for every chunk that
    yields nothing else (tool-call deltas, the finish and usage chunks), so
    a caller batching deltas by time can check its clock on every chunk.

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
    legitimate generations. ``idle_timeout_s`` sets that gap for this
    request alone, the tighter of it and the client's (an automatic turn
    passes ``AUTO_IDLE_TIMEOUT_S``; a person's send passes nothing).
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
        tools=tools,
    )
    cap = _storable_int(body.get(_field(endpoint, "output_cap_param") or "max_tokens"))
    reasoning_parts: list[str] = []
    content_parts: list[str] = []
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    parser = _ThinkStreamParser()
    accumulator = _ToolCallAccumulator()
    started = False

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
    async with _open_stream(endpoint, body, client, idle_timeout_s) as response:
        chunks = _SSEChunks(response, _scrub_shape(messages), endpoint)
        del body, messages
        async for chunk in chunks:
            if not started:
                started = True
                yield {"type": "started"}
            # The usage chunk has empty choices, so _delta_of yields nothing
            # for it: read the count and move on — it is not a content chunk.
            if isinstance(chunk.get("usage"), dict):
                prompt_tokens = _prompt_tokens(chunk)
                completion_tokens = _completion_tokens(chunk)
            accumulator.feed(chunk)
            reasoning_delta, content_delta, finish = _delta_of(chunk)
            if finish:
                finish_reason = finish
            quiet = True
            if reasoning_delta:
                for event in collect([("reasoning", reasoning_delta)]):
                    quiet = False
                    yield event
            if content_delta:
                for event in collect(parser.feed(content_delta)):
                    quiet = False
                    yield event
            if quiet and ticks:
                yield {"type": "tick"}
    for event in collect(parser.finish()):
        yield event
    yield {
        "type": "done",
        "content": "".join(content_parts),
        "reasoning": "".join(reasoning_parts).strip() or None,
        "finish_reason": finish_reason or "stop",
        "finish_raw": finish_reason,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "output_cap": cap,
        "tool_calls": accumulator.calls(),
    }
