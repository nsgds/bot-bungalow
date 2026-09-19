"""Hand-built PDFs for the M8.6 tests: no library writes them, so the tests
prove the renderer against files whose every byte is known. ``simple_pdf``
makes N Letter pages each with one line of text in the base-14 Helvetica;
``encrypted_pdf`` wraps one page in the standard security handler (RC4
40-bit, revision 2, a user password) so pdfium asks for a password."""

import hashlib
import io
import random
import struct

from PIL import Image

PAD = bytes.fromhex(
    "28BF4E5E4E758A4164004E56FFFA01082E2E00B6D0683E802F0CA9FE6453697A"
)


def _rc4(key: bytes, data: bytes) -> bytes:
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) & 0xFF
        s[i], s[j] = s[j], s[i]
    out = bytearray()
    i = j = 0
    for byte in data:
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out.append(byte ^ s[(s[i] + s[j]) & 0xFF])
    return bytes(out)


def _assemble(objects: list[bytes], trailer_extra: bytes = b"") -> bytes:
    """Objects 1..n in order; object 1 is the catalog. Builds the xref."""
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R".encode()
        + trailer_extra
        + f" >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


def simple_pdf(pages: int = 1, size: tuple[int, int] = (612, 792)) -> bytes:
    """N pages, each "Page i" in 36 pt Helvetica near the top left."""
    width, height = size
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # the pages node, filled below
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    kids = []
    for index in range(1, pages + 1):
        content = f"BT /F1 36 Tf 72 {height - 108} Td (Page {index}) Tj ET".encode()
        objects.append(
            f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream"
        )
        content_number = len(objects)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}]"
            f" /Resources << /Font << /F1 3 0 R >> >> /Contents {content_number} 0 R >>".encode()
        )
        kids.append(len(objects))
    objects[1] = (
        b"<< /Type /Pages /Kids ["
        + b" ".join(f"{k} 0 R".encode() for k in kids)
        + f"] /Count {pages} >>".encode()
    )
    return _assemble(objects)


def encrypted_pdf() -> bytes:
    """One page, standard security handler R2 (RC4 40-bit), owner password
    "owner", user password "user" — opening without a password fails (an
    EMPTY user password would open silently: pdfium tries it first)."""
    file_id = bytes(range(16))
    permissions = -1  # all allowed
    owner_password, user_password = b"owner", b"user"
    # Algorithm 3.3: the O entry.
    o_key = hashlib.md5((owner_password + PAD)[:32]).digest()[:5]
    o_value = _rc4(o_key, (user_password + PAD)[:32])
    # Algorithm 3.2: the file key.
    key = hashlib.md5(
        (user_password + PAD)[:32] + o_value + struct.pack("<i", permissions) + file_id
    ).digest()[:5]
    # Algorithm 3.4: the U entry.
    u_value = _rc4(key, PAD)

    def object_key(number: int) -> bytes:
        return hashlib.md5(key + struct.pack("<I", number)[:3] + b"\x00\x00").digest()[:10]

    content = b"BT /F1 36 Tf 72 684 Td (Secret) Tj ET"
    encrypted_content = _rc4(object_key(4), content)
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [5 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(encrypted_content)} >>\nstream\n".encode()
        + encrypted_content
        + b"\nendstream",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
            b" /Resources << /Font << /F1 3 0 R >> >> /Contents 4 0 R >>"
        ),
        b"<< /Filter /Standard /V 1 /R 2 /Length 40 /P "
        + str(permissions).encode()
        + b" /O <"
        + o_value.hex().encode()
        + b"> /U <"
        + u_value.hex().encode()
        + b"> >>",
    ]
    identifier = b"<" + file_id.hex().encode() + b">"
    trailer = b" /Encrypt 6 0 R /ID [" + identifier + b" " + identifier + b"]"
    return _assemble(objects, trailer)


def image_pdf(size: tuple[int, int] = (1600, 2000)) -> bytes:
    """One Letter page filled with a noisy JPEG (a scan stand-in): its
    rendering is far too busy for a small PNG, so the worker stores JPEG."""
    rng = random.Random(7)
    image = Image.frombytes(
        "RGB", size, bytes(rng.getrandbits(8) for _ in range(size[0] * size[1] * 3))
    )
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=90)
    jpeg = buffer.getvalue()
    content = b"q 612 0 0 792 0 0 cm /Im1 Do Q"
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
            b" /Resources << /XObject << /Im1 5 0 R >> >> /Contents 4 0 R >>"
        ),
        f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream",
        (
            f"<< /Type /XObject /Subtype /Image /Width {size[0]} /Height {size[1]}"
            f" /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode"
            f" /Length {len(jpeg)} >>\nstream\n"
        ).encode()
        + jpeg
        + b"\nendstream",
    ]
    return _assemble(objects)
