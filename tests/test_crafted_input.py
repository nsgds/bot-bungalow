"""Input made to be slow or large: text whose handling used to grow with the
square of its length, and pictures whose cost their declared size hides. Each
is measured against a bound far above what a slow machine needs and far below
what the old code took."""

import asyncio
import io
import re
import struct
import threading
import time
import unicodedata
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
from conftest import seed_model
from fastapi import FastAPI
from PIL import Image, ImageFile
from test_attachments import upload

from bungalow import attachments, encryption, filestore, gates, mail
from bungalow.routes import attachments as routes

GRAVE, BELOW = "\u0301", "\u0316"


def quick(limit: float = 1.0):
    class Timed:
        def __enter__(self) -> None:
            self.start = time.perf_counter()

        def __exit__(self, *_: object) -> None:
            assert time.perf_counter() - self.start < limit

    return Timed()


@pytest.mark.parametrize(
    "text",
    ["<" + "_" * 64_000, "<a" + "_a" * 32_000, "<a:" * 21_000, "</" + "a." * 32_000],
)
def test_a_name_that_never_closes_is_read_once(text: str) -> None:
    with quick():
        assert mail.neutralize_markers(text) == text


@pytest.mark.parametrize(
    "tag", ["start_of_turn", "/tool_call", "a.b-c_d", "ns:tag", "_x_", "a__b", "SPECIAL_11", "é_x"]
)
def test_the_tags_it_catches_are_the_same(tag: str) -> None:
    caught = re.match(r"/?[A-Za-z_]", tag) is not None
    assert (mail.neutralize_markers(f"<{tag}>") != f"<{tag}>") is caught


def test_ordinary_text_is_normalised_as_ever() -> None:
    for text in ("cafe" + GRAVE, "Vie\u0323\u0302t", "a" + GRAVE * filestore.MARKS_MAX):
        assert filestore.normal(text) == unicodedata.normalize("NFC", text)


def test_a_line_of_marks_is_left_alone_and_only_it() -> None:
    marks = GRAVE * 200_000 + BELOW * 200_000
    with quick():
        assert filestore.normal(f"cafe{GRAVE}\n{marks}\ncafe{GRAVE}") == f"café\n{marks}\ncafé"


def test_a_search_over_marks_ends_and_still_finds_the_rest(tmp_path) -> None:
    path = tmp_path / "f"
    path.write_text(f"cafe{GRAVE} one\n{GRAVE * 250_000}{BELOW * 250_000}\ncafé two\n")
    source = filestore.SearchSource("f.txt", path, "utf-8")
    with quick():
        result = filestore.search_text(
            [source], "café", max_bytes=1 << 30, deadline=time.monotonic() + 30,
            max_matches=10, per_file=10, cancel=threading.Event(),
        )
    assert [match.line for match in result.matches] == [1, 3]


def test_names_addresses_and_passwords_are_bounded_before_any_work() -> None:
    marks = "x" + (GRAVE + BELOW) * 100_000
    with quick():
        with pytest.raises(filestore.InvalidName, match="too_long"):
            filestore.clean_name(marks)
        assert mail._number(marks) is None
        with pytest.raises(Exception, match="password_length"):
            encryption.checked_password(marks)
    assert filestore.clean_name("cafe" + GRAVE) == "café"


def progressive(scans: int, size: tuple[int, int] = (64, 64)) -> bytes:
    out = io.BytesIO()
    Image.effect_noise(size, 40).convert("RGB").save(out, "JPEG", progressive=True)
    data = out.getvalue()
    first = data.index(b"\xff\xda")
    end = min(
        at for at in (data.find(b"\xff\xda", first + 2), data.find(b"\xff\xc4", first)) if at > 0
    )
    have = data.count(b"\xff\xda")
    return data[:first] + data[first:end] * (scans - have) + data[first:]


async def test_a_jpeg_of_too_many_scans_is_refused_undecoded(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app, vision=1)
    allowed = progressive(attachments.MAX_JPEG_SCANS)
    assert allowed.count(b"\xff\xda") == attachments.MAX_JPEG_SCANS
    assert (await upload(client, allowed)).status_code == 201
    bomb = progressive(2_000)
    monkeypatch.setattr(ImageFile.ImageFile, "load", lambda *_: pytest.fail("decoded"))
    refused = await upload(client, bomb)
    assert (refused.status_code, refused.json()["detail"]) == (413, attachments.UNSAFE_IMAGE)


def segment(filler: bytes) -> bytes:
    return b"\xff\xef" + (len(filler) + 2).to_bytes(2, "big") + filler


@pytest.mark.parametrize("where", ["after the picture", "in its metadata", "split by a chunk"])
async def test_a_jpeg_with_other_data_in_it_is_an_ordinary_picture(
    app: FastAPI, client: httpx.AsyncClient, where: str
) -> None:
    """A phone's motion photo has megabytes of video behind the picture, and
    metadata may hold any bytes."""
    await seed_model(app, vision=1)
    picture = progressive(10)
    if where == "after the picture":
        data = picture + b"\xff\xda\x00" * 2_000_000
    elif where == "in its metadata":
        data = picture[:2] + segment(b"\xff\xda" * 30_000) * 4 + picture[2:]
    else:
        data = progressive(12, (1_500, 1_500))
    assert (await upload(client, data)).status_code == 201


