#!/usr/bin/env python3
"""XTC / XTCH container toolbox: verify, rebuild, split, 1-bit fallback.

Spec: XTC-XTG-XTH-XTCH.md
  container header 56 B, metadata 256 B, index entry 16 B,
  page = 22 B header + bitmap.  XTG page = 1 bit/pixel (row major),
  XTH page = two bit planes (column major, columns right to left,
  8 vertical pixels per byte, MSB = top).

Subcommands
  check   PATH...                     structural audit, exit code = bad file count
  info    PATH                        header and index summary
  rebuild SRC DST [--skip --limit --title --page0]
  split   SRC PREFIX [--parts N]      page-exact pieces, same container mark
  to1bit  SRC DST [--dry-run]         XTH pages -> XTG pages, container mark XTC
  selftest                            round trip check on a synthetic book

numpy is used when importable; the fallback path is pure stdlib and slower.
"""
import argparse
import hashlib
import os
import struct
import sys

HDR_SIZE = 56
META_SIZE = 256
PAGE_HDR = 22
MARK_XTCH = b"XTCH"
MARK_XTC = b"XTC\x00"
MARK_XTG = b"XTG\x00"
MARK_XTH = b"XTH\x00"
CONTAINER_MARKS = (MARK_XTCH, MARK_XTC)
PAGE_BPP = {MARK_XTG: 1, MARK_XTH: 2}


