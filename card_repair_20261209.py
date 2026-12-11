# Sequential card repair: check one book, and if it is damaged, copy it again,
# verify the read-back hash, then move to the next one. Broken books are fixed
# first (unpaired card files last). Log is appended after every single step.
#
# usage: python card_repair_20261209.py [--dry-run] [--dir DIR] [--extra-master DIR ...]

import argparse
import hashlib
import os
import shutil
import sys
import time
import unicodedata

BOOKS = "/Volumes/No NAME/books"
BROKEN_DIRNAME = "broken_entries"
LOG = os.path.expanduser("~/Downloads/ドンケツ/card_repair_20261209.log")
BOOK_EXT = (".xtch", ".xtc")


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


MASTER_HASH = {}


def master_sha256(path):
    """Cache master hashes: the master is read once per file, not once per compare."""
    if path not in MASTER_HASH:
        MASTER_HASH[path] = sha256(path)
    return MASTER_HASH[path]


def book_files(folder):
    out = []
    for name in sorted(os.listdir(folder)):
        if name.startswith("._") or name == BROKEN_DIRNAME:
            continue
        if name.lower().endswith(BOOK_EXT):
            out.append(name)
    return out


def norm(name):
    return unicodedata.normalize("NFC", name)


def find_master(name, dirs):
    """Exact or name-normalised match, then any file with the same stem."""
    for d in dirs:
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    key = norm(name)
    for d in dirs:
        for cand in os.listdir(d):
            if norm(cand) == key:
                return os.path.join(d, cand)
    stem = os.path.splitext(name)[0]
    for d in dirs:
        for cand in os.listdir(d):
            if os.path.splitext(cand)[0] == norm(stem):
                return os.path.join(d, cand)
    return None


def classify(card_path, master_path):
    """Return (status, detail). stat/read errors count as damaged."""
    try:
        card_size = card_path and os.path.getsize(card_path)
    except OSError as exc:
        return "unreadable-entry", str(exc)
    master_size = os.path.getsize(master_path)
    if card_size != master_size:
        return "size-mismatch", f"card {card_size} master {master_size}"
    try:
        if sha256(card_path) != master_sha256(master_path):
            return "content-mismatch", f"same size {card_size}, bytes differ"
    except OSError as exc:
        return "unreadable-content", str(exc)
    return "ok", ""


def fix_file(card_path, master_path, dry):
    """Copy master over a temp file, verify, swap. Returns (done, note)."""
    if dry:
        return True, "dry-run: would re-copy"
    tmp = card_path + ".recopy.tmp"
    try:
        with open(master_path, "rb") as src, open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
            dst.flush()
            os.fsync(dst.fileno())
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False, f"write failed: {exc}"
    if sha256(tmp) != sha256(master_path):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False, "read-back of the temp copy does not match the master"
    # keep the damaged original when it is readable, discard it when it is not
    if os.path.exists(card_path):
        keep = os.path.join(os.path.dirname(card_path), BROKEN_DIRNAME)
        try:
            os.mkdir(keep)
        except FileExistsError:
            pass
        try:
            os.rename(card_path, os.path.join(keep, os.path.basename(card_path)))
        except OSError as exc:
            log(f"    kept-aside failed ({exc}); overwriting in place")
    try:
        os.rename(tmp, card_path)
    except OSError as exc:
        return False, f"rename over the original failed: {exc}; temp copy left as {tmp}"
    os.sync()
    if classify(card_path, master_path)[0] != "ok":
        return False, "final check after the swap still fails"
    return True, "re-copied and verified"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--dir", default=BOOKS)
    ap.add_argument("--extra-master", action="append", default=[])
    ap.add_argument("--only", default=None,
                    help="handle only card files whose name starts with this prefix")
    args = ap.parse_args()

    conv = None
    dl = os.path.expanduser("~/Downloads")
    needle = unicodedata.normalize("NFD", "\u30c9\u30f3\u30b1\u30c4")
    for name in os.listdir(dl):
        if unicodedata.normalize("NFD", name) == needle:
            conv = os.path.join(dl, name, "converted")
            break
    master_dirs = [conv] + args.extra_master
    log(f"=== card repair start, masters: {master_dirs}")

    all_names = book_files(args.dir)
    names = [n for n in all_names if args.only is None or n.startswith(args.only)]
    log(f"{len(names)} of {len(all_names)} card files selected"
        + (f" (prefix {args.only})" if args.only else ""))

    # pass 1: pair by name, classify, collect the damaged with their masters
    tasks = {}          # card name -> master path
    need_fix = []       # (card name, reason, master path)
    unmatched = []
    ok_count = 0
    for name in names:
        card_path = os.path.join(args.dir, name)
        master = find_master(name, master_dirs)
        if master is None:
            unmatched.append(name)
            continue
        status, detail = classify(card_path, master)
        if status == "ok":
            ok_count += 1
            continue
        need_fix.append((name, f"{status}: {detail}", master))

    # pass 2: unpaired card files (name differs from the master, e.g. renamed
    # on export): match by md5 against every candidate in the extra master dirs
    if unmatched:
        log(f"{len(unmatched)} card file(s) had no name match; trying md5")
        pool = []
        for d in args.extra_master:
            for cand in book_files(d):
                p = os.path.join(d, cand)
                try:
                    pool.append((md5(p), p))
                except OSError as exc:
                    log(f"  master unreadable {cand}: {exc}")
        by_hash = {}
        for m5, p in pool:
            by_hash.setdefault(m5, p)
        still = []
        for name in unmatched:
            card_path = os.path.join(args.dir, name)
            try:
                m5 = md5(card_path)
            except OSError as exc:
                need_fix.append((name, f"unreadable-entry: {exc}", None))
                log(f"  {name}: unreadable, no master known")
                continue
            master = by_hash.get(m5)
            if master is None:
                still.append(name)
            else:
                tasks[name] = master
                log(f"  {name}: md5 matches master {os.path.basename(master)} -> ok")
        for name in still:
            log(f"  card file with no master anywhere: {name} (left alone)")

    log(f"verified clean: {ok_count + len(tasks)}/{len(names)}")
    log(f"to re-copy: {len(need_fix)}")
    for name, reason, _ in need_fix:
        log(f"  queued: {name} ({reason})")

    # sequential fixes, one at a time, each fully verified before the next
    done_list, failed_list = [], []
    for i, (name, reason, master) in enumerate(need_fix, 1):
        card_path = os.path.join(args.dir, name)
        if master is None:
            failed_list.append((name, "no master available to copy from"))
            log(f"[{i}/{len(need_fix)}] {name}: FAILED, no master")
            continue
        log(f"[{i}/{len(need_fix)}] re-copying {name} (was: {reason})")
        try:
            done, note = fix_file(card_path, master, args.dry_run)
        except Exception as exc:  # noqa: BLE001 - keep the loop going per file
            done, note = False, f"exception: {exc}"
        (done_list if done else failed_list).append((name, note))
        log(f"[{i}/{len(need_fix)}] {name}: {'OK' if done else 'FAILED'} - {note}")

    log(f"=== done: fixed {len(done_list)}, failed {len(failed_list)}, "
        f"untouched-ok {ok_count + len(tasks)}")
    for name, note in failed_list:
        log(f"  still broken: {name} ({note})")
    return 0 if not failed_list else 1


if __name__ == "__main__":
    sys.exit(main())
