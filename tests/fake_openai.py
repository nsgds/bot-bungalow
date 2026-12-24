"""In-process OpenAI-compatible fake endpoint, served via httpx.MockTransport.

Pass ``fake.transport`` to ``create_app(..., transport=...)`` and every
upstream call the app makes lands here. Routing is by URL path suffix only, so
any configured base_url matches — assert on ``fake.requests`` to check which
base_url/headers were actually sent.
"""

import asyncio
import base64
import hashlib
import io
import json
import re
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from dataclasses import field as dc_field
from typing import Any

import httpx
from PIL import Image

from bungalow.attachments import IMAGE_TOKEN_ESTIMATE
from bungalow.compaction import SUMMARY_INSTRUCTION
from bungalow.upstream import est_prompt_tokens

# The M4 context probe's needle sentence; the fake echoes the word back (the
# accepted reply) unless ``truncate_head`` models an engine that dropped it.
_NEEDLE_RE = re.compile(r"The secret word is ([a-z]+)\.")

# A scripted streaming delta: a plain str (shorthand for a content delta —
# inline <think> text goes through here), a dict of raw delta fields, e.g.
# {"content": ...}, {"reasoning_content": ...}, {"reasoning": ...} — or an
# asyncio.Event: the stream PAUSES there until the event is set (emits
# nothing). That is the hanging-upstream hook the M1.5 cancel tests need: a
# generation provably parked mid-stream until the test cancels or releases it.
StreamDelta = str | dict[str, Any] | asyncio.Event


@dataclass(frozen=True)
class Reject:
    """A request form the fake refuses with this status — a strict engine
    rejecting an argument it does not know."""

    status: int = 400


# One form's scripted reasoning length in chars: a plain int (both repeats
# alike), a ``(cold, warm)`` pair — the first request under a condition gets
# cold, every later one warm, the KV-cache effect the wizard's warm-repeat
# rule exists for — or ``Reject``. 0 = no reasoning.
FormSpec = int | tuple[int, int] | Reject
SeriesSpec = Sequence[int | tuple[int, int]]


@dataclass(frozen=True)
class ToolsSpec:
    """How the fake answers a request that carries ``tools`` — the wizard's
    tools step. ``mode``: ``call`` (a call to the first tool; the answer to
    the tool message is its content), ``prose`` (no call), ``bad_args``
    (arguments that don't parse), ``no_answer`` (a call, then an answer
    without the code word), ``stop_finish`` (a call with ``finish_reason:
    stop``), ``cut`` (a call with ``finish_reason: length``). ``reject``
    answers that status to every request carrying tools (a baseline without
    them passes) — ``reject_body`` its JSON; ``split_args`` streams the
    arguments in two fragments; ``call_id`` None sends the call with no id;
    ``name`` calls that name instead of the tool's; ``no_usage`` withholds
    usage on those requests; ``delay_s`` parks each of them (a hung model,
    for the per-request timeout)."""

    mode: str = "call"
    reject: int | None = None
    reject_body: dict[str, Any] | None = None
    split_args: bool = False
    call_id: str | None = "call_fake1"
    no_usage: bool = False
    # Below these caps a leg ends at "length" — the call cut, the answer
    # saturated; at or above them it finishes (the retry at double the cap).
    min_cap: int | None = None
    answer_min_cap: int | None = None
    name: str | None = None
    delay_s: float = 0.0


@dataclass(frozen=True)
class PicturesSpec:
    """How the fake answers a request whose last message is a tool result
    carrying pictures — the wizard's picture step: it names each picture's
    colours (left, then right; picture by picture) unless ``sees`` is off
    (a guess, "White.") or the request's form is in ``blind_forms``;
    ``swapped`` names them in reverse, ``first_only`` only the first
    picture's; ``reject`` answers that status (``reject_body`` its JSON);
    below ``min_cap`` the answer is cut at "length"; ``no_usage`` withholds
    usage on those requests; ``delay_s`` parks each of them."""

    sees: bool = True
    blind_forms: frozenset[str] = frozenset()
    swapped: bool = False
    first_only: bool = False
    reject: int | None = None
    reject_body: dict[str, Any] | None = None
    min_cap: int | None = None
    no_usage: bool = False
    delay_s: float = 0.0


