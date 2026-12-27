"""Run with: python3 -m unittest discover tests"""
import errno
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import photo_copier_mac as app

BLANK = b"Type: DVD-R   Name: /dev/disk4\nSessions: 0   Tracks: 0\nWritability: appendable, blank, overwritable\n"
DVD = {"Ejectable": True, "OpticalMediaType": "DVD-R", "DeviceNode": "/dev/disk4", "ParentWholeDisk": "disk4"}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.volumes, self.dest = self.tmp / "Volumes", self.tmp / "saved"
        self.volumes.mkdir()
        self.dest.mkdir()
        self.info = {}          # volume name -> diskutil answer
        self.drutil = b"Type: No Media Inserted"
        self.commands, self.notices = [], []
        for name, value in {
            "VOLUMES": self.volumes, "LOG_PATH": self.tmp / "log", "run": self.fake_run,
            "is_mounted": lambda p: Path(p).is_dir(), "volume_info": lambda p: self.info.get(Path(p).name),
            "same_volume": lambda a, b: False, "notify": lambda *a: self.notices.append(a),
            "POLL_SECONDS": 0.02, "BLANK_POLL_SECONDS": 0.02, "BLANK_CONFIRM_SECONDS": 0.3,
        }.items():
            patch = mock.patch.object(app, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.copier = app.Copier()
        self.copier.dest = self.dest

    def fake_run(self, *command, timeout=0):
        self.commands.append(command)
        if command[:2] == ("drutil", "status"):
            return 0, self.drutil, ""
        if command[1] == "eject":   # both diskutil and drutil open the tray
            for volume in self.volumes.iterdir():
                if self.info.get(volume.name, {}).get("DeviceNode") in command or command[0] == "drutil":
                    shutil.rmtree(volume)
        return 0, b"", ""

    def insert(self, name, files, info=DVD):
        self.info[name] = info
        staging = self.tmp / "staging"
        for path, data in files.items():
            (staging / path).parent.mkdir(parents=True, exist_ok=True)
            (staging / path).write_bytes(data)
        staging.mkdir(exist_ok=True)
        staging.rename(self.volumes / name)
        return self.volumes / name

    def start_watching(self):
        thread = threading.Thread(target=app.watch, args=(self.copier,))
        thread.start()

        def end():
            self.copier.stop.set()
            thread.join()
            for worker in self.copier.workers:
                worker.join()
        self.addCleanup(end)

    def wait(self, condition):
        limit = time.time() + 5
        while not condition():
            self.assertLess(time.time(), limit, f"timed out; notices: {self.notices}")
            time.sleep(0.01)

    def saved(self):
        return sorted(str(p.relative_to(self.dest)) for p in self.dest.rglob("*") if p.is_file())


class Watching(Base):
    def test_disc_with_files_is_never_ejected_as_blank(self):
        """The logged failure: the drive answers "blank" while a half-saved disc is being copied."""
        self.drutil = BLANK
        files = {f"day/IMG_{n}.JPG": bytes([n]) * 100 for n in range(30)}
        (self.dest / "100825_1245" / "day").mkdir(parents=True)
        for n in range(5):
            (self.dest / "100825_1245" / "day" / f"IMG_{n}.JPG").write_bytes(bytes([n]) * 100)
        real = app.copy_file

        def slow(*args):
            time.sleep(0.03)   # the copy lasts far longer than the blank confirmation time
            return real(*args)
        with mock.patch.object(app, "copy_file", slow):
            self.insert("100825_1245", files)
            self.start_watching()
            self.wait(lambda: self.copier.history)
            self.wait(lambda: self.copier.history[0].status == "ejected")
        disk = self.copier.history[0]
        self.assertEqual((disk.copied, disk.skipped, disk.failed), (25, 5, 0))
        self.assertNotIn(("drutil", "eject"), self.commands)
        self.wait(lambda: self.notices)
        self.assertEqual([n[0] for n in self.notices], ["100825_1245 ejected"])

    def test_blank_disc_is_ejected_after_a_steady_answer(self):
        self.drutil = BLANK
        self.start_watching()
        time.sleep(0.15)
        self.assertNotIn(("drutil", "eject"), self.commands)
        self.wait(lambda: self.notices)
        self.assertEqual(self.notices[0][0], "Blank disc ejected")

    def test_slow_disc_that_mounts_after_a_blank_answer_is_copied(self):
        self.drutil = BLANK
        self.start_watching()
        time.sleep(0.15)
        self.insert("SLOW", {"a.jpg": b"1"})
        self.wait(lambda: self.saved() == ["SLOW/a.jpg"])
        self.assertNotIn(("drutil", "eject"), self.commands)

    def test_installer_is_ignored(self):
        dmg = {"Ejectable": True, "RemovableMediaOrExternalDevice": True, "BusProtocol": "Disk Image"}
        self.insert("Some App", {"Some.app/Contents/x": b"1"}, dmg)
        self.start_watching()
        time.sleep(0.2)
        self.assertEqual(self.saved(), [])
        self.assertTrue((self.volumes / "Some App").is_dir())

    def test_removing_a_finished_disk_notifies_once(self):
        path = self.insert("CARD", {"a.jpg": b"1"})
        with mock.patch.object(app, "scan", lambda s: ([], [OSError(errno.EIO, "bad")])):
            self.start_watching()
            self.wait(lambda: self.notices)
        shutil.rmtree(path)
        self.wait(lambda: len(self.notices) == 2)
        self.assertEqual(self.notices[1][0], "CARD ejected")


class Copying(Base):
    def copy(self, name, files):
        path = self.insert(name, files)
        disk = app.Disk(path, DVD)
        self.copier.disks[path] = disk
        app.copy_disk(self.copier, disk)
        return disk

    def test_disc_pulled_out_stops_with_one_message(self):
        real = app.copy_file

        def pull(copier, disk, src, *rest):
            if src.name == "3":
                shutil.rmtree(disk.path)
            return real(copier, disk, src, *rest)
        with mock.patch.object(app, "copy_file", pull):
            disk = self.copy("D", {str(n): b"x" for n in range(9)})
        self.assertEqual((disk.status, disk.copied, disk.failed), ("removed early", 3, 0))
        self.assertIn("6 of 9", (self.tmp / "log").read_text())

    def test_unreadable_folder_keeps_the_disk_in(self):
        real = app.scan
        with mock.patch.object(app, "scan", lambda s: (real(s)[0], [OSError(errno.EIO, "bad", "folder")])):
            disk = self.copy("D", {"a": b"x"})
        self.assertEqual((disk.status, disk.failed), ("failed", 1))
        self.assertTrue(disk.path.is_dir())

    def test_different_file_with_same_name_and_size_is_kept(self):
        self.copy("D", {"a.ifo": b"first"})
        saved = self.dest / "D" / "a.ifo"
        os.utime(saved, (1, 1))
        self.assertEqual(self.copy("D", {"a.ifo": b"other"}).copied, 1)
        self.assertEqual(self.saved(), ["D/a (1).ifo", "D/a.ifo"])
        self.assertEqual(self.copy("D", {"a.ifo": b"other"}).skipped, 1)

    def test_hidden_files_are_left_out_and_no_part_files_remain(self):
        self.copy("D", {"a": b"x", "._a": b"x", ".Trashes/b": b"x"})
        self.assertEqual(self.saved(), ["D/a"])

    def test_disk_with_save_folder_is_left_alone(self):
        with mock.patch.object(app, "same_volume", lambda a, b: True):
            disk = self.copy("SSD", {"a": b"x"})
        self.assertEqual((disk.status, self.saved()), ("save drive", []))
        self.assertTrue(disk.path.is_dir())

    def test_full_save_drive_stops_the_copy(self):
        with mock.patch.object(app, "copy_file", side_effect=OSError(errno.ENOSPC, "full")):
            disk = self.copy("D", {str(n): b"x" for n in range(9)})
        self.assertEqual((disk.status, disk.failed), ("failed", 0))


class BlankAnswers(unittest.TestCase):
    def test_answers(self):
        self.assertTrue(app.looks_blank(BLANK.decode()))
        self.assertFalse(app.looks_blank("Type: No Media Inserted"))
        self.assertFalse(app.looks_blank(""))
        self.assertFalse(app.looks_blank("Sessions: 1  Tracks: 1\nWritability: appendable, blank"))
        self.assertFalse(app.looks_blank("Space Used: 01:00:00  blocks: 2200000 / 4.5GB\nWritability: blank"))


if __name__ == "__main__":
    unittest.main()
