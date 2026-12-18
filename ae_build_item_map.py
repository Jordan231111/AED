#!/usr/bin/env python3
"""Refresh the Another Eden item map from MuMu instance 0.

Tap "Dump item map" in the overlay first. This script keeps two files next to it:
  ae_item_map.txt   Exact module export, also used by --no-pull.
  7huibjgkll.txt    Sorted by category and name, retaining WARNING_/DANGER_ notes.

The previous 7huibjgkll.txt supplies annotations and the baseline for the change summary.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PACKAGE = "games.wfs.anothereden"
MUMUTOOL = "/Applications/MuMuPlayer Pro.app/Contents/MacOS/mumutool"
RAW_OUT = "ae_item_map.txt"
SORTED_OUT = "7huibjgkll.txt"
PROGRESS_FILE = "ae_item_dump_progress.tsv"

# itemId prefix -> human category. 9-digit ids bucket on their first 3 digits, 10-digit ids on
# their first 4. This order is cosmetic; output is always sorted by the numeric prefix.
CATEGORY_NAMES = {
    "177": "Tickets & Prayer Pieces",
    "205": "Currencies & Medals",
    "209": "Drills & Atmo Equipment",
    "211": "Weapons",
    "217": "Accessories",
    "218": "Charms",
    "221": "Crafting Parts (Lenses/Devices)",
    "222": "Stat Fragments & Crystals",
    "231": "Cat Food",
    "232": "Cat Toys",
    "235": "Random Class Tickets",
    "241": "Crafting & Drop Materials",
    "242": "Class Records",
    "243": "Promised Fruit (ACCOUNT-CORRUPTION RISK)",
    "245": "Guiding Light / Luring Shadow",
    "246": "Scrolls",
    "247": "Soil & Water (Refining)",
    "275": "Skill Badges (Magic)",
    "279": "Alchemical Materials (ACCOUNT-CORRUPTION RISK)",
    "281": "Stat Badges",
    "288": "Proofs / Power-of-X",
    "295": "Treasures & Collectibles",
    "297": "Light/Shadow Upgrade Items",
    "298": "Spells",
    "450": "Cat Materials",
    "452": "Hats & Headgear",
    "464": "Battle Decks",
    "492": "Key Items (Story/Prisma)",
    "564": "Keys",
    "565": "Mission Items & Misc",
    "764": "Communications & Livestream Logs",
    "773": "Fish",
    "774": "Proof of Harpoon Power",
    "775": "Harpoons",
    "776": "Harpoon Tips",
    "777": "Fishing Traps",
    "778": "Cooling Boxes",
    "791": "OOPArts",
    "870": "Fish",
    "873": "Bait",
    "874": "Fishing Rods",
    "875": "Reels",
    "876": "Fish Hooks",
    "877": "Floats",
    "878": "Cooling Boxes (Wooden)",
    "900": "Mining Hammers",
    "961": "Cooking Ingredients",
    "2008": "Weapons (Fists)",
    "2061": "Talegems (Badge Effects)",
    "2075": "Records",
    "2076": "Asterorbs",
    "2078": "Gathering Materials",
    "2080": "Gathering Tools",
    "2126": "Fishing Spots",
    "2132": "Weapons (Scythes)",
    "2136": "Refining Materials",
    "2138": "Cooked Dishes",
    "2142": "Equipment Replicas",
}
DANGER_PREFIXES = {"243", "279"}
DEFAULT_NOTE = "WARNING_ACCOUNT_CORRUPTION"
NOTE_RE = re.compile(
    r"^((?:[A-Z][A-Z0-9]*_)*(?:WARNING|DANGER|DO_NOT|ACCOUNT|CORRUPTION)[A-Z0-9_]*)_(.+)$"
)


# ---- adb plumbing --------------------------------------------------------------------------

def find_adb() -> str:
    adb_bin = shutil.which("adb")
    if adb_bin:
        return adb_bin
    fallback = Path.home() / "Library/Android/sdk/platform-tools/adb"
    if fallback.exists():
        return str(fallback)
    sys.exit("adb not found on PATH or at ~/Library/Android/sdk/platform-tools/adb")


def adb(adb_bin, *args):
    try:
        return subprocess.run([adb_bin, *args], capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        sys.exit("ADB timed out after 30 seconds. Check MuMu instance 0.")


def connect(adb_bin) -> str:
    """Resolve only MuMu instance 0, even when other devices are attached."""
    try:
        info = subprocess.run([shutil.which("mumutool") or MUMUTOOL, "info", "0"],
                              capture_output=True, text=True, timeout=10, check=True)
        result = json.loads(info.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        sys.exit(f"Could not query MuMu instance 0: {exc}")
    if not isinstance(result, dict) or result.get("errcode") != 0:
        sys.exit("MuMu could not find instance 0. Is MuMuPlayer running?")
    device = result.get("return")
    if not isinstance(device, dict) or device.get("index") != 0 or device.get("state") != "running":
        sys.exit("Start MuMu instance 0 before pulling the item map.")
    port = device.get("adb_port")
    if type(port) is not int or not 1 <= port <= 65535:
        sys.exit("MuMu instance 0 did not report a valid ADB port.")

    serial = f"127.0.0.1:{port}"
    out = adb(adb_bin, "connect", serial)
    if out.returncode or b"connected to" not in out.stdout + out.stderr:
        message = (out.stderr or out.stdout).decode(errors="replace").strip()
        sys.exit(f"MuMu instance 0 ({serial}) unavailable: {message}")
    print(f"adb: MuMu instance 0 at {serial}")
    return serial


def pull_dump(adb_bin, serial, device_file):
    """Fetch the map and its progress in one call. Only the map is saved locally."""
    path = shlex.quote(device_file)
    # Base64 survives su's newline handling. A colon cannot occur in the encoded data.
    read = f"base64 < {path} && echo :progress:"
    if Path(device_file).name == RAW_OUT:
        progress = shlex.quote(str(Path(device_file).with_name(PROGRESS_FILE)))
        read += f" && if [ -f {progress} ]; then cat {progress}; fi"
    command = f"if [ -r {path} ]; then {read}; else su -c {shlex.quote(read)}; fi"
    res = adb(adb_bin, "-s", serial, "exec-out", command)
    encoded, marker, status = res.stdout.partition(b":progress:")
    if res.returncode or not marker:
        error = (res.stderr or res.stdout)[:300].decode(errors="replace").strip()
        sys.exit(f"Failed to pull {device_file} from {serial}. Tap 'Dump item map' first.\n{error}")
    try:
        data = base64.b64decode(b"".join(encoded.split()), validate=True)
    except binascii.Error:
        sys.exit("Invalid transfer from MuMu. Local files preserved.")
    if not data.endswith(b"\n"):
        sys.exit("Empty or truncated device export. Local files preserved.")
    return data, status.strip()


# ---- parse / categorize --------------------------------------------------------------------

def parse_map(data: bytes, source: str) -> dict[str, str]:
    """Reject malformed or duplicate rows before updating either file."""
    items = {}
    for lineno, line in enumerate(data.decode("utf-8").splitlines(), 1):
        if not line or (line.startswith("#") and "::" not in line):
            continue
        name, _, iid = line.rpartition("::")
        name, iid = name.strip(), iid.strip()
        if not name or not iid.isascii() or not iid.isdigit() or iid.startswith("0"):
            sys.exit(f"{source} line {lineno} is not a valid Name::id row. Local files preserved.")
        if iid in items:
            sys.exit(f"{source} line {lineno} repeats ID {iid}. Local files preserved.")
        items[iid] = name
    if not items:
        sys.exit(f"No items in {source}. Local files preserved.")
    return items


def check_progress(status: bytes, count: int) -> bool:
    """The merged export can include older names. Compare against total_known."""
    try:
        fields = dict(line.split("\t", 1) for line in status.decode("utf-8").splitlines())
        known = int(fields["total_known"])
        unresolved = int(fields["unresolved"])
        complete = int(fields["complete"])
    except (ValueError, KeyError):
        sys.exit(f"Invalid {PROGRESS_FILE}. Local files preserved.")
    if known != count:
        sys.exit(f"Received {count} items, but MuMu reports {known}. Retry after the dump finishes.")
    if unresolved < 0 or complete != int(unresolved == 0):
        sys.exit(f"Inconsistent {PROGRESS_FILE}. Local files preserved.")
    if not complete:
        print(f"Partial dump: {known} known names, {unresolved} unresolved IDs. "
              "The module will retry those IDs.")
    return bool(complete)


def compare(items, previous):
    """Recover annotations and count changes in one pass over the previous output."""
    notes, missing, renamed = {}, [], 0
    for iid, old in previous.items():
        name = items.get(iid)
        if name == old:
            continue
        if name is None:
            missing.append(iid)
            continue
        match = NOTE_RE.match(old) if "_" in old else None
        if match:
            # Match the exact name first so underscores in names stay out of the note.
            if old.endswith("_" + name):
                notes[iid] = old[:-(len(name) + 1)]
                continue
            notes[iid] = DEFAULT_NOTE if old.startswith(DEFAULT_NOTE + "_") else match[1]
        renamed += 1
    return notes, missing, renamed


def render(items, notes, with_headers=True):
    buckets = defaultdict(list)
    for iid, name in items.items():
        prefix = iid[:4] if len(iid) == 10 else iid[:3]
        buckets[prefix].append((iid, name))

    lines, counts = [], {}
    for prefix in sorted(buckets, key=int):
        rows = buckets[prefix]
        rows.sort(key=lambda row: (row[1].lower(), row[0]))
        counts[prefix] = len(rows)
        if with_headers:
            label = CATEGORY_NAMES.get(prefix, "Uncategorized")
            lines.append(f"# === {label} ({prefix}) -- {len(rows)} items ===")
        default_note = DEFAULT_NOTE if prefix in DANGER_PREFIXES else None
        for iid, name in rows:
            note = notes.get(iid, default_note)
            lines.append(f"{note}_{name}::{iid}" if note else f"{name}::{iid}")
        lines.append("")
    return "\n".join(lines).encode("utf-8"), counts


def print_summary(counts, total, previous_count, missing, renamed):
    print(f"\nitems: {total}   categories: {len(counts)}")
    print(f"{'prefix':<7}{'count':>7}  category")
    for prefix, count in counts.items():
        label = CATEGORY_NAMES.get(prefix, "Uncategorized   <-- NEW prefix")
        flag = " [!] " if prefix in DANGER_PREFIXES else "   "
        print(f"{prefix:<7}{count:>7}{flag}{label}")
    if previous_count:
        added = total - previous_count + len(missing)
        print(f"\nvs previous {SORTED_OUT}: +{added} new IDs, {renamed} renamed, "
              f"{len(missing)} removed")
        if missing:
            print("  removed IDs: " + ", ".join(sorted(missing)[:12])
                  + (" ..." if len(missing) > 12 else ""))


def save_changes(changes):
    """Stage all changed files before replacing either one. Leave no backups."""
    if not changes:
        print("Both files are up to date.")
        return
    with tempfile.TemporaryDirectory(dir=SCRIPT_DIR) as folder:
        for dest, data in changes.items():
            (Path(folder) / dest.name).write_bytes(data)
        for dest in changes:
            (Path(folder) / dest.name).replace(dest)
            print(f"wrote {dest.name}")


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-pull", action="store_true",
                    help="skip MuMu and ADB and re-sort the local ae_item_map.txt")
    ap.add_argument("--no-headers", action="store_true",
                    help="omit category headers in 7huibjgkll.txt")
    ap.add_argument("--package", default=PACKAGE, help="game package (default: %(default)s)")
    ap.add_argument("--device-file", default=None, help="override the on-device dump path")
    args = ap.parse_args()

    raw = SCRIPT_DIR / RAW_OUT
    out = SCRIPT_DIR / SORTED_OUT
    old_raw = raw.read_bytes() if raw.exists() else b""
    if args.no_pull:
        if not old_raw:
            sys.exit(f"{raw} missing or empty. Run without --no-pull to fetch it.")
        data, status = old_raw, b""
    else:
        device_file = args.device_file or f"/data/data/{args.package}/files/{RAW_OUT}"
        adb_bin = find_adb()
        data, status = pull_dump(adb_bin, connect(adb_bin), device_file)
        if not status:
            print("No module progress available. Could not verify the device item count.")

    items = parse_map(data, RAW_OUT)
    complete = check_progress(status, len(items)) if status else False
    old_sorted = out.read_bytes() if out.exists() else b""
    previous = parse_map(old_sorted, SORTED_OUT) if old_sorted else {}
    notes, missing, renamed = compare(items, previous)
    if missing and not complete:
        sys.exit(f"Unverified or partial dump would drop {len(missing)} previous IDs. "
                 "Local files preserved. Refresh the in-game dump and retry.")

    rendered, counts = render(items, notes, with_headers=not args.no_headers)
    changes = {}
    if data != old_raw:
        changes[raw] = data
    if rendered != old_sorted:
        changes[out] = rendered
    save_changes(changes)
    print_summary(counts, len(items), len(previous), missing, renamed)


if __name__ == "__main__":
    try:
        main()
    except (OSError, UnicodeError) as exc:
        sys.exit(f"Item map error: {exc}")
