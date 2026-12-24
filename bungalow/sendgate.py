"""Admission by attachment bytes for sends and compactions (M8.9, M8.10).
A send re-reads every image and PDF page of its conversation and encodes
them into the request body, so an image-heavy send costs memory for as
long as its reply runs. The gate bounds how much of that runs at once: a
budget (``bungalow.limits.send_budget`` — the container's memory less the
fixed envelope of uploads, decodes and renders, refreshed on each
acquire), an in-flight sum of admitted weights, and a queue of waiters.

M8.10: nothing heavier than the budget is ever admitted — ``acquire``
raises ``OverBudget`` and the routes refuse the send (422) or, for a
compaction, send the images as notes; before, an oversized send "ran
alone", which a single conversation could turn into an OOM kill inside
the model's context window. Admission is fair rather than strictly FIFO:
a waiter that fits goes while a heavier one ahead of it waits, until that
head has waited ``HEAD_PRIORITY_AFTER_S`` — then nothing jumps it, so a
heavy send is never starved by a stream of light ones. Zero weight (a
text-only conversation) never waits and never counts.

A person's sends and compactions come before automatic turns (``acquire(…,
automatic=True)``): an automatic waiter is admitted only while no person's
waiter is queued, and is never the aged head a person's send waits behind
(the head rule applies among automatic waiters alone). A person may still
wait for the seconds an automatic send already admitted holds its weight.

What a send holds, and for how long, is measured (M8.10, 8 × 16.8 MB
images = 134 MB stored): resident memory peaks at 1.7× the stored bytes
while the history is assembled and the body goes out, and is back at idle
within two seconds of the request being sent — the encoder streams the
body part by part and drops the messages behind it, the client keeps only
a text-only shape for scrubbing an error, and glibc returns the freed
blocks (the malloc thresholds in the Dockerfile). So a send holds its
weight from admission until the response is OPEN (the first event), a
matter of seconds, not for the whole reply; a compaction's non-streamed
request holds it until the call returns."""

import asyncio
import time
from collections import deque
from typing import Any, NamedTuple

from bungalow import limits, memory
from bungalow.log import logger

WEIGHT_FACTOR = limits.WEIGHT_FACTOR
# A wait longer than this earns the reader a notice.
NOTICE_AFTER_S = 1.0
# A head that has waited this long is next whatever fits behind it.
HEAD_PRIORITY_AFTER_S = 10.0
# M8.14: a wait line for each wait before the first token, each true of its
# own wait and promising no queue position. At this gate nothing has left
# yet (the model may be idle; the send ahead may be the reader's own other
# tab), so "another message". At the model the client knows only "request
# out, nothing back": a long conversation's own prefill and other requests
# — Bungalow's or another client's — are indistinguishable, so both are
# offered and neither asserted.
QUEUED_NOTICE = {
    "code": "queued",
    "detail": "Waiting to send — another large message is going out first.",
}
MODEL_PENDING_NOTICE = {
    "code": "model_pending",
    "detail": (
        "Waiting for the model to start. This can take a while on a long conversation,"
        " or when it's handling other requests."
    ),
}
# A request out for this long with no first event earns the same line.
MODEL_PENDING_AFTER_S = 4.0
# The same two waits before a later step of a reply that uses tools: the
# reply is under way, so "continue", never "start" or "send".
CONTINUE_DETAILS = {
    "queued": "Waiting to continue — another large message is going out first.",
    "model_pending": (
        "Waiting for the model to continue. This can take a while on a long conversation,"
        " or when it's handling other requests."
    ),
}


def wait_notice(notice: dict[str, str], step: int) -> dict[str, Any]:
    """The wait line before request ``step`` of a reply (1 = its first):
    from the second on it carries ``step`` and the continue wording."""
    if step < 2:
        return dict(notice)
    return {**notice, "detail": CONTINUE_DETAILS[notice["code"]], "step": step}


def weight_of(attachment_bytes: int) -> int:
    return attachment_bytes * WEIGHT_FACTOR


