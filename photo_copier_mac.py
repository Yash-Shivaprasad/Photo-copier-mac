#!/usr/bin/env python3
"""
Photo Copier for macOS.

Watches for disks that macOS mounts in /Volumes (CDs, DVDs, memory cards,
USB drives). Every file on a disk is copied to <save folder>/<disk name>/,
files that are already there are skipped, and the disk is ejected when
everything is saved. If anything fails, the disk stays in so it can be retried.

Mounted app installers (.dmg disk images) and the drive that holds the save
folder are never copied or ejected.

Standard library only. Double-click "Start Photo Copier.command", or run:

    python3 photo_copier_mac.py
"""

import errno
import fcntl
import json
import os
import plistlib
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

VOLUMES = Path("/Volumes")
POLL_SECONDS = 2
BLANK_POLL_SECONDS = 5       # how often the drive is asked about a disc that did not mount
BLANK_CONFIRM_SECONDS = 30   # how long it must keep answering "blank" before it is ejected
CHUNK = 1024 * 1024
SAMPLE = 64 * 1024

ICON_PATH = Path(__file__).resolve().parent / "icon.png"
APP_DIR = Path.home() / "Library" / "Application Support" / "PhotoCopier"
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = Path.home() / "Library" / "Logs" / "PhotoCopier" / "copier.log"

BUSY = {"waiting", "waiting for save folder", "scanning", "copying", "ejecting"}


class CopyStopped(Exception):
    """The whole copy has to stop. The message says why."""


class DiskGone(CopyStopped):
    pass


class AppClosing(CopyStopped):
    pass


def run(*command, timeout=60):
    """Run a command. Returns (exit code, stdout bytes, error text) and never raises."""
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return -1, b"", f"{command[0]} did not answer"
    except OSError as err:
        return -1, b"", str(err)
    message = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
    return result.returncode, result.stdout, message


def notify(title, text):
    """Show a macOS notification. The text is passed as arguments, so disk names cannot break the script."""
    run("osascript",
        "-e", "on run argv",
        "-e", 'display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"',
        "-e", "end run", title, text, timeout=15)


# ---------------------------------------------------------------- shared state

class Disk:
    """One connected disk and its progress. A disk that is put back in gets a new Disk."""

    def __init__(self, path, info):
        self.path = path
        self.name = path.name
        self.node = info.get("DeviceNode")
        self.whole = info.get("ParentWholeDisk")
        self.optical = is_optical(info)
        self.reset()

    def reset(self):
        self.status = "waiting"
        self.total = self.copied = self.skipped = self.failed = 0
        self.bytes_total = self.bytes_done = 0
        self.current_file = ""


class Copier:
    """
    State shared by the watcher thread, the copy threads and the window.
    Copy threads never touch the window; the window reads it twice a second.
    """

    def __init__(self):
        self.lock = threading.RLock()
        self.dest = None
        self.disks = {}            # mount path -> Disk, for connected disks
        self.history = []          # Disks that have left, newest first
        self.session_copied = 0
        self.reserved = set()      # files being written now, so two disks never pick one name
        self.messages = queue.Queue()
        self.stop = threading.Event()
        self.workers = []

    def log(self, text):
        now = datetime.now()
        self.messages.put(f"{now:%H:%M:%S}  {text}")
        with self.lock:
            try:
                LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
                with open(LOG_PATH, "a", encoding="utf-8") as f:
                    f.write(f"{now:%Y-%m-%d %H:%M:%S}  {text}\n")
            except OSError:
                pass

    def announce(self, title, text):
        """Log a line and show it as a system notification, without holding up the caller."""
        self.log(f"{title}. {text}" if text else title)
        threading.Thread(target=notify, args=(title, text), daemon=True).start()

    def is_connected(self, disk):
        with self.lock:
            return self.disks.get(disk.path) is disk

    def any_busy(self):
        with self.lock:
            return any(d.status in BUSY for d in self.disks.values())

    def start(self, target, disk):
        """Start work on a disk unless something is already running on it."""
        with self.lock:
            if not self.is_connected(disk) or getattr(disk, "running", False):
                return False
            disk.running = True

        def work():
            try:
                target(self, disk)
            except Exception as err:   # keep one bad disk from stopping the others
                disk.status = "error"
                self.log(f"Unexpected error with '{disk.name}': {err}")
            finally:
                disk.running = False

        worker = threading.Thread(target=work, name=f"disk {disk.name}", daemon=True)
        self.workers = [w for w in self.workers if w.is_alive()] + [worker]
        worker.start()
        return True