@pytest.mark.parametrize(
    "between",
    [b"\0", b"abc", b"\xff\xff\xff", b"\xff\0", b"\xff\xd3", b"\xff\xfe\0\x03x\0"],
)
def test_nothing_between_scans_hides_them(between: bytes) -> None:
    """The decoder steps over stray bytes and goes on; so must the count."""
    plain = progressive(10)
    first = plain.index(b"\xff\xda")
    scan = plain[first : plain.index(b"\xff\xc4", first)]
    data = plain[:first] + (between + scan) * 200 + plain[first:]
    with pytest.raises(attachments.ImageTooLarge):
        attachments.sniff_and_process(data, max_dim=2048)


def test_a_file_of_nothing_but_segments_is_refused_at_once() -> None:
    data = b"\xff\xd8" + b"\xff\xe0\0\x02" * 5_000_000
    with quick():
        assert attachments._jpeg_scans(io.BytesIO(data), 50) == 51


@pytest.mark.parametrize("behind", [b"", b"x" * 100_000])
def test_scans_are_counted_exactly(behind: bytes) -> None:
    for scans in (10, 11, 40):
        data = progressive(scans, (900, 900)) + behind
        assert attachments._jpeg_scans(io.BytesIO(data), 1_000) == scans


def tiled(side: int) -> bytes:
    """A 16-pixel grey TIFF whose one tile claims ``side`` by ``side``."""
    tags = {256: 16, 257: 16, 258: 8, 259: 1, 262: 1, 277: 1, 322: side, 323: side}
    tags |= {324: 8, 325: 256}
    head = b"II*\0" + struct.pack("<I", 8 + 256) + bytes(256)
    rows = b"".join(struct.pack("<HHII", tag, 4, 1, value) for tag, value in tags.items())
    return head + struct.pack("<H", len(tags)) + rows + bytes(4)


async def test_a_tiff_whose_tile_is_past_the_pixel_cap_is_refused(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    await seed_model(app, vision=1)
    refused = await upload(client, tiled(20_480))
    assert (refused.status_code, refused.json()["detail"]) == (413, attachments.UNSAFE_IMAGE)
    assert (await upload(client, tiled(16))).status_code == 201


async def reached(count: Callable[[], int], wanted: int) -> None:
    """Wait for ``wanted`` however slow the machine, then long enough to see
    one too many."""
    async with asyncio.timeout(20):
        while count() < wanted:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.2)


async def test_only_so_many_uploads_are_in_memory_until_they_are_stored(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    real, go = routes._store_upload, asyncio.Event()
    held = 0
    most = 0

    async def storing(*args):
        nonlocal held, most
        held += 1
        most = max(most, held)
        await go.wait()
        try:
            return await real(*args)
        finally:
            held -= 1

    monkeypatch.setattr(routes, "_store_upload", storing)
    sent = [
        asyncio.create_task(upload(client, b"text", uid=f"user{n % 6}")) for n in range(12)
    ]
    await reached(lambda: held, routes.UPLOAD_CONCURRENCY)
    assert held == routes.UPLOAD_CONCURRENCY
    go.set()
    assert {(await task).status_code for task in sent} == {201}
    assert most == routes.UPLOAD_CONCURRENCY


async def test_a_wait_for_a_place_ends(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    monkeypatch.setattr(routes, "UPLOAD_WAIT_S", 0.05)
    gate = app.state.upload_gate = asyncio.Semaphore(1)
    await gate.acquire()
    refused = await upload(client, b"text")
    assert refused.status_code == 503 and "busy" in refused.json()["detail"]
    gate.release()
    assert (await upload(client, b"text")).status_code == 201


async def test_a_trickled_body_gives_its_place_up(monkeypatch: pytest.MonkeyPatch) -> None:
    class Trickle:
        async def stream(self) -> AsyncIterator[bytes]:
            while True:
                await asyncio.sleep(0.02)
                yield b"x"

    monkeypatch.setattr(gates, "FLOOR_GRACE_S", 0.1)
    body = gates.bounded_stream(Trickle(), 10_000, 5.0, floor_bps=1024)  # type: ignore[arg-type]
    with pytest.raises(gates.BodyStalled):
        async for _ in body:
            pass


async def test_control_one_person_never_holds_two_places(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_model(app)
    real, go, held = routes._store_upload, asyncio.Event(), []

    async def storing(*args):
        held.append(args[2])
        await go.wait()
        return await real(*args)

    monkeypatch.setattr(routes, "_store_upload", storing)
    sent = [asyncio.create_task(upload(client, b"text")) for _ in range(4)]
    other = asyncio.create_task(upload(client, b"text", uid="bob"))
    await reached(lambda: len(held), 2)
    assert sorted(held) == ["alice", "bob"]
    go.set()
    assert {(await task).status_code for task in [*sent, other]} == {201}