class OverBudget(Exception):
    """``weight`` exceeds the whole budget: it can never be admitted."""

    def __init__(self, weight: int, budget: int) -> None:
        super().__init__(f"weight {weight} exceeds the send budget {budget}")
        self.weight = weight
        self.budget = budget


class _Waiter(NamedTuple):
    weight: int
    future: asyncio.Future[None]
    since: float
    automatic: bool


class SendGate:
    def __init__(self) -> None:
        self.in_flight = 0
        self._waiters: deque[_Waiter] = deque()

    def budget(self) -> int:
        limit, _ = memory.limit_bytes()
        return limits.send_budget(limit, limits.upload_mb_in_force(limit))

    def max_image_bytes(self) -> int:
        """The most stored image bytes one conversation may carry into a send."""
        return self.budget() // WEIGHT_FACTOR

    def _fits(self, weight: int) -> bool:
        return self.in_flight + weight <= self.budget()

    def _users_waiting(self) -> bool:
        return any(not waiter.automatic for waiter in self._waiters)

    def _wake(self) -> None:
        """Admit every person's waiter that fits, in order; one that does
        not fit is passed over unless it is the first person's waiter and
        has waited long enough to be next — then nothing behind it goes.
        Only once no person's waiter is left do the automatic ones get the
        same pass among themselves. A future already done (cancelled) is a
        corpse: dropped, never a blocker."""
        now = time.monotonic()
        budget = self.budget()
        index = 0
        while index < len(self._waiters):
            waiter = self._waiters[index]
            if waiter.future.done():
                del self._waiters[index]
                continue
            if waiter.weight > budget:
                # The budget shrank under a queued send (a raised upload cap,
                # a downsized container): it can never fit, and as an aged
                # head it would block every send behind it.
                del self._waiters[index]
                waiter.future.set_exception(OverBudget(waiter.weight, budget))
                continue
            index += 1
        for automatic in (False, True):
            if automatic and self._users_waiting():
                return
            head = True
            index = 0
            while index < len(self._waiters):
                waiter = self._waiters[index]
                if waiter.automatic is not automatic:
                    index += 1
                    continue
                if self._fits(waiter.weight):
                    del self._waiters[index]
                    self.in_flight += waiter.weight
                    waiter.future.set_result(None)
                    continue
                if head and now - waiter.since >= HEAD_PRIORITY_AFTER_S:
                    return
                head = False
                index += 1

    async def acquire(self, weight: int, *, automatic: bool = False) -> float:
        """Admit ``weight``; returns the seconds waited (0.0 when admitted at
        once). Raises ``OverBudget`` for a weight the budget can never hold —
        at once, or from the queue when the budget shrinks under it.
        Cancelled while waiting: nothing is held afterwards. ``automatic``
        for every request of an automatic turn: it queues behind every
        person's waiter (see the module docstring)."""
        if weight <= 0:
            return 0.0
        budget = self.budget()
        if weight > budget:
            raise OverBudget(weight, budget)
        if not self._waiters and self._fits(weight):
            self.in_flight += weight
            return 0.0
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        started = time.monotonic()
        self._waiters.append(_Waiter(weight, future, started, automatic))
        self._wake()
        if future.done():
            future.result()  # admitted, or OverBudget from a shrunk budget
            return 0.0
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled() and future.exception() is None:
                # Admitted and cancelled in the same tick: give it back.
                self.in_flight -= weight
            else:
                self._waiters = deque(
                    waiter for waiter in self._waiters if waiter.future is not future
                )
            self._wake()
            raise
        return time.monotonic() - started

    def release(self, weight: int) -> None:
        if weight <= 0:
            return
        if weight > self.in_flight:
            # A double release would otherwise skew every later admission
            # for the process's life; clamp, and say so.
            logger.warning("send gate over-released by %d bytes", weight - self.in_flight)
        self.in_flight = max(0, self.in_flight - weight)
        self._wake()


gate = SendGate()