# ---------------------------------------------------------------- disk detection

def volume_info(path):
    """The diskutil details of a mounted volume, or None if they cannot be read."""
    code, out, _ = run("diskutil", "info", "-plist", str(path), timeout=30)
    if code != 0:
        return None
    try:
        return plistlib.loads(out)
    except Exception:   # diskutil printed something that is not a plist
        return None


def is_optical(info):
    return bool(
        info.get("OpticalMediaType") or info.get("OpticalDeviceType")
        or info.get("FilesystemType") in ("cd9660", "udf", "cddafs")
        or str(info.get("Content", "")).startswith(("CD_", "DVD_", "BD_"))
    )


def is_disk_image(info):
    """
    True for a mounted .dmg, such as an app being installed. macOS reports these
    as removable and ejectable, exactly like a USB drive. What gives them away is
    the "Disk Image" bus; VirtualOrPhysical is often missing.
    """
    return (info.get("BusProtocol") == "Disk Image"
            or info.get("VirtualOrPhysical") == "Virtual"
            or str(info.get("IORegistryEntryName", "")).lower() == "disk image")


def is_copyable(info):
    if is_disk_image(info):
        return False
    return bool(info.get("Ejectable") or info.get("RemovableMediaOrExternalDevice"))


def is_mounted(path):
    return os.path.ismount(path)


def mounted_volumes():
    try:
        # the startup disk appears here as a link to /
        return {p for p in VOLUMES.iterdir() if not p.is_symlink() and is_mounted(p)}
    except OSError:
        return set()


def same_volume(a, b):
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def destination_ready(dest):
    """True when the save folder exists or can be created (its drive is connected)."""
    if dest is None:
        return False
    if dest.is_dir():
        return True
    if not dest.parent.is_dir():
        return False
    try:
        dest.mkdir(exist_ok=True)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- blank discs

def looks_blank(status_text):
    """
    Read the output of `drutil status`. True only when the drive says the disc is
    blank and nothing else in the answer says there is data on it.
    """
    text = status_text.lower()
    if not text.strip() or "no media" in text:
        return False
    sessions = re.search(r"sessions:\s*(\d+)", text)
    used = re.search(r"space used:.*?blocks:\s*(\d+)", text)
    if (sessions and int(sessions.group(1)) > 0) or (used and int(used.group(1)) > 0):
        return False
    says_blank = re.search(r"writability:.*\bblank\b", text) is not None
    return says_blank or sessions is not None


class BlankDiscCheck:
    """
    Ejects blank discs, which macOS never mounts.

    A drive can answer "blank" for a disc full of files while the disc is spinning
    up, hard to read or busy being copied. So the question is only asked when no
    disc is mounted or being copied, and the answer has to stay "blank" for
    BLANK_CONFIRM_SECONDS before anything is ejected.
    """

    def __init__(self):
        self.since = None       # when the current run of "blank" answers began
        self.next_ask = 0.0
        self.gave_up = False    # eject failed: wait until this disc is taken out

    def step(self, copier, disc_in_use, now):
        if disc_in_use():
            self.since = None
            return
        if now < self.next_ask:
            return
        self.next_ask = now + BLANK_POLL_SECONDS
        code, out, _ = run("drutil", "status", timeout=30)
        if code != 0 or not looks_blank(out.decode("utf-8", "replace")):
            self.since = None
            self.gave_up = False
            return
        if self.gave_up:
            return
        if self.since is None:
            self.since = now
            copier.log("The drive reports a blank disc. Checking again before ejecting it...")
            return
        if now - self.since < BLANK_CONFIRM_SECONDS or disc_in_use():
            return
        self.since = None
        code, _, message = run("drutil", "eject")
        if code == 0:
            copier.announce("Blank disc ejected", "The drive found nothing on it. Insert the next disk.")
        else:
            self.gave_up = True
            copier.log(f"The disc looks blank, but it could not be ejected: {message}")