@dataclass
class ReasoningPolicy:
    """How the fake reasons, per request FORM — the M3.5 wizard driver.

    ``forms`` keys are the forms the wizard sends: ``plain`` (no reasoning
    key), ``off``/``on`` (``chat_template_kwargs.enable_thinking`` false /
    true) and ``low``/``medium``/``high`` (top-level ``reasoning_effort``).
    A form missing from ``forms`` behaves like ``plain`` — an inert key,
    exactly as a template that ignores it. ``channel`` names where reasoning
    arrives: ``reasoning`` (vLLM), ``reasoning_content`` (llama.cpp) or
    ``inline`` (a leading ``<think>`` block in the content).

    ``series`` scripts the replay test: when the last user prompt is one of
    ``series_prompts``, the reply's reasoning length comes from
    ``series["resend"]`` if any prior assistant message carries a non-empty
    ``reasoning_content``, else ``series["content_only"]``, indexed by the
    number of prior assistant turns. ``content_by_prompt`` overrides the
    default ``ok`` content per exact prompt (the cap step needs a reply
    longer than its 10-token cap). ``sees_images`` False answers an image
    request with a guess ("White.") instead of the colour the image carries.

    Caps: a cap sent under one of ``FakeOpenAI.honoured_cap_params`` is
    enforced at 4 chars per token over reasoning + content, in that order —
    the reply is cut with ``finish_reason: length`` (a saturating length is
    just a number larger than the cap allows). Caps under other names are
    ignored, as engines ignore unknown keys.
    """

    forms: dict[str, FormSpec]
    channel: str = "reasoning"
    series: dict[str, SeriesSpec] | None = None
    series_prompts: frozenset[str] = frozenset()
    content_by_prompt: dict[str, str] = dc_field(default_factory=dict)
    sees_images: bool = True
    tools: ToolsSpec | None = None
    pictures: PicturesSpec = PicturesSpec()


@dataclass(frozen=True)
class _Reply:
    status: int | None
    reasoning: str
    content: str
    finish_reason: str


def _carries_image(body: dict[str, Any]) -> bool:
    """True when any message's content is a parts list with an image_url part."""
    return _image_url(body) is not None


def _image_url(body: dict[str, Any]) -> str | None:
    for message in body.get("messages", []):
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    return str((part.get("image_url") or {}).get("url") or "")
    return None


def _tool_pictures(content: bytes) -> bool:
    """A completion whose last message is a tool result carrying pictures."""
    try:
        messages = json.loads(content.decode()).get("messages") or []
    except (ValueError, AttributeError):
        return False
    last = messages[-1] if messages else {}
    return last.get("role") == "tool" and isinstance(last.get("content"), list)


def _replay_ok(body: dict[str, Any]) -> bool:
    """Every replayed tool call names a function and carries arguments that
    parse to a JSON object, and is answered by exactly one tool message
    before the next turn; no tool message answers a call that isn't there."""
    waiting: set[str] = set()
    for message in body.get("messages", []):
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if call_id not in waiting:
                return False
            waiting.discard(call_id)
            continue
        if waiting:
            return False
        for call in message.get("tool_calls") or ():
            function = call.get("function") or {}
            if not function.get("name") or call.get("type") != "function":
                return False
            try:
                parsed = json.loads(function.get("arguments"))
            except (TypeError, ValueError):
                return False
            if not isinstance(parsed, dict) or call.get("id") in waiting:
                return False
            waiting.add(call.get("id"))
    return not waiting


def _form_of(body: dict[str, Any]) -> str:
    kwargs = body.get("chat_template_kwargs")
    if isinstance(kwargs, dict) and "enable_thinking" in kwargs:
        return "on" if kwargs["enable_thinking"] else "off"
    effort = body.get("reasoning_effort")
    if effort is not None:
        return str(effort)
    return "plain"


def _last_user_prompt(body: dict[str, Any]) -> str:
    for message in reversed(body.get("messages", [])):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        return ""
    return ""


def _colour_of(data_url: str) -> str:
    """The dominant colour of a data-URL image's top-left pixel — what a
    model that SEES the image would answer."""
    payload = data_url.split(",", 1)[1] if "," in data_url else ""
    image = Image.open(io.BytesIO(base64.b64decode(payload))).convert("RGB")
    r, g, b = image.getpixel((0, 0))  # type: ignore[misc]
    if r > 150 and g < 100 and b < 100:
        return "red"
    if b > 150 and r < 100 and g < 100:
        return "blue"
    if g > 150 and r < 100 and b < 100:
        return "green"
    return "white"


_NAMED_COLOURS: tuple[tuple[str, Callable[[int, int, int], bool]], ...] = (
    ("yellow", lambda r, g, b: r > 150 and g > 150 and b < 100),
    ("purple", lambda r, g, b: r > 90 and g < 80 and b > 120),
    ("red", lambda r, g, b: r > 150 and g < 100 and b < 100),
    ("blue", lambda r, g, b: b > 150 and r < 100 and g < 100),
    ("green", lambda r, g, b: g > 120 and r < 100 and b < 100),
)