def bitmap_size(bpp, w, h):
    """Bytes in the bitmap part of a page."""
    if bpp == 1:
        return ((w + 7) // 8) * h
    return ((w * h + 7) // 8) * 2


class Book:
    """An XTC/XTCH container opened for reading."""

    def __init__(self, path):
        self.path = path
        self.size = os.path.getsize(path)
        with open(path, "rb") as fh:
            self.head = fh.read(HDR_SIZE)
            if len(self.head) < HDR_SIZE:
                raise ValueError("file is shorter than the 56 byte header")
            self.mark = self.head[0:4]
            if self.mark not in CONTAINER_MARKS:
                raise ValueError(f"bad container mark {self.mark!r}")
            self.version, self.page_count = struct.unpack_from("<HH", self.head, 4)
            (self.direction, self.has_meta, self.has_thumb,
             self.has_chapters) = struct.unpack_from("<BBBB", self.head, 8)
            self.current_page = struct.unpack_from("<I", self.head, 12)[0]
            (self.meta_off, self.index_off, self.data_off,
             self.thumb_off, self.chap_off) = struct.unpack_from("<QQQQQ", self.head, 16)
            self.meta = fh.read(META_SIZE) if self.has_meta else b""
            if self.page_count:
                fh.seek(self.index_off)
                raw = fh.read(self.page_count * 16)
                if len(raw) < self.page_count * 16:
                    raise ValueError("index table is truncated")
                self.index = [struct.unpack_from("<QIHH", raw, i * 16)
                              for i in range(self.page_count)]
            else:
                self.index = []

    def title(self):
        if len(self.meta) < META_SIZE:
            return ""
        return self.meta[0:128].split(b"\0")[0].decode("utf-8", "replace")

    def read_page(self, fh, i):
        off, size, _w, _h = self.index[i]
        fh.seek(off)
        blob = fh.read(size)
        if len(blob) != size:
            raise ValueError(f"page {i + 1} cannot be read in full")
        return blob

    def read_all_pages(self):
        with open(self.path, "rb") as fh:
            return [self.read_page(fh, i) for i in range(self.page_count)]


def check(path):
    """Structural audit. Returns (findings, book); no findings means clean."""
    try:
        book = Book(path)
    except (ValueError, OSError) as exc:
        return [str(exc)], None
    issues = []
    if book.page_count == 0:
        issues.append("pageCount is 0")
    if book.has_meta and book.meta_off != HDR_SIZE:
        issues.append(f"metadataOffset={book.meta_off}, writer always uses {HDR_SIZE}")
    if book.has_meta and book.meta_off + META_SIZE > book.size:
        issues.append("metadata block runs past the end of file")
    want_index = HDR_SIZE + (META_SIZE if book.has_meta else 0)
    if book.index_off != want_index:
        issues.append(f"indexOffset={book.index_off}, expected {want_index}")
    want_data = book.index_off + book.page_count * 16
    if book.data_off != want_data:
        issues.append(f"dataOffset={book.data_off}, expected {want_data}")
    if not 1 <= book.current_page <= max(book.page_count, 1):
        issues.append(f"currentPage={book.current_page} is out of range")

    expected = book.data_off
    with open(path, "rb") as fh:
        for i, (off, size, w, h) in enumerate(book.index):
            tag = f"page {i + 1}"
            if off + size > book.size:
                issues.append(f"{tag}: {off}+{size} is past end of file {book.size}")
                continue
            if off != expected:
                issues.append(f"{tag}: offset {off} breaks contiguity, expected {expected}")
            expected = off + size
            blob = book.read_page(fh, i)
            head = blob[:PAGE_HDR]
            bpp = PAGE_BPP.get(head[0:4])
            if bpp is None:
                issues.append(f"{tag}: bad page mark {head[0:4]!r}")
                continue
            pw, ph, mode, comp = struct.unpack_from("<HHBB", head, 4)
            dsize = struct.unpack_from("<I", head, 10)[0]
            md5 = head[14:22]
            want = bitmap_size(bpp, pw, ph)
            if dsize != want:
                issues.append(f"{tag}: dataSize {dsize} != computed {want}")
            if size != PAGE_HDR + dsize:
                issues.append(f"{tag}: index size {size} != header + data {PAGE_HDR + dsize}")
            if (pw, ph) != (w, h):
                issues.append(f"{tag}: index says {w}x{h}, page header says {pw}x{ph}")
            if mode != 0 or comp != 0:
                issues.append(f"{tag}: colorMode={mode} compression={comp}")
            body = blob[PAGE_HDR:]
            if len(body) != dsize:
                issues.append(f"{tag}: body {len(body)} bytes, dataSize says {dsize}")
            if md5 and hashlib.md5(body).digest()[:8] != md5:
                issues.append(f"{tag}: md5 field does not match the page body")
    if expected != book.size:
        issues.append(f"last page ends at {expected} but the file is {book.size} bytes")
    return issues, book


def build_header(mark, page_count, direction, current_page, index_off):
    data_off = index_off + page_count * 16
    head = struct.pack(
        "<I H H B B B B I Q Q Q Q Q",
        struct.unpack("<I", mark)[0], 0x0100, page_count, direction,
        1, 0, 0, current_page, HDR_SIZE, index_off, data_off, 0, 0)
    assert len(head) == HDR_SIZE
    return head, data_off


def build_metadata(template, title):
    """Copy the source metadata block and only swap the title."""
    meta = bytearray(template if len(template) == META_SIZE else b"\0" * META_SIZE)
    raw = title.encode("utf-8")[:127]
    raw = raw.decode("utf-8", "ignore").encode("utf-8")
    meta[0:128] = raw.ljust(128, b"\0")
    return bytes(meta)


def emit(out_path, mark, pages, direction, title, meta_template, current_page=1):
    """Write a container from page blobs (22 byte header + bitmap each)."""
    index_off = HDR_SIZE + META_SIZE
    head, data_off = build_header(mark, len(pages), direction, current_page, index_off)
    entries = bytearray()
    off = data_off
    for blob in pages:
        pw, ph = struct.unpack_from("<HH", blob, 4)
        entries += struct.pack("<QIHH", off, len(blob), pw, ph)
        off += len(blob)
    tmp = out_path + ".part"
    with open(tmp, "wb") as out:
        out.write(head)
        out.write(build_metadata(meta_template, title))
        assert out.tell() == index_off, out.tell()
        out.write(entries)
        assert out.tell() == data_off, out.tell()
        for blob in pages:
            out.write(blob)
    os.replace(tmp, out_path)
    return out_path


def make_page(mark, w, h, body):
    """Page blob with md5 over the bitmap body."""
    head = struct.pack("<IHHBB", struct.unpack("<I", mark)[0], w, h, 0, 0)
    head += struct.pack("<I", len(body))
    head += hashlib.md5(body).digest()[:8]
    assert len(head) == PAGE_HDR
    return head + body


# ---------------------------------------------------------------- 4 level -> 1 bit

def bits_from_plane(buf, count):
    """MSB first unpack of a bitmap plane, padded or trimmed to count bits."""
    out = bytearray(count)
    o = 0
    for byte in buf:
        for sh in range(7, -1, -1):
            if o >= count:
                return out
            out[o] = (byte >> sh) & 1
            o += 1
    return out


def levels_to_row_major_black(p1, p2, w, h):
    """Storage order (column major, right to left) -> row major black flags."""
    total = w * h
    out = bytearray(total)
    for c in range(w):          # c = 0 is the rightmost column
        x = w - 1 - c
        base = c * h
        for y in range(h):
            s = base + y
            value = (p1[s] << 1) | p2[s]
            # Xteink LUT: 0 white, 1 dark gray, 2 light gray, 3 black.
            # 1 bit keeps dark gray and black as ink.
            if value == 1 or value == 3:
                out[y * w + x] = 1
    return out


def page_to_1bit(blob):
    """One page blob: XTH (2 bit) -> XTG (1 bit). Other pages pass through."""
    head = blob[:PAGE_HDR]
    if head[0:4] != MARK_XTH:
        return blob
    w, h = struct.unpack_from("<HH", head, 4)
    total = w * h
    plane_len = (total + 7) // 8
    body = blob[PAGE_HDR:]
    line = (w + 7) // 8          # XTG pads every row to a byte boundary
    try:
        import numpy as np
    except ImportError:
        p1 = bits_from_plane(body[:plane_len], total)
        p2 = bits_from_plane(body[plane_len:plane_len * 2], total)
        flags = levels_to_row_major_black(p1, p2, w, h)
        out = bytearray(line * h)
        for y in range(h):
            base = y * line * 8
            row = y * w
            for x in range(w):
                if flags[row + x]:
                    pos = base + x
                    out[pos // 8] |= 0x80 >> (pos % 8)
        packed = bytes(out)
    else:
        p1 = np.unpackbits(np.frombuffer(body[:plane_len], dtype=np.uint8),
                           bitorder="big")[:total]
        p2 = np.unpackbits(np.frombuffer(body[plane_len:plane_len * 2], dtype=np.uint8),
                           bitorder="big")[:total]
        value = (p1 << 1) | p2
        black = (value == 1) | (value == 3)
        # storage index s = c * h + y with c = 0 at the right edge
        grid = black.reshape(w, h)
        rows = np.zeros((h, line * 8), dtype=np.uint8)
        rows[:, :w] = grid[::-1, :].T.astype(np.uint8)
        packed = np.packbits(rows.reshape(-1), bitorder="big").tobytes()
    return make_page(MARK_XTG, w, h, packed)


# ---------------------------------------------------------------------- commands

def cmd_check(args):
    bad = 0
    for path in args.paths:
        issues, book = check(path)
        name = os.path.basename(path)
        if book is None:
            print(f"NG  {name}: {issues[0]}")
            bad += 1
            continue
        print(f"{'OK ' if not issues else 'NG '}{name}: {book.page_count} pages, "
              f"{book.size} bytes, mark={book.mark!r}, title={book.title()!r}")
        for line in issues[:20]:
            print(f"      - {line}")
        if len(issues) > 20:
            print(f"      ... {len(issues) - 20} more")
        bad += 1 if issues else 0
    print(f"--- {bad} problem file(s)")
    return 1 if bad else 0


def cmd_info(args):
    book = Book(args.path)
    print(f"{book.path}: mark={book.mark!r} version={book.version:#06x} "
          f"pages={book.page_count} direction={book.direction} "
          f"currentPage={book.current_page}")
    print(f"  meta@{book.meta_off} index@{book.index_off} data@{book.data_off} "
          f"size={book.size} title={book.title()!r}")
    if book.index:
        print(f"  first={book.index[0]} second={book.index[1] if len(book.index) > 1 else None} "
              f"last={book.index[-1]}")
    return 0


def cmd_rebuild(args):
    book = Book(args.src)
    pages = book.read_all_pages()[args.skip:][: args.limit]
    if not pages:
        print("nothing to write", file=sys.stderr)
        return 1
    emit(args.dst, book.mark, pages, book.direction,
         args.title or book.title(), book.meta,
         current_page=0 if args.page0 else 1)
    issues, _ = check(args.dst)
    print(f"rebuilt {args.dst}: {len(pages)} pages, {os.path.getsize(args.dst)} bytes, "
          f"{'clean' if not issues else issues}")
    return 0


def cmd_split(args):
    book = Book(args.src)
    pages = book.read_all_pages()
    per = (len(pages) + args.parts - 1) // args.parts
    title = book.title()
    for k in range(args.parts):
        chunk = pages[k * per:(k + 1) * per]
        if not chunk:
            continue
        dst = f"{args.prefix}0{k + 1}.xtch"
        emit(dst, book.mark, chunk, book.direction, f"{title}_p{k + 1}", book.meta)
        issues, _ = check(dst)
        print(f"  {dst}: {len(chunk)} pages, {os.path.getsize(dst)} bytes, "
              f"{'clean' if not issues else issues}")
    return 0


def cmd_to1bit(args):
    book = Book(args.src)
    pages = book.read_all_pages()
    converted = [page_to_1bit(p) for p in pages]
    n1 = sum(1 for p in converted if p[:4] == MARK_XTG)
    print(f"{os.path.basename(book.path)}: {n1}/{len(converted)} pages became 1 bit")
    if args.dry_run:
        total = HDR_SIZE + META_SIZE + len(converted) * 16 + sum(len(p) for p in converted)
        print(f"  would write {len(converted)} pages, page bytes {len(converted[0])}, "
              f"total about {total} bytes (source {book.size})")
        return 0
    emit(args.dst, MARK_XTC, converted, book.direction,
         args.title or book.title(), book.meta)
    issues, _ = check(args.dst)
    print(f"wrote {args.dst}: {os.path.getsize(args.dst)} bytes, "
          f"{'clean' if not issues else issues}")
    return 0


def cmd_selftest(_args):
    """Build a known 4 level page, convert it, and read the pixels back."""
    w, h = 4, 3
    total = w * h
    plane_len = (total + 7) // 8
    # Screen layout, x = 0..3 left to right, y = 0..2 top to bottom.
    # Levels chosen so dark gray (1) and light gray (2) both appear.
    screen = [[0, 1, 2, 3],
              [3, 2, 1, 0],
              [1, 1, 0, 3]]
    bit1 = bytearray(total)
    bit2 = bytearray(total)
    for y in range(h):
        for x in range(w):
            value = screen[y][x]
            # storage index s = c * h + y, c = 0 is the rightmost column
            s = (w - 1 - x) * h + y
            bit1[s] = (value >> 1) & 1
            bit2[s] = value & 1
    def pack(bits):
        out = bytearray(plane_len)
        for i, b in enumerate(bits):
            if b:
                out[i // 8] |= 0x80 >> (i % 8)
        return bytes(out)
    body = pack(bit1) + pack(bit2)
    page = make_page(MARK_XTH, w, h, body)
    out = page_to_1bit(page)
    assert out[:4] == MARK_XTG, out[:4]
    ow, oh = struct.unpack_from("<HH", out, 4)
    assert (ow, oh) == (w, h)
    line = (w + 7) // 8
    data = out[PAGE_HDR:]
    assert len(data) == line * h, (len(data), line * h)
    got = []
    for y in range(h):
        row = []
        for x in range(w):
            byte = data[(y * line) + x // 8]
            row.append((byte >> (7 - x % 8)) & 1)
        got.append(row)
    want = [[1 if v in (1, 3) else 0 for v in row] for row in screen]
    assert got == want, (got, want)
    print(f"selftest pixel layout ok: {got}")

    # the stdlib fallback must agree with the numpy fast path
    try:
        import numpy  # noqa: F401
    except ImportError:
        print("selftest packing cross check skipped: numpy is not installed")
    else:
        saved = sys.modules.pop("numpy", None)
        sys.modules["numpy"] = None          # makes the import inside fail
        try:
            slow = page_to_1bit(page)
        finally:
            sys.modules.pop("numpy", None)
            if saved is not None:
                sys.modules["numpy"] = saved
        assert slow == out, "stdlib fallback and numpy path disagree"
        print("selftest packing cross check ok: fallback == numpy")

    # container round trip
    tmp = "_xtch_selftest.xtch"
    meta = build_metadata(b"\0" * META_SIZE, "自己点検の本")
    emit(tmp, MARK_XTCH, [page], 1, "自己点検の本", meta)
    issues, book = check(tmp)
    assert not issues, issues
    assert book.title() == "自己点検の本", book.title()
    assert book.read_all_pages()[0] == page
    os.remove(tmp)
    print("selftest container round trip ok")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="XTC/XTCH container toolbox")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("check", help="structural audit")
    p.add_argument("paths", nargs="+")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("info", help="header and index summary")
    p.add_argument("path")
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("rebuild", help="rewrite header/index, pages unchanged")
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("--skip", type=int, default=0)
    p.add_argument("--limit", type=int, default=10 ** 9)
    p.add_argument("--title")
    p.add_argument("--page0", action="store_true", help="write currentPage=0")
    p.set_defaults(func=cmd_rebuild)

    p = sub.add_parser("split", help="page exact pieces, same container mark")
    p.add_argument("src")
    p.add_argument("prefix")
    p.add_argument("--parts", type=int, default=2)
    p.set_defaults(func=cmd_split)

    p = sub.add_parser("to1bit", help="4 level pages -> 1 bit pages, mark XTC")
    p.add_argument("src")
    p.add_argument("dst", nargs="?", default=None)
    p.add_argument("--title")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_to1bit)

    p = sub.add_parser("selftest", help="round trip check, no files needed")
    p.set_defaults(func=cmd_selftest)

    args = ap.parse_args(argv)
    if args.cmd == "to1bit" and not args.dst:
        args.dst = os.path.splitext(args.src)[0] + ".xtc"
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