# ---------------------------------------------------------------- ejecting

def eject_disk(copier, disk):
    """Eject a disk and tell the user. Returns True when it is out."""
    with copier.lock:
        others = [d for d in copier.disks.values()
                  if d is not disk and disk.whole and d.whole == disk.whole and d.status in BUSY]
        if others:
            copier.log(f"'{disk.name}' is finished. '{others[0].name}' is on the same drive, "
                       "so it stays in until that is done.")
            return False
        disk.status = "ejecting"

    message = ""
    for attempt in range(3):
        if attempt:
            time.sleep(2)
        code, _, message = run("diskutil", "eject", disk.node or str(disk.path))
        if code == 0:
            break
        if not is_mounted(disk.path):
            # It unmounted but the tray stayed shut, which some DVD drives do.
            if not disk.optical or run("drutil", "eject")[0] == 0:
                break
    else:
        disk.status = "eject failed"
        reason = message.splitlines()[0] if message else "unknown reason"
        copier.announce(f"Could not eject {disk.name}", reason)
        return False

    disk.status = "ejected"
    copier.announce(f"{disk.name} ejected", "You can take it out and insert the next disk.")
    return True


def holds_save_folder(copier, disk):
    """True when ejecting this disk would also remove the drive with the save folder."""
    dest = copier.dest
    if dest is None:
        return False
    if same_volume(disk.path, dest):
        return True
    mount = dest
    while not is_mounted(mount) and mount != mount.parent:
        mount = mount.parent
    info = volume_info(mount) or {}
    return bool(disk.whole and info.get("ParentWholeDisk") == disk.whole)


# ---------------------------------------------------------------- copying

def scan(source):
    """List the files on a disk as (path, size, modified time), plus the errors met on the way."""
    files, errors = [], []
    for folder, dirnames, filenames in os.walk(source, onerror=errors.append):
        # Skip hidden entries: .Trashes, .Spotlight-V100, .DS_Store and "._" files.
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            path = Path(folder) / name
            try:
                stat = path.stat()
                files.append((path, stat.st_size, stat.st_mtime))
            except OSError as err:
                errors.append(err)
    return files, errors


def safe_folder_name(text):
    cleaned = "".join(ch for ch in text if ch not in '<>:"/\\|?*').strip(" .")
    return cleaned or "Disk"