def _picture_colours(data_url: str) -> list[str]:
    """What a model that sees a picture names: its left edge's colour, then
    its right edge's when that differs."""
    payload = data_url.split(",", 1)[1] if "," in data_url else ""
    image = Image.open(io.BytesIO(base64.b64decode(payload))).convert("RGB")
    names: list[str] = []
    for x in (0, image.width - 1):
        r, g, b = image.getpixel((x, 0))  # type: ignore[misc]
        name = next((n for n, test in _NAMED_COLOURS if test(r, g, b)), "white")
        if name not in names:
            names.append(name)
    return names


def _filler(chars: int) -> str:
    # No whitespace: the relay strips a trace's ends, and a scripted length
    # must arrive exactly.
    return ("think" * (chars // 5 + 1))[:chars]


# A delta ``{RAW_FRAME: payload}`` is sent as its own ``data:`` frame, as
# is: an engine's error frame mid-stream (``{"error": {...}}``, no choices).
RAW_FRAME = "__raw_frame__"


class _SSEStream(httpx.AsyncByteStream):
    """SSE chunk iterator with an optional mid-stream failure: after
    ``fail_after`` emitted chunks the transport raises ``fail_exc`` the way a
    real transport does mid-read, not as an HTTP error status — ReadError
    models a vanished engine, ReadTimeout the idle-gap watchdog expiring.
    An ``asyncio.Event`` entry in ``chunks`` is awaited, not emitted (and
    does not count toward ``fail_after``). ``first_delay_s`` sleeps before
    the first frame — headers already sent, body pending — the way an engine
    prefills a long prompt before its first chunk (M4 context probe)."""

    def __init__(
        self,
        chunks: list[bytes | asyncio.Event],
        fail_after: int | None,
        fail_exc: type[httpx.TransportError] = httpx.ReadError,
        first_delay_s: float = 0.0,
    ) -> None:
        self._chunks = chunks
        self._fail_after = fail_after
        self._fail_exc = fail_exc
        self._first_delay_s = first_delay_s

    async def __aiter__(self) -> AsyncIterator[bytes]:
        emitted = 0
        if self._first_delay_s > 0:
            await asyncio.sleep(self._first_delay_s)
        for chunk in self._chunks:
            if isinstance(chunk, asyncio.Event):
                await chunk.wait()
                continue
            if self._fail_after is not None and emitted >= self._fail_after:
                raise self._fail_exc("scripted mid-stream failure")
            yield chunk
            emitted += 1


class FakeOpenAI:
    """Configurable fake: a models list, scripted completions and streams, and
    togglable failure modes (``down`` raises ``down_exc`` — ``ConnectError``
    by default, ``ConnectTimeout`` models a host that never answers — for
    every request; ``fail_status`` makes /v1/chat/completions answer
    404/503/..., streamed requests included — real engines reject BEFORE
    streaming — with ``fail_body`` as the JSON body when set, e.g. a router's
    ``{"error": {"code": "model_not_running", ...}}``).

    M4 listing hooks: ``models_status`` / ``models_body`` make ``/v1/models``
    answer that status (200 when only a body is given) with that JSON body
    (a generic error object when only a status is given) — a router's 504
    ``upstream_timeout``, a 401, a malformed listing; ``models_delay_s``
    parks the listing that long, and when the delay exceeds the request's
    READ timeout the transport gives up the way httpx does — sleeps the
    timeout out, then raises ``httpx.ReadTimeout`` (the probe-timeout row
    of the availability table; patch ``upstream.PROBE_TIMEOUT_S`` down in
    tests rather than waiting 5 s). ``MockTransport`` enforces no timeouts
    itself, which is why the fake models this one.

    Probe/wizard hooks: ``accept_images=False`` answers
    ``reject_images_status`` (400) to any completion whose messages carry an
    ``image_url`` content part; ``reject_when`` is a predicate over the
    completion body returning a status to answer with, or a ``(status,
    body)`` pair (None = proceed);
    ``stream_usage=False`` withholds the usage chunk even when
    ``stream_options.include_usage`` was sent (a shim that ignores it);
    ``stream_usage_unsolicited=True`` is the opposite build, emitting it
    without being asked; ``usage_extra`` merges arbitrary fields into every
    usage object (an endpoint's JSON is its own — the untrusted-upstream
    hook); ``finish_reason_override`` replaces the finish_reason of every
    policy reply with an arbitrary string, the same way;
    ``server_ceiling_chars`` truncates a reply at the engine's OWN ceiling
    with ``finish_reason: length``, independently of any cap parameter (a
    ``length`` finish that proves nothing about the cap name);
    ``delay_s`` parks every chat completion that long before answering
    (``/v1/models`` stays instant, so reachability still passes) — the
    hung-generation hook for the per-request timeout. M3.5:
    ``reasoning_policy`` (``ReasoningPolicy``) scripts reasoning per request
    form, with ``honoured_cap_params`` naming the cap parameters it enforces.
    Precedence per request: ``script``/``script_stream`` queues first, then
    the policy, then the default 'ok' reply.

    Tool calls: a scripted stream takes raw ``{"tool_calls": [...]}`` delta
    dicts; ``strict_replay`` answers 400 to any request whose history replays
    a tool call with no name, with ``arguments`` that don't parse to a JSON
    object, or without its one result (or a result with no call) — what
    vLLM and llama.cpp effectively do — so a replay that would break on them
    breaks in the suite. ``ReasoningPolicy.tools`` (``ToolsSpec``) answers
    the wizard's tools step; ``count_tokens`` is how ``max_context_tokens``
    counts a prompt.

    M4 context-probe hooks: ``max_context_tokens`` makes any completion whose
    ``est_prompt_tokens`` exceeds it answer 400 with vLLM's "maximum context
    length is N tokens" wording (before the scripted queues and the policy —
    a real engine refuses before generating); ``truncate_head`` answers
    without echoing a needle (an engine that dropped the prompt's head);
    ``first_chunk_delay_s`` parks a stream between its headers and its first
    frame. The echo rule: a prompt containing "The secret word is X." gets
    content ``X`` wherever the default 'ok' would apply, unless
    ``truncate_head``. Usage reports ``prompt_tokens =
    est_prompt_tokens(messages)`` (floored at 1, plus the tools block's
    characters over four when one was sent) plus ``usage_extra``."""

    def __init__(self, models: list[str] | None = None) -> None:
        self.models: list[str] = list(models or [])
        self.down: bool = False
        self.down_exc: type[httpx.TransportError] = httpx.ConnectError
        self.fail_status: int | None = None
        self.fail_body: dict[str, Any] | None = None
        self.models_status: int | None = None
        self.models_body: dict[str, Any] | None = None
        self.models_delay_s: float = 0.0
        self.accept_images: bool = True
        self.reject_images_status: int = 400
        self.reject_when: Callable[[dict[str, Any]], Any] | None = None
        self.stream_usage: bool = True
        self.stream_usage_unsolicited: bool = False
        self.usage_extra: dict[str, Any] | None = None
        self.finish_reason_override: str | None = None
        self.server_ceiling_chars: int | None = None
        self.delay_s: float = 0.0
        self.reasoning_policy: ReasoningPolicy | None = None
        self.honoured_cap_params: set[str] = {"max_tokens", "max_completion_tokens"}
        self.max_context_tokens: int | None = None
        self.truncate_head: bool = False
        # False: the 400 says only "prompt too long" (an engine that does not name
        # its window), so the probe has no hint and falls back to the needle search.
        self.context_error_names_limit: bool = True
        # ``error.type`` of that 400: vLLM's generic one, or llama.cpp's
        # ``exceed_context_size_error``.
        self.context_error_type: str = "BadRequestError"
        # A recall limit: prompts above it get a 200 WITHOUT the needle echo — a
        # model whose recall fades before its window ends (measured on gemma).
        self.recall_limit_tokens: int | None = None
        self.first_chunk_delay_s: float = 0.0
        self.strict_replay: bool = False
        # How the context check counts a prompt; a test modelling a real
        # tokenizer (one token per CJK character) swaps it.
        self.count_tokens: Callable[[list[dict[str, Any]]], int] = est_prompt_tokens
        # What one picture costs in the usage the fake reports.
        self.picture_tokens: int = IMAGE_TOKEN_ESTIMATE
        self.requests: list[httpx.Request] = []
        self._scripted: deque[dict[str, str]] = deque()
        self._scripted_streams: deque[dict[str, Any]] = deque()
        self._seen: dict[tuple[Any, ...], int] = {}

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._respond)

    async def _respond(self, request: httpx.Request) -> httpx.Response:
        # Async wrapper so ``delay_s`` can park a request; ``_handle`` stays
        # synchronous because suites subclass and override it. M8.10: the
        # body arrives as a stream; read it so ``.content`` works below.
        await request.aread()
        if self.delay_s > 0 and request.url.path.endswith("/v1/chat/completions"):
            await asyncio.sleep(self.delay_s)
        spec = self.reasoning_policy.tools if self.reasoning_policy is not None else None
        if spec is not None and spec.delay_s > 0 and b'"tools"' in request.content:
            await asyncio.sleep(spec.delay_s)
        pictures = self.reasoning_policy.pictures if self.reasoning_policy is not None else None
        if pictures is not None and pictures.delay_s > 0 and _tool_pictures(request.content):
            await asyncio.sleep(pictures.delay_s)
        if self.models_delay_s > 0 and request.url.path.endswith("/v1/models"):
            read = (request.extensions.get("timeout") or {}).get("read")
            if read is not None and self.models_delay_s > read:
                # A real transport gives up at the read timeout, not at the
                # engine's pace: the request is recorded (it reached the
                # host) and fails as httpx would.
                await asyncio.sleep(read)
                self.requests.append(request)
                raise httpx.ReadTimeout("scripted slow listing", request=request)
            await asyncio.sleep(self.models_delay_s)
        return self._handle(request)

    def script(self, content: str, finish_reason: str = "stop") -> None:
        """Queue the next NON-streaming completion. Unscripted requests get
        content 'ok'."""
        self._scripted.append({"content": content, "finish_reason": finish_reason})

    def script_stream(
        self,
        deltas: Sequence[StreamDelta],
        finish_reason: str | None = "stop",
        *,
        disconnect_after: int | None = None,
        timeout_after: int | None = None,
        completion_tokens: int | None = None,
        done_frame: bool = True,
        first_delay_s: float | None = None,
    ) -> None:
        """Queue the next STREAMED completion (a ``stream: true`` request).

        Each delta becomes one SSE ``data:`` chunk carrying it under
        ``choices[0].delta``; an ``asyncio.Event`` delta instead PAUSES the
        stream (mid-stream, before the next chunk) until the test sets it —
        the hanging-upstream hook for cancel tests. The wire shape mirrors
        real engines: a leading role-only chunk, then the deltas, then an
        empty-delta chunk carrying ``finish_reason``, then ``data: [DONE]``.
        ``disconnect_after=N`` kills the transport after N whole SSE chunks
        (0 = before anything arrives; the role chunk counts, Event pauses do
        not) — the mid-stream-disconnect failure mode. ``timeout_after=N`` is
        its idle-gap twin: an ``httpx.ReadTimeout`` instead, the way the
        client's read timeout fires between chunks. Unscripted streamed
        requests get a single content delta 'ok'. ``finish_reason=None``
        sends no finish chunk and ``done_frame=False`` no ``[DONE]`` — a
        stream that just ends; ``completion_tokens`` is the usage chunk's
        count (1 when not given); ``first_delay_s`` parks this stream before
        its first frame (``first_chunk_delay_s`` for one request).
        """
        self._scripted_streams.append(
            {
                "deltas": list(deltas),
                "finish_reason": finish_reason,
                "disconnect_after": disconnect_after,
                "timeout_after": timeout_after,
                "completion_tokens": completion_tokens,
                "done_frame": done_frame,
                "first_delay_s": first_delay_s,
            }
        )

    def last_body(self) -> dict[str, Any]:
        """JSON body of the most recent recorded request."""
        return json.loads(self.requests[-1].content.decode())

    def completion_bodies(self) -> list[dict[str, Any]]:
        """JSON bodies of the recorded chat-completion POSTs, in order."""
        return [
            json.loads(r.content.decode())
            for r in self.requests
            if r.method == "POST" and r.url.path.endswith("/v1/chat/completions")
        ]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise self.down_exc("fake endpoint is down", request=request)
        path = request.url.path
        if request.method == "GET" and path.endswith("/v1/models"):
            if self.models_status is not None or self.models_body is not None:
                body = self.models_body
                if body is None:
                    body = {"error": {"message": "scripted models failure"}}
                return httpx.Response(self.models_status or 200, json=body)
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [{"id": m, "object": "model"} for m in self.models],
                },
            )
        if request.method == "POST" and path.endswith("/v1/chat/completions"):
            if self.fail_status is not None:
                body = self.fail_body
                if body is None:
                    body = {"error": {"message": "scripted failure"}}
                return httpx.Response(self.fail_status, json=body)
            body = json.loads(request.content.decode())
            if not self.accept_images and _carries_image(body):
                return httpx.Response(
                    self.reject_images_status,
                    json={"error": {"message": "image input is not supported"}},
                )
            if self.reject_when is not None and (status := self.reject_when(body)) is not None:
                if isinstance(status, tuple):  # (status, body): an engine's own words
                    return httpx.Response(status[0], json=status[1])
                return httpx.Response(status, json={"error": {"message": "rejected by predicate"}})
            if self.strict_replay and not _replay_ok(body):
                return httpx.Response(
                    400, json={"error": {"message": "invalid tool call in the history"}}
                )
            if self.max_context_tokens is not None:
                prompt_tokens = self.count_tokens(body.get("messages", []))
                if prompt_tokens > self.max_context_tokens:
                    return self._context_rejection(body, prompt_tokens)
            if body.get("stream"):
                return self._stream_response(body)
            return self._completion_response(body)
        return httpx.Response(404, json={"error": {"message": "no such fake route"}})

    def _context_rejection(self, body: dict[str, Any], prompt_tokens: int) -> httpx.Response:
        """vLLM's 400 for a prompt over the window. The probe reads nothing
        from the wording (it once parsed a window from it); the message is
        realistic so the scrubbed detail in a step looks like production."""
        cap = next(
            (body[name] for name in self.honoured_cap_params if isinstance(body.get(name), int)),
            0,
        )
        limit = self.max_context_tokens
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": (
                        "prompt too long for this model"
                        if not self.context_error_names_limit
                        else f"This model's maximum context length is {limit} tokens. However, you "
                        f"requested {prompt_tokens + cap} tokens ({prompt_tokens} in the "
                        f"messages, {cap} in the completion). Please reduce the length of the "
                        "messages or completion."
                    ),
                    "type": self.context_error_type,
                    "param": None,
                    "code": 400,
                }
            },
        )

    def _default_content(self, body: dict[str, Any]) -> str:
        """'ok', or the needle a probe prompt asks to have echoed (unless
        ``truncate_head`` models an engine that never saw it)."""
        dropped = self.truncate_head or (
            self.recall_limit_tokens is not None
            and est_prompt_tokens(body.get("messages", [])) > self.recall_limit_tokens
        )
        if not dropped:
            match = _NEEDLE_RE.search(_last_user_prompt(body))
            if match:
                return match.group(1)
        return "ok"

    # --- the reasoning policy ----------------------------------------------------

    def _policy_reply(self, body: dict[str, Any]) -> _Reply:
        policy = self.reasoning_policy
        assert policy is not None
        form = _form_of(body)
        spec: FormSpec | int | tuple[int, int] = policy.forms.get(
            form, policy.forms.get("plain", 0)
        )
        prompt = _last_user_prompt(body)
        image = _image_url(body)
        messages = body.get("messages", [])
        turn = sum(1 for m in messages if m.get("role") == "assistant")
        replayed = any(
            m.get("role") == "assistant" and m.get("reasoning_content") for m in messages
        )
        # A condition = everything that changes the model's context; its first
        # request is the cold one, every repeat warm.
        image_key = hashlib.sha1(image.encode()).hexdigest() if image else None
        key = (form, prompt, turn, replayed, image_key)
        seen = self._seen.get(key, 0)
        self._seen[key] = seen + 1
        warm = seen > 0
        if isinstance(spec, Reject):
            return _Reply(spec.status, "", "", "stop")
        if policy.series is not None and prompt in policy.series_prompts:
            series = policy.series["resend" if replayed else "content_only"]
            spec = series[min(turn, len(series) - 1)]
        chars = spec[1 if warm else 0] if isinstance(spec, tuple) else int(spec)
        content = policy.content_by_prompt.get(prompt, self._default_content(body))
        if image is not None:
            content = f"{_colour_of(image).capitalize()}." if policy.sees_images else "White."
        reasoning = _filler(chars)
        finish = "stop"
        for name in self.honoured_cap_params:
            cap = body.get(name)
            if isinstance(cap, int) and not isinstance(cap, bool):
                budget = cap * 4
                if len(reasoning) + len(content) > budget:
                    reasoning = reasoning[:budget]
                    content = content[: budget - len(reasoning)]
                    finish = "length"
        ceiling = self.server_ceiling_chars
        if ceiling is not None and len(reasoning) + len(content) > ceiling:
            # The engine's own ceiling: a "length" finish that no cap
            # parameter asked for.
            reasoning = reasoning[:ceiling]
            content = content[: ceiling - len(reasoning)]
            finish = "length"
        if self.finish_reason_override is not None:
            finish = self.finish_reason_override
        return _Reply(None, reasoning, content, finish)

    def _policy_message(self, reply: _Reply) -> dict[str, Any]:
        policy = self.reasoning_policy
        assert policy is not None
        message: dict[str, Any] = {"role": "assistant", "content": reply.content}
        if reply.reasoning and policy.channel == "inline":
            message["content"] = f"<think>{reply.reasoning}</think>{reply.content}"
        elif reply.reasoning:
            message[policy.channel] = reply.reasoning
        return message

    def _policy_deltas(self, reply: _Reply) -> list[StreamDelta]:
        policy = self.reasoning_policy
        assert policy is not None
        deltas: list[StreamDelta] = []
        if reply.reasoning and policy.channel == "inline":
            # Two deltas so the relay's tag buffering is exercised.
            deltas.append("<think>" + reply.reasoning)
            deltas.append("</think>" + reply.content)
            return deltas
        if reply.reasoning:
            deltas.append({policy.channel: reply.reasoning})
        if reply.content:
            deltas.append(reply.content)
        return deltas

    # --- responses ---------------------------------------------------------------

    def _prompt_tokens(self, body: dict[str, Any]) -> int:
        """What an engine counts: the messages (each picture at
        ``picture_tokens``), and the tools block when sent."""
        tools = body.get("tools")
        extra = len(json.dumps(tools, sort_keys=True)) // 4 if tools else 0
        messages = body.get("messages", [])
        return max(1, est_prompt_tokens(messages, picture_tokens=self.picture_tokens) + extra)

    def _usage(self, prompt_tokens: int, completion_tokens: int) -> dict[str, Any]:
        usage: dict[str, Any] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
        if self.usage_extra is not None:
            usage.update(self.usage_extra)
        return usage

    def _completion_response(self, body: dict[str, Any]) -> httpx.Response:
        completion_tokens: int | None = None
        if self._scripted:
            turn = self._scripted.popleft()
            message: dict[str, Any] = {"role": "assistant", "content": turn["content"]}
            finish_reason = turn["finish_reason"]
        elif self.reasoning_policy is not None:
            reply = self._policy_reply(body)
            if reply.status is not None:
                return httpx.Response(
                    reply.status, json={"error": {"message": "form rejected by policy"}}
                )
            message = self._policy_message(reply)
            finish_reason = reply.finish_reason
            completion_tokens = max(1, (len(reply.reasoning) + len(reply.content)) // 4)
        else:
            message = {"role": "assistant", "content": self._default_content(body)}
            finish_reason = "stop"
        if completion_tokens is None:
            completion_tokens = max(1, len(str(message.get("content") or "")) // 4)
        prompt_tokens = self._prompt_tokens(body)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "model": body.get("model", "fake"),
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                "usage": self._usage(prompt_tokens, completion_tokens),
            },
        )

    def _tools_reply(
        self, body: dict[str, Any], spec: ToolsSpec
    ) -> dict[str, Any] | httpx.Response:
        """The scripted stream for a request carrying tools (``ToolsSpec``)."""
        if spec.reject is not None:
            return httpx.Response(
                spec.reject, json=spec.reject_body or {"error": {"message": "tools refused"}}
            )
        cap = next(
            (body[name] for name in self.honoured_cap_params if isinstance(body.get(name), int)),
            None,
        )
        def below(least: int | None) -> bool:
            return least is not None and cap is not None and cap < least

        short = below(spec.min_cap)
        messages = body.get("messages", [])
        last = messages[-1] if messages else {}
        if last.get("role") == "tool" and isinstance(last.get("content"), list):
            return self._pictures_reply(body, last["content"], below)
        if messages and messages[-1].get("role") == "tool":
            if spec.mode == "no_answer":
                return {"deltas": ["I could not find it."], "finish_reason": "stop"}
            if below(spec.answer_min_cap):
                return {"deltas": ["Let me see"], "finish_reason": "length"}
            return {"deltas": [str(messages[-1].get("content") or "")], "finish_reason": "stop"}
        if spec.mode == "prose":
            return {"deltas": ["The code word is probably blue."], "finish_reason": "stop"}
        name = spec.name or str(((body["tools"][0] or {}).get("function") or {}).get("name") or "")
        arguments = '{"reason": ' if spec.mode == "bad_args" else '{"reason": "to answer"}'
        fragments = [arguments[:8], arguments[8:]] if spec.split_args else [arguments]
        deltas: list[StreamDelta] = []
        for number, fragment in enumerate(fragments):
            call: dict[str, Any] = {"index": 0, "function": {"arguments": fragment}}
            if number == 0:
                call["type"] = "function"
                call["function"]["name"] = name
                if spec.call_id is not None:
                    call["id"] = spec.call_id
            deltas.append({"tool_calls": [call]})
        finish = {"stop_finish": "stop", "cut": "length"}.get(spec.mode, "tool_calls")
        return {"deltas": deltas, "finish_reason": "length" if short else finish}

    def _pictures_reply(
        self, body: dict[str, Any], parts: list[Any], below: Callable[[int | None], bool]
    ) -> dict[str, Any] | httpx.Response:
        """The answer to a tool result carrying pictures (``PicturesSpec``)."""
        assert self.reasoning_policy is not None
        spec = self.reasoning_policy.pictures
        if spec.reject is not None:
            return httpx.Response(
                spec.reject, json=spec.reject_body or {"error": {"message": "pictures refused"}}
            )
        if below(spec.min_cap):
            return {"deltas": ["Let me look"], "finish_reason": "length", "no_usage": spec.no_usage}
        urls = [
            str((part.get("image_url") or {}).get("url") or "")
            for part in parts
            if isinstance(part, dict) and part.get("type") == "image_url"
        ]
        if not spec.sees or _form_of(body) in spec.blind_forms:
            text = "White."
        else:
            seen = urls[:1] if spec.first_only else urls
            colours = [colour for url in seen for colour in _picture_colours(url)]
            if spec.swapped:
                colours.reverse()
            text = (", ".join(colours) + ".").capitalize()
        return {"deltas": [text], "finish_reason": "stop", "no_usage": spec.no_usage}

    def _collected(self, body: dict[str, Any]) -> bool:
        """A request read whole (``upstream.chat_completion``), which
        ``script`` answers: a summary's, or in a test without an app any."""
        last = str(body["messages"][-1].get("content"))
        return SUMMARY_INSTRUCTION[:40] in last or not self._scripted_streams

    def _stream_response(self, body: dict[str, Any]) -> httpx.Response:
        completion_tokens = 1
        spec = self.reasoning_policy.tools if self.reasoning_policy is not None else None
        usage_off = False
        if not self._scripted_streams and spec is not None and body.get("tools"):
            reply = self._tools_reply(body, spec)
            if isinstance(reply, httpx.Response):
                return reply
            usage_off = bool(reply.pop("no_usage", spec.no_usage))
            self._scripted_streams.appendleft(
                {**reply, "disconnect_after": None, "completion_tokens": None}
            )
        if self._scripted and self._collected(body):
            whole = self._scripted.popleft()
            scripted = {
                "deltas": [whole["content"]] if whole["content"] else [],
                "finish_reason": whole["finish_reason"],
                "disconnect_after": None,
            }
            completion_tokens = max(1, len(whole["content"]) // 4)
        elif self._scripted_streams:
            scripted = self._scripted_streams.popleft()
            if scripted.get("completion_tokens") is not None:
                completion_tokens = scripted["completion_tokens"]
        elif self.reasoning_policy is not None:
            reply = self._policy_reply(body)
            if reply.status is not None:
                return httpx.Response(
                    reply.status, json={"error": {"message": "form rejected by policy"}}
                )
            scripted = {
                "deltas": self._policy_deltas(reply),
                "finish_reason": reply.finish_reason,
                "disconnect_after": None,
            }
            completion_tokens = max(1, (len(reply.reasoning) + len(reply.content)) // 4)
        else:
            scripted = {
                "deltas": [self._default_content(body)],
                "finish_reason": "stop",
                "disconnect_after": None,
            }

        def chunk(payload: dict[str, Any]) -> bytes:
            frame = {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "model": body.get("model", "fake"),
                "choices": [{"index": 0, **payload}],
            }
            return b"data: " + json.dumps(frame).encode() + b"\n\n"

        chunks: list[bytes | asyncio.Event] = [
            chunk({"delta": {"role": "assistant"}, "finish_reason": None})
        ]
        for delta in scripted["deltas"]:
            if isinstance(delta, asyncio.Event):
                chunks.append(delta)
                continue
            if isinstance(delta, dict) and RAW_FRAME in delta:
                chunks.append(b"data: " + json.dumps(delta[RAW_FRAME]).encode() + b"\n\n")
                continue
            fields = {"content": delta} if isinstance(delta, str) else delta
            chunks.append(chunk({"delta": fields, "finish_reason": None}))
        if scripted["finish_reason"] is not None:
            chunks.append(chunk({"delta": {}, "finish_reason": scripted["finish_reason"]}))
        # The usage chunk arrives only when stream_options asked for it (the
        # wizard's usage step does; since M4 a send does when the endpoint's
        # send_include_usage is set) and ``stream_usage`` is on — the OpenAI
        # shape: a final chunk with empty choices.
        asked = bool((body.get("stream_options") or {}).get("include_usage"))
        if not usage_off and ((self.stream_usage and asked) or self.stream_usage_unsolicited):
            prompt_tokens = self._prompt_tokens(body)
            frame = {
                "id": "chatcmpl-fake",
                "object": "chat.completion.chunk",
                "model": body.get("model", "fake"),
                "choices": [],
                "usage": self._usage(prompt_tokens, completion_tokens),
            }
            chunks.append(b"data: " + json.dumps(frame).encode() + b"\n\n")
        if scripted.get("done_frame", True):
            chunks.append(b"data: [DONE]\n\n")
        fail_after, fail_exc = scripted["disconnect_after"], httpx.ReadError
        if scripted.get("timeout_after") is not None:
            fail_after, fail_exc = scripted["timeout_after"], httpx.ReadTimeout
        delay = scripted.get("first_delay_s")
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=_SSEStream(
                chunks, fail_after, fail_exc, self.first_chunk_delay_s if delay is None else delay
            ),
        )