def same_file(src, size, mtime, saved):
    """
    True when `saved` is already a copy of `src`. Same size and date is enough.
    If only the size matches, samples of both files are compared, so a different
    file that happens to have the same size is not skipped.
    """
    stat = saved.stat()
    if stat.st_size != size:
        return False
    if abs(stat.st_mtime - mtime) <= 2:
        return True
    with open(src, "rb") as a, open(saved, "rb") as b:
        for offset in {0, max(0, size // 2), max(0, size - SAMPLE)}:
            a.seek(offset)
            b.seek(offset)
            if a.read(SAMPLE) != b.read(SAMPLE):
                return False
    return True


def choose_target(copier, src, size, mtime, target):
    """Pick the name to save under, or None if the file is already saved."""
    candidate, counter = target, 1
    while True:
        with copier.lock:
            if candidate not in copier.reserved and not candidate.exists():
                copier.reserved.add(candidate)
                return candidate
            taken = candidate in copier.reserved
        if not taken and same_file(src, size, mtime, candidate):
            return None
        candidate = target.with_name(f"{target.stem} ({counter}){target.suffix}")
        counter += 1


def copy_file(copier, disk, src, size, mtime, wanted):
    """Copy one file. Returns 'copied' or 'skipped', and raises OSError if it fails."""
    target = choose_target(copier, src, size, mtime, wanted)
    if target is None:
        disk.bytes_done += size
        return "skipped"
    # Write under a temporary name first, so a half-copied file never looks complete.
    partial = target.with_name(target.name + ".part")
    written = 0
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(src, "rb") as reader, open(partial, "wb") as writer:
            while True:
                if copier.stop.is_set():
                    raise AppClosing
                chunk = reader.read(CHUNK)
                if not chunk:
                    break
                writer.write(chunk)
                written += len(chunk)
                disk.bytes_done += len(chunk)
        if written != size:
            raise OSError(errno.EIO, f"only {written:,} of {size:,} bytes could be read")
        os.replace(partial, target)
        try:
            shutil.copystat(src, target)
        except OSError:
            pass   # the content is saved; dates are a bonus
        return "copied"
    except BaseException:
        disk.bytes_done += size - written   # keep the bar moving past a bad file
        raise
    finally:
        try:
            partial.unlink()
        except OSError:
            pass
        with copier.lock:
            copier.reserved.discard(target)


def copy_files(copier, disk, files, dest_root):
    """Copy the files. Stops at once, with one clear reason, if the disk or save folder disappears."""
    dest_folder = dest_root / safe_folder_name(disk.name)
    for src, size, mtime in files:
        if copier.stop.is_set():
            raise AppClosing
        if not copier.is_connected(disk):
            raise DiskGone
        disk.current_file = src.name
        try:
            result = copy_file(copier, disk, src, size, mtime, dest_folder / src.relative_to(disk.path))
        except OSError as err:
            if not is_mounted(disk.path):
                raise DiskGone
            if err.errno == errno.ENOSPC:
                raise CopyStopped("The save folder's drive is full.")
            if not dest_root.is_dir():
                raise CopyStopped("The save folder is not available. Is its drive connected?")
            disk.failed += 1
            copier.log(f"Could not copy {src.relative_to(disk.path)}: {err.strerror or err}")
            continue
        if result == "copied":
            disk.copied += 1
            with copier.lock:
                copier.session_copied += 1
        else:
            disk.skipped += 1


def copy_disk(copier, disk):
    """Worker: save everything on one disk, then eject it."""
    disk.reset()
    name = disk.name
    while not destination_ready(copier.dest):
        disk.status = "waiting for save folder"
        if copier.stop.wait(1) or not copier.is_connected(disk):
            return
    dest_root = copier.dest
    if holds_save_folder(copier, disk):
        disk.status = "save drive"
        copier.log(f"'{name}' holds the save folder, so it is not copied or ejected.")
        return

    copier.log(f"Disk '{name}' connected. Looking for files...")
    disk.status = "scanning"
    files, errors = scan(disk.path)
    disk.total = len(files)
    disk.bytes_total = sum(size for _, size, _ in files)
    started = time.monotonic()
    try:
        if errors and not is_mounted(disk.path):
            raise DiskGone
        if files:
            disk.status = "copying"
            copier.log(f"Copying '{name}': {len(files):,} files. Files already in "
                       f"{dest_root / safe_folder_name(name)} are skipped.")
            copy_files(copier, disk, files, dest_root)
    except AppClosing:
        disk.status = "stopped"
        return
    except DiskGone:
        left = disk.total - disk.copied - disk.skipped
        disk.status = "removed early"
        copier.announce(f"{name} came out too early",
                        f"{left:,} of {disk.total:,} files are not saved yet. Put it back in to continue."
                        if disk.total else "Put it back in to copy it.")
        return
    except CopyStopped as err:
        disk.status = "failed"
        copier.announce(f"Copying {name} stopped", str(err))
        return

    for err in errors:
        copier.log(f"Could not read {err.filename or name}: {err.strerror or err}")
    disk.failed += len(errors)
    if files:
        copier.log(f"Finished '{name}' in {time.monotonic() - started:.0f}s: {disk.copied:,} copied, "
                   f"{disk.skipped:,} already saved, {disk.failed:,} failed.")
    if disk.failed:
        disk.status = "failed"
        copier.announce(f"{name}: {disk.failed:,} could not be read",
                        "The disk stays in. Click Retry, or Eject to give up on them.")
        return
    disk.status = "done"
    if not files:
        copier.log(f"'{name}' has no files to copy.")
    eject_disk(copier, disk)


def eject_by_hand(copier, disk):
    if holds_save_folder(copier, disk):
        copier.log(f"'{disk.name}' holds the save folder. Eject it in Finder if you are sure.")
        return
    eject_disk(copier, disk)


# ---------------------------------------------------------------- watcher

def watch(copier):
    """Watcher thread: starts a copy for each disk that appears, and forgets disks that leave."""
    ignored = set()    # volumes that are not disks to copy
    unread = {}        # volume -> times diskutil could not describe it
    blank = BlankDiscCheck()
    copier.log("Watching for disks. Insert one to start.")

    def disc_in_use():
        with copier.lock:
            known = set(copier.disks)
            if copier.any_busy() or any(d.optical for d in copier.disks.values()):
                return True
        # A volume nobody has looked at yet could be the disc.
        return bool(mounted_volumes() - known - ignored)

    while not copier.stop.is_set():
        try:
            present = mounted_volumes()
            ignored &= present
            unread = {p: n for p, n in unread.items() if p in present}

            with copier.lock:
                gone = [d for p, d in copier.disks.items() if p not in present]
                for disk in gone:
                    del copier.disks[disk.path]
                    copier.history.insert(0, disk)
                del copier.history[50:]
            for disk in gone:
                # Copy and eject threads report their own disks.
                if disk.status not in BUSY | {"ejected", "removed early"}:
                    copier.announce(f"{disk.name} ejected", "It is no longer connected.")

            for path in present - set(copier.disks) - ignored:
                info = volume_info(path)
                if info is None:
                    unread[path] = unread.get(path, 0) + 1
                    if unread[path] >= 15:   # for example a network share
                        ignored.add(path)
                    continue
                if not is_copyable(info):
                    ignored.add(path)
                    if is_disk_image(info):
                        copier.log(f"Ignoring '{path.name}': it is a mounted installer or disk image.")
                    continue
                disk = Disk(path, info)
                with copier.lock:
                    copier.disks[path] = disk
                copier.start(copy_disk, disk)

            blank.step(copier, disc_in_use, time.monotonic())
        except Exception as err:   # the watcher must survive anything
            copier.log(f"Problem while checking for disks: {err}")
        copier.stop.wait(POLL_SECONDS)


# ---------------------------------------------------------------- config

def load_config():
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return config if isinstance(config, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(config):
    APP_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(config, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- window

STATUS_TEXT = {
    "waiting": "Waiting",
    "waiting for save folder": "Waiting for save folder",
    "scanning": "Looking for files",
    "copying": "Copying",
    "done": "All saved",
    "failed": "Needs attention",
    "stopped": "Stopped",
    "ejecting": "Ejecting",
    "ejected": "Saved and ejected",
    "eject failed": "Saved, eject failed",
    "removed early": "Came out early",
    "save drive": "Holds the save folder",
    "error": "Error",
}
GOOD = {"done", "ejected"}
BAD = {"failed", "error", "removed early", "eject failed"}

BG, CARD, RAISED, LINE = "#1B1726", "#252036", "#332B4B", "#3E345C"
ACCENT, ACCENT_DARK, SOFT = "#A855F7", "#9333EA", "#C9A2FB"
TEXT, MUTED, OK, WARN = "#F3F0FF", "#A79FB8", "#4ADE80", "#FB923C"
FONT = "Helvetica Neue"


def format_size(count):
    for unit in ("bytes", "KB", "MB"):
        if count < 1000:
            return f"{count:.0f} {unit}"
        count /= 1000
    return f"{count:.1f} GB"


def load_icon(size):
    """icon.png scaled to fit `size`, or None. sips accepts any picture size and most formats."""
    if not ICON_PATH.is_file():
        return None
    with tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / "icon.png"
        code, _, _ = run("sips", "-s", "format", "png", "-Z", str(size), str(ICON_PATH), "--out", str(out))
        try:
            return tk.PhotoImage(file=str(out)) if code == 0 else None
        except tk.TclError:
            return None


class PhotoCopierWindow:
    def __init__(self, root, copier):
        self.root = root
        self.copier = copier
        self.rows = {}          # table row id -> Disk
        self.shown = None       # the Disk in the top card
        root.title("Photo Copier")
        root.geometry("820x740")
        root.minsize(700, 620)
        root.configure(bg=BG)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        try:
            root.createcommand("::tk::mac::Quit", self.on_close)   # Cmd-Q
        except tk.TclError:
            pass

        self.dock_icon, self.header_icon = load_icon(512), load_icon(48)
        if self.dock_icon:
            root.iconphoto(True, self.dock_icon)
        else:
            copier.log("icon.png is missing or is not a picture. Using the standard icon.")

        self.set_styles()
        page = tk.Frame(root, bg=BG)
        page.pack(fill="both", expand=True, padx=20, pady=16)
        self.build_header(page)
        self.build_current(page)
        self.build_disks(page)
        self.build_log(page)
        self.refresh()
        if copier.dest is None:
            root.after(300, self.choose_folder)

    def set_styles(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        for name, color, hover in (("Accent", ACCENT, ACCENT_DARK), ("Quiet", RAISED, LINE)):
            style.configure(f"{name}.TButton", background=color, foreground="#FFFFFF", bordercolor=color,
                            lightcolor=color, darkcolor=color, focusthickness=0, focuscolor=color,
                            padding=(14, 7), font=(FONT, 12, "bold"))
            style.map(f"{name}.TButton",
                      background=[("disabled", CARD), ("active", hover)],
                      foreground=[("disabled", "#75698F")],
                      bordercolor=[("disabled", LINE), ("active", hover)])
        style.configure("Copy.Horizontal.TProgressbar", troughcolor=RAISED, background=ACCENT,
                        bordercolor=RAISED, lightcolor=ACCENT, darkcolor=ACCENT, thickness=12)
        style.configure("Treeview", background=CARD, fieldbackground=CARD, foreground=TEXT,
                        borderwidth=0, bordercolor=CARD, lightcolor=CARD, darkcolor=CARD,
                        rowheight=30, font=(FONT, 12))
        style.configure("Treeview.Heading", background=CARD, foreground=MUTED, relief="flat",
                        borderwidth=0, font=(FONT, 11))
        style.map("Treeview.Heading", background=[("active", CARD)])
        style.map("Treeview", background=[("selected", RAISED)])
        style.configure("Vertical.TScrollbar", background=RAISED, troughcolor=CARD, bordercolor=CARD,
                        lightcolor=RAISED, darkcolor=RAISED, arrowcolor=MUTED)
        style.map("Vertical.TScrollbar", background=[("disabled", CARD), ("active", LINE)],
                  lightcolor=[("disabled", CARD)], darkcolor=[("disabled", CARD)],
                  bordercolor=[("disabled", CARD)], arrowcolor=[("disabled", CARD)])

    @staticmethod
    def label(parent, text="", size=12, color=TEXT, bold=False, **options):
        return tk.Label(parent, text=text, bg=parent["bg"], fg=color, anchor="w",
                        font=(FONT, size, "bold" if bold else "normal"), **options)

    @staticmethod
    def card(parent, **pack):
        frame = tk.Frame(parent, bg=CARD, highlightbackground=LINE, highlightthickness=1, padx=18, pady=14)
        frame.pack(**pack)
        return frame

    def build_header(self, page):
        bar = tk.Frame(page, bg=BG)
        bar.pack(fill="x")
        if self.header_icon:
            tk.Label(bar, image=self.header_icon, bg=BG).pack(side="left", padx=(0, 12))
        ttk.Button(bar, text="Change folder…", style="Accent.TButton",
                   command=self.choose_folder).pack(side="right")
        self.open_button = ttk.Button(bar, text="Open folder", style="Quiet.TButton", command=self.open_folder)
        self.open_button.pack(side="right", padx=8)
        words = tk.Frame(bar, bg=BG)
        words.pack(side="left", fill="x", expand=True)
        self.label(words, "Photo Copier", 20, bold=True).pack(fill="x")
        self.dest_label = self.label(words, color=MUTED, width=1)   # width=1: a long path must not push the buttons
        self.dest_label.pack(fill="x")

    def build_current(self, page):
        card = self.card(page, fill="x", pady=(16, 12))
        top = tk.Frame(card, bg=CARD)
        top.pack(fill="x")
        self.eject_button = ttk.Button(top, text="Eject", style="Quiet.TButton", command=self.eject)
        self.eject_button.pack(side="right")
        self.retry_button = ttk.Button(top, text="Retry", style="Quiet.TButton", command=self.retry)
        self.retry_button.pack(side="right", padx=8)
        self.name_label = self.label(top, size=24, bold=True, width=1)
        self.name_label.pack(side="left", fill="x", expand=True)
        self.status_label = self.label(card, size=13, color=SOFT, width=1)
        self.status_label.pack(fill="x", pady=(2, 10))
        self.bar = ttk.Progressbar(card, style="Copy.Horizontal.TProgressbar", maximum=1000)
        self.bar.pack(fill="x")
        self.file_label = self.label(card, size=11, color=MUTED, width=1)
        self.file_label.pack(fill="x", pady=(6, 10))
        tiles = tk.Frame(card, bg=CARD)
        tiles.pack(fill="x")
        self.tiles = {}
        for column, (key, title) in enumerate((("copied", "Copied"), ("skipped", "Already saved"),
                                               ("failed", "Failed"), ("session", "Copied since opening"))):
            tiles.columnconfigure(column, weight=1, uniform="tile")
            tile = tk.Frame(tiles, bg=CARD)
            tile.grid(row=0, column=column, sticky="ew")
            self.tiles[key] = self.label(tile, "0", 20, bold=True)
            self.tiles[key].pack(fill="x")
            self.label(tile, title, 11, MUTED).pack(fill="x")

    def build_disks(self, page):
        card = self.card(page, fill="x")
        self.label(card, "Disks", 13, bold=True).pack(fill="x", pady=(0, 6))
        self.empty_label = self.label(card, "Disks you insert are listed here.", color=MUTED)
        self.empty_label.pack(fill="x")
        columns = (("disk", "Disk", 220, "w"), ("status", "Status", 190, "w"), ("copied", "Copied", 80, "e"),
                   ("skipped", "Already saved", 100, "e"), ("failed", "Failed", 70, "e"))
        self.tree = ttk.Treeview(card, columns=[c[0] for c in columns], show="headings", height=4,
                                 selectmode="browse")
        for key, title, width, anchor in columns:
            self.tree.heading(key, text=title, anchor=anchor)
            self.tree.column(key, width=width, anchor=anchor)
        self.tree.tag_configure("good", foreground=OK)
        self.tree.tag_configure("bad", foreground=WARN)

    def build_log(self, page):
        card = self.card(page, fill="both", expand=True, pady=(12, 0))
        top = tk.Frame(card, bg=CARD)
        top.pack(fill="x", pady=(0, 6))
        self.label(top, "Activity", 13, bold=True).pack(side="left")
        ttk.Button(top, text="Open full log", style="Quiet.TButton",
                   command=lambda: subprocess.Popen(["open", "-t", str(LOG_PATH)])).pack(side="right")
        self.log_text = tk.Text(card, height=6, wrap="word", state="disabled", relief="flat", borderwidth=0,
                                highlightthickness=0, bg=CARD, fg=MUTED, selectbackground=ACCENT,
                                font=("Menlo", 11), spacing3=3)
        scroll = ttk.Scrollbar(card, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

    # ---- buttons

    def choose_folder(self):
        chosen = filedialog.askdirectory(parent=self.root, title="Choose where files are saved",
                                         initialdir=str(self.copier.dest or Path.home()), mustexist=True)
        if chosen:
            self.copier.dest = Path(chosen)
            self.copier.log(f"Save folder set to {chosen}")
            try:
                save_config({**load_config(), "destination": chosen})
            except OSError as err:
                self.copier.log(f"The save folder could not be remembered for next time: {err}")

    def open_folder(self):
        if self.copier.dest:
            subprocess.Popen(["open", str(self.copier.dest)])

    def retry(self):
        if self.shown:
            self.copier.start(copy_disk, self.shown)

    def eject(self):
        if self.shown:
            self.copier.start(eject_by_hand, self.shown)

    # ---- drawing

    def refresh(self):
        with self.copier.lock:
            connected = list(self.copier.disks.values())
            disks = connected + self.copier.history
        self.refresh_log()
        self.refresh_table(disks)

        dest = self.copier.dest
        self.dest_label.configure(text=f"Saving to {dest}" if dest else "Choose a folder to save files in")
        self.open_button.state(["!disabled" if dest else "disabled"])

        # Show the row the user clicked, else the disk being copied, else any connected disk.
        selected = [self.rows[row] for row in self.tree.selection() if row in self.rows]
        busy = [d for d in connected if d.status in BUSY]
        self.shown = next(iter(selected + busy + connected), None)
        self.draw_current(self.shown, connected)
        self.root.after(500, self.refresh)

    def refresh_log(self):
        lines = []
        while True:
            try:
                lines.append(self.copier.messages.get_nowait())
            except queue.Empty:
                break
        if lines:
            at_end = self.log_text.yview()[1] >= 0.999   # do not scroll away from what is being read
            self.log_text.configure(state="normal")
            self.log_text.insert("end", "\n".join(lines) + "\n")
            self.log_text.configure(state="disabled")
            if at_end:
                self.log_text.see("end")

    def refresh_table(self, disks):
        self.rows = {str(id(disk)): disk for disk in disks}
        for row in self.tree.get_children():
            if row not in self.rows:
                self.tree.delete(row)
        for index, (row, disk) in enumerate(self.rows.items()):
            values = (disk.name, STATUS_TEXT.get(disk.status, disk.status),
                      f"{disk.copied:,}", f"{disk.skipped:,}", f"{disk.failed:,}")
            tag = "good" if disk.status in GOOD else "bad" if disk.status in BAD else ""
            if not self.tree.exists(row):
                self.tree.insert("", index, iid=row)
            self.tree.item(row, values=values, tags=(tag,))
            self.tree.move(row, "", index)
        if disks:
            self.empty_label.pack_forget()
            self.tree.pack(fill="x")
        else:
            self.tree.pack_forget()
            self.empty_label.pack(fill="x")

    def draw_current(self, disk, connected):
        idle = disk is not None and disk in connected and disk.status not in BUSY
        self.eject_button.state(["!disabled" if idle else "disabled"])
        self.retry_button.state(["!disabled" if idle and disk.status in BAD else "disabled"])
        self.tiles["session"].configure(text=f"{self.copier.session_copied:,}")
        if disk is None:
            self.name_label.configure(text="Ready for a disk")
            self.status_label.configure(text="Insert a CD, DVD, memory card or USB drive.", fg=SOFT)
            self.bar.configure(value=0)
            self.file_label.configure(text="")
            for key in ("copied", "skipped", "failed"):
                self.tiles[key].configure(text="0", fg=TEXT)
            return
        status = STATUS_TEXT.get(disk.status, disk.status)
        if disk.total:
            handled = min(disk.total, disk.copied + disk.skipped + disk.failed)
            status += (f"  ·  {handled:,} of {disk.total:,} files  ·  "
                       f"{format_size(disk.bytes_done)} of {format_size(disk.bytes_total)}")
        color = OK if disk.status in GOOD else WARN if disk.status in BAD else SOFT
        self.name_label.configure(text=disk.name)
        self.status_label.configure(text=status, fg=color)
        done = disk.bytes_done / disk.bytes_total if disk.bytes_total else float(disk.status in GOOD)
        self.bar.configure(value=1000 * done)
        self.file_label.configure(text=disk.current_file if disk.status == "copying" else "")
        for key in ("copied", "skipped", "failed"):
            self.tiles[key].configure(text=f"{getattr(disk, key):,}")
        self.tiles["failed"].configure(fg=WARN if disk.failed else TEXT)

    def on_close(self):
        self.copier.stop.set()
        self.copier.log("Closed.")
        self.root.withdraw()
        self.root.update_idletasks()
        for worker in list(self.copier.workers):
            worker.join(timeout=10)
        self.root.destroy()


def only_copy_running():
    """Hold a lock file while running, so two windows never copy the same disk. None if already running."""
    APP_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(APP_DIR / "running.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle
    except OSError:
        handle.close()
        return None


def main():
    root = tk.Tk()
    lock = only_copy_running()
    if lock is None:
        root.withdraw()
        messagebox.showinfo("Photo Copier", "Photo Copier is already open.")
        return
    copier = Copier()
    saved = load_config().get("destination")
    if saved:
        copier.dest = Path(saved)   # if its drive is not connected, disks wait for it
    PhotoCopierWindow(root, copier)
    threading.Thread(target=watch, args=(copier,), name="disk watcher", daemon=True).start()
    root.mainloop()


if __name__ == "__main__":
    main()
