#!/usr/bin/env python3
"""Tests for ezproton.

Run from the repository root:  python3 -m unittest discover tests

Every test runs the real `ezproton` program against a fake `proton-drive`. The fake lives at the
bottom of this file: when this file is run as `test_ezproton.py --fake-proton-drive ...` it acts
like Proton's CLI and keeps its "Drive" in a temporary folder. No test touches a real account.
"""

import fcntl
import fnmatch
import hashlib
import json
import os
import pty
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
EZPROTON = HERE.parent / "ezproton"
ROOT_NAME = "my-files"
BACKUP_ROOT = "/my-files/Backups/testhost"


# --------------------------------------------------------------------------------------------
# Test helpers
# --------------------------------------------------------------------------------------------


class EzTestCase(unittest.TestCase):
    """A fresh home folder, config, state, desktop trash and fake Drive for every test."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ezproton-test-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.config = self.home / ".config" / "ezproton"
        self.state = self.home / ".local" / "state" / "ezproton"
        self.trash = self.home / ".local" / "share" / "Trash"
        self.drive_root = self.tmp / "drive"
        self.drive_root.mkdir()
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "proton-drive"
        fake.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).resolve()}" --fake-proton-drive "$@"\n'
        )
        fake.chmod(0o755)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin",
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_STATE_HOME": str(self.home / ".local" / "state"),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "XDG_DATA_HOME": str(self.home / ".local" / "share"),
            "FAKE_PD_ROOT": str(self.drive_root),
            "NO_COLOR": "1",
            "LANG": "C.UTF-8",
        }
        self.settings(f"backup-root = {BACKUP_ROOT}\n")

    def tearDown(self):
        for path in self.tmp.rglob("*"):
            try:
                if path.is_dir() and not path.is_symlink():
                    path.chmod(0o755)
                elif not path.is_symlink():
                    path.chmod(0o644)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # Running ezproton ------------------------------------------------------------------------

    def run_ez(self, *args, env=None, input=None, cwd=None):
        full_env = dict(self.env, **(env or {}))
        return subprocess.run(
            [sys.executable, str(EZPROTON), *args],
            env=full_env,
            input=input,
            capture_output=True,
            text=True,
            cwd=cwd or str(self.home),
            timeout=120,
        )

    def ok(self, *args, **kwargs):
        result = self.run_ez(*args, **kwargs)
        self.assertEqual(result.returncode, 0, f"ezproton {' '.join(args)} failed:\n{result.stdout}\n{result.stderr}")
        return result

    def run_tty(self, *args, answers=(), env=None, timeout=60):
        """Run ezproton in a pseudo-terminal, sending each answer when output goes quiet."""
        full_env = dict(self.env, **(env or {}))
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(self.home)
            os.execve(sys.executable, [sys.executable, str(EZPROTON), *args], full_env)
        output = b""
        pending = list(answers)
        deadline = time.time() + timeout
        while time.time() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.5)
            if ready:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output += chunk
            elif pending:
                os.write(fd, (pending.pop(0) + "\n").encode())
        _, status = os.waitpid(pid, 0)
        os.close(fd)
        return os.waitstatus_to_exitcode(status), output.decode(errors="replace")

    # Config ----------------------------------------------------------------------------------

    def write_config(self, name, text):
        self.config.mkdir(parents=True, exist_ok=True)
        (self.config / name).write_text(text)

    def settings(self, text):
        self.write_config("settings", text)

    def backup(self, *lines):
        self.write_config("backup", "\n".join(lines) + "\n")

    def sync(self, *lines):
        self.write_config("sync", "\n".join(lines) + "\n")

    def exclude(self, *lines):
        self.write_config("exclude", "\n".join(lines) + "\n")

    # Local files -----------------------------------------------------------------------------

    def mkfile(self, relative, content="x", mtime=None):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def read(self, relative):
        path = self.home / relative
        return path.read_text() if path.exists() else None

    def desktop_trash(self):
        """Names in the desktop trash, with their original paths."""
        info = self.trash / "info"
        items = {}
        if info.is_dir():
            for entry in info.glob("*.trashinfo"):
                text = entry.read_text()
                match = re.search(r"^Path=(.*)$", text, re.M)
                items[entry.name[: -len(".trashinfo")]] = match.group(1) if match else None
        return items

    # Fake Drive ------------------------------------------------------------------------------

    def drive(self):
        return FakeDrive(self.drive_root)

    def drive_put(self, path, content, mtime=None):
        """Create or change a file on the fake Drive, as another device would."""
        with self.drive() as d:
            d.put_file(path, content.encode(), mtime)

    def drive_read(self, path):
        with self.drive() as d:
            node = d.resolve_live(path)
            return None if node is None or node["type"] != "file" else d.content(node).decode()

    def drive_exists(self, path):
        with self.drive() as d:
            return d.resolve_live(path) is not None

    def drive_trash_names(self):
        with self.drive() as d:
            return [n["name"] for n in d.trashed_top()]

    def drive_revisions(self, path):
        with self.drive() as d:
            node = d.resolve_live(path)
            return len(node["revisions"]) if node else 0

    def drive_trash(self, path):
        with self.drive() as d:
            d.trash(d.resolve_live(path))

    def calls(self):
        log = self.drive_root / "calls.log"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]

    def calls_of(self, command):
        return [c for c in self.calls() if c[1:2] == [command] or c[:2] == ["filesystem", command]]

    def listed_folders(self):
        """Names of the Drive folders ezproton listed (by name or by ID)."""
        with self.drive() as d:
            names = []
            for call in self.calls_of("list"):
                path = call[-1]
                last = d.split(path)[-1] if d.split(path) else ""
                node = d.db["nodes"].get(last)
                names.append(node["name"] if node else last)
            return names

    def clear_calls(self):
        log = self.drive_root / "calls.log"
        if log.exists():
            log.unlink()


# --------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------


class CommandLineTests(EzTestCase):
    def test_no_arguments_shows_help_and_does_nothing(self):
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt")
        result = self.ok()
        self.assertIn("Usage", result.stdout)
        self.assertEqual(self.calls(), [])

    def test_help_and_version(self):
        self.assertIn("ezproton backup", self.ok("--help").stdout)
        self.assertRegex(self.ok("--version").stdout, r"ezproton \d+\.\d+")

    def test_unknown_command_is_an_error(self):
        result = self.run_ez("bakup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("bakup", result.stderr)

    def test_unknown_option_is_an_error(self):
        self.assertEqual(self.run_ez("backup", "--dry").returncode, 1)
        self.assertEqual(self.run_ez("last", "--files").returncode, 1)

    def test_path_argument_must_match_a_configured_entry(self):
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt")
        (self.home / "Other").mkdir()
        result = self.run_ez("backup", str(self.home / "Other"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("Documents", result.stderr)
        self.assertEqual(self.calls_of("upload"), [])

    def test_path_from_the_wrong_list_says_so(self):
        self.backup("~/Documents")
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Documents/a.txt")
        self.mkfile("Music/song.mp3")
        result = self.run_ez("backup", str(self.home / "Music"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("sync", result.stderr.lower())

    def test_relative_path_argument_is_resolved_from_the_current_folder(self):
        self.backup("~/Documents", "~/Work")
        self.mkfile("Documents/a.txt")
        self.mkfile("Work/b.txt")
        self.ok("backup", ".", cwd=str(self.home / "Documents"))
        self.assertTrue(self.drive_exists(f"{BACKUP_ROOT}/Documents/a.txt"))
        self.assertFalse(self.drive_exists(f"{BACKUP_ROOT}/Work"))

    def test_double_dash_allows_paths_starting_with_a_dash(self):
        self.backup("~/-notes")
        self.mkfile("-notes/a.txt")
        self.ok("backup", "--", "-notes", cwd=str(self.home))
        self.assertTrue(self.drive_exists(f"{BACKUP_ROOT}/-notes/a.txt"))


# --------------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------------


class ConfigTests(EzTestCase):
    def test_comments_spaces_windows_line_endings_and_duplicates_are_ignored(self):
        self.write_config("backup", "  # comment\r\n\r\n   ~/Documents/   \r\n~/Documents\r\n")
        self.write_config("exclude", " node_modules \r\n#x\r\n")
        self.mkfile("Documents/a.txt")
        self.mkfile("Documents/node_modules/dep.js")
        self.ok("backup")
        self.assertTrue(self.drive_exists(f"{BACKUP_ROOT}/Documents/a.txt"))
        self.assertFalse(self.drive_exists(f"{BACKUP_ROOT}/Documents/node_modules"))

    def test_relative_paths_in_config_are_refused(self):
        self.backup("Documents")
        self.mkfile("Documents/a.txt")
        result = self.run_ez("backup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Documents", result.stderr)
        self.assertEqual(self.calls_of("upload"), [])

    def test_drive_path_must_be_inside_my_files(self):
        self.sync("~/Music : /Music")
        self.mkfile("Music/a.mp3")
        self.assertEqual(self.run_ez("sync").returncode, 1)

    def test_backup_root_must_be_inside_my_files(self):
        self.settings("backup-root = /Backups\n")
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt")
        self.assertEqual(self.run_ez("backup").returncode, 1)

    def test_custom_separator(self):
        self.settings(f"backup-root = {BACKUP_ROOT}\nseparator = |\n")
        self.sync("~/Music | /my-files/Music")
        self.mkfile("Music/a.mp3", "song")
        self.ok("sync")
        self.assertEqual(self.drive_read("/my-files/Music/a.mp3"), "song")

    def test_escaped_separator_in_a_path(self):
        self.sync(r"~/Times 12\:30 : /my-files/Times")
        self.mkfile("Times 12:30/a.txt", "t")
        self.ok("sync")
        self.assertEqual(self.drive_read("/my-files/Times/a.txt"), "t")

    def test_invalid_separator_is_refused(self):
        self.settings("separator = /\n")
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt")
        self.assertEqual(self.run_ez("backup").returncode, 1)

    def test_same_folder_in_backup_and_sync_is_refused(self):
        self.backup("~/Music")
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a.mp3")
        result = self.run_ez("backup")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.calls_of("upload"), [])

    def test_two_backup_folders_with_the_same_name_are_refused(self):
        self.backup("~/Work/notes", "~/School/notes")
        self.mkfile("Work/notes/a.txt")
        self.mkfile("School/notes/b.txt")
        result = self.run_ez("backup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("notes", result.stderr)

    def test_overlapping_folders_are_refused(self):
        self.backup("~/Documents")
        self.sync("~/Documents/School : /my-files/School")
        self.mkfile("Documents/School/a.txt")
        self.assertEqual(self.run_ez("sync").returncode, 1)

    def test_backup_root_inside_a_synced_drive_folder_is_refused(self):
        self.backup("~/Documents")
        self.sync("~/Stuff : /my-files/Backups")
        self.mkfile("Documents/a.txt")
        self.mkfile("Stuff/b.txt")
        self.assertEqual(self.run_ez("backup").returncode, 1)

    def test_overlapping_sync_drive_folders_are_refused(self):
        self.sync("~/Music : /my-files/Media", "~/Videos : /my-files/Media/Videos")
        self.mkfile("Music/a.mp3")
        self.mkfile("Videos/b.mp4")
        self.assertEqual(self.run_ez("sync").returncode, 1)

    def test_missing_local_folder_stops_before_changing_anything(self):
        self.backup("~/Documents", "~/Gone")
        self.mkfile("Documents/a.txt")
        result = self.run_ez("backup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Gone", result.stderr)
        self.assertEqual(self.calls_of("upload"), [])

    def test_exclude_line_with_a_slash_is_ignored_with_a_warning(self):
        self.backup("~/Documents")
        self.exclude("sub/a.txt")
        self.mkfile("Documents/sub/a.txt")
        result = self.ok("backup")
        self.assertIn("sub/a.txt", result.stderr)
        self.assertTrue(self.drive_exists(f"{BACKUP_ROOT}/Documents/sub/a.txt"))

    def test_hostname_default_for_backup_root(self):
        self.settings("")
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt")
        self.ok("backup")
        host = os.uname().nodename
        self.assertTrue(self.drive_exists(f"/my-files/Backups/{host}/Documents/a.txt"))


# --------------------------------------------------------------------------------------------
# Backup
# --------------------------------------------------------------------------------------------


class BackupTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.backup("~/Documents")
        self.root = f"{BACKUP_ROOT}/Documents"

    def test_first_backup_uploads_files_but_not_excluded_names_or_symlinks(self):
        self.exclude("node_modules", "*.iso")
        self.mkfile("Documents/a.txt", "A")
        self.mkfile("Documents/sub/b.txt", "B")
        self.mkfile("Documents/proj/node_modules/dep.js")
        self.mkfile("Documents/big.iso")
        os.symlink("/etc/hostname", self.home / "Documents/link")
        self.ok("backup")
        self.assertEqual(self.drive_read(f"{self.root}/a.txt"), "A")
        self.assertEqual(self.drive_read(f"{self.root}/sub/b.txt"), "B")
        self.assertTrue(self.drive_exists(f"{self.root}/proj"))
        self.assertFalse(self.drive_exists(f"{self.root}/proj/node_modules"))
        self.assertFalse(self.drive_exists(f"{self.root}/big.iso"))
        self.assertFalse(self.drive_exists(f"{self.root}/link"))

    def test_a_file_can_be_listed_instead_of_a_folder(self):
        self.backup("~/notes.md")
        self.mkfile("notes.md", "n")
        self.ok("backup")
        self.assertEqual(self.drive_read(f"{BACKUP_ROOT}/notes.md"), "n")

    def test_unchanged_files_are_not_uploaded_again(self):
        self.mkfile("Documents/a.txt", "A")
        self.ok("backup")
        self.clear_calls()
        self.ok("backup")
        self.assertEqual(self.calls_of("upload"), [])

    def test_changed_file_becomes_a_new_version(self):
        self.mkfile("Documents/a.txt", "v1")
        self.ok("backup")
        self.mkfile("Documents/a.txt", "version 2", mtime=time.time() + 5)
        self.ok("backup")
        self.assertEqual(self.drive_read(f"{self.root}/a.txt"), "version 2")
        self.assertEqual(self.drive_revisions(f"{self.root}/a.txt"), 2)

    def test_deleted_file_goes_to_drive_trash(self):
        self.mkfile("Documents/a.txt")
        self.mkfile("Documents/b.txt")
        self.ok("backup")
        (self.home / "Documents/a.txt").unlink()
        self.ok("backup")
        self.assertFalse(self.drive_exists(f"{self.root}/a.txt"))
        self.assertTrue(self.drive_exists(f"{self.root}/b.txt"))
        self.assertIn("a.txt", self.drive_trash_names())

    def test_deleted_folder_is_trashed_as_one_item(self):
        self.mkfile("Documents/old/x.txt")
        self.mkfile("Documents/old/y.txt")
        self.mkfile("Documents/keep.txt")
        self.ok("backup")
        shutil.rmtree(self.home / "Documents/old")
        self.ok("backup")
        self.assertEqual(self.drive_trash_names(), ["old"])
        self.assertTrue(self.drive_exists(f"{self.root}/keep.txt"))

    def test_own_mode_leaves_files_added_on_drive_alone(self):
        self.mkfile("Documents/a.txt")
        self.ok("backup")
        self.drive_put(f"{self.root}/added-by-hand.txt", "manual")
        self.ok("backup")
        self.assertEqual(self.drive_read(f"{self.root}/added-by-hand.txt"), "manual")

    def test_mirror_mode_trashes_files_added_on_drive(self):
        self.backup("~/Documents : mirror")
        self.mkfile("Documents/a.txt")
        self.ok("backup")
        self.drive_put(f"{self.root}/added-by-hand.txt", "manual")
        self.ok("backup")
        self.assertFalse(self.drive_exists(f"{self.root}/added-by-hand.txt"))
        self.assertIn("added-by-hand.txt", self.drive_trash_names())

    def test_mirror_mode_replaces_drive_content_that_differs(self):
        self.backup("~/Documents : mirror")
        self.mkfile("Documents/a.txt", "laptop")
        self.ok("backup")
        self.drive_put(f"{self.root}/a.txt", "changed on drive")
        self.ok("backup")
        self.assertEqual(self.drive_read(f"{self.root}/a.txt"), "laptop")

    def test_newly_excluded_file_is_trashed_on_drive(self):
        self.mkfile("Documents/a.txt")
        self.mkfile("Documents/b.log")
        self.ok("backup")
        self.exclude("*.log")
        self.ok("backup")
        self.assertFalse(self.drive_exists(f"{self.root}/b.log"))
        self.assertTrue(self.drive_exists(f"{self.root}/a.txt"))

    def test_unreadable_file_is_skipped_and_its_drive_copy_kept(self):
        self.mkfile("Documents/a.txt", "A")
        secret = self.mkfile("Documents/s.txt", "S")
        self.ok("backup")
        self.mkfile("Documents/s.txt", "S2", mtime=time.time() + 5)
        secret.chmod(0)
        result = self.run_ez("backup")
        self.assertEqual(result.returncode, 2)
        self.assertIn("s.txt", result.stdout + result.stderr)
        self.assertEqual(self.drive_read(f"{self.root}/s.txt"), "S")

    def test_upload_failure_is_partial_and_retried_next_run(self):
        self.mkfile("Documents/a.txt", "A")
        self.mkfile("Documents/bad.txt", "B")
        result = self.run_ez("backup", env={"FAKE_PD_FAIL": "bad.txt"})
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.drive_exists(f"{self.root}/bad.txt"))
        self.ok("backup")
        self.assertEqual(self.drive_read(f"{self.root}/bad.txt"), "B")

    def test_lost_state_reuploads_and_deletes_nothing(self):
        self.mkfile("Documents/a.txt")
        self.mkfile("Documents/b.txt")
        self.ok("backup")
        shutil.rmtree(self.state)
        (self.home / "Documents/b.txt").unlink()
        self.ok("backup")
        self.assertTrue(self.drive_exists(f"{self.root}/b.txt"))
        (self.home / "Documents/a.txt").unlink()
        self.ok("backup")
        self.assertFalse(self.drive_exists(f"{self.root}/a.txt"))

    def test_deletion_limit_stops_before_changing_anything(self):
        self.settings(f"backup-root = {BACKUP_ROOT}\ndelete-limit = 2\n")
        for n in range(4):
            self.mkfile(f"Documents/f{n}.txt")
        self.ok("backup")
        for n in range(4):
            (self.home / f"Documents/f{n}.txt").unlink()
        self.mkfile("Documents/new.txt")
        result = self.run_ez("backup")
        self.assertEqual(result.returncode, 3)
        self.assertIn("--yes", result.stdout + result.stderr)
        self.assertTrue(self.drive_exists(f"{self.root}/f0.txt"))
        self.assertFalse(self.drive_exists(f"{self.root}/new.txt"))
        self.ok("backup", "--yes")
        self.assertFalse(self.drive_exists(f"{self.root}/f0.txt"))
        self.assertTrue(self.drive_exists(f"{self.root}/new.txt"))

    def test_offline_fails_before_doing_anything(self):
        self.mkfile("Documents/a.txt")
        result = self.run_ez("backup", env={"FAKE_PD_OFFLINE": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.drive_exists(f"{self.root}/a.txt"))

    def test_logged_out_mentions_how_to_log_in(self):
        self.mkfile("Documents/a.txt")
        result = self.run_ez("backup", env={"FAKE_PD_LOGGED_OUT": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("proton-drive auth login", result.stderr)

    def test_only_one_run_at_a_time(self):
        self.mkfile("Documents/a.txt")
        self.state.mkdir(parents=True, exist_ok=True)
        with open(self.state / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.run_ez("backup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("already running", result.stderr)
        self.assertFalse(self.drive_exists(f"{self.root}/a.txt"))


# --------------------------------------------------------------------------------------------
# Sync
# --------------------------------------------------------------------------------------------


class SyncTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        (self.home / "Music").mkdir()
        self.remote = "/my-files/Music"

    def first_sync(self):
        self.ok("sync")

    def test_first_sync_merges_both_ways_and_deletes_nothing(self):
        self.mkfile("Music/local.mp3", "L")
        self.drive_put(f"{self.remote}/remote.mp3", "R")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/local.mp3"), "L")
        self.assertEqual(self.read("Music/remote.mp3"), "R")
        self.assertEqual(self.drive_trash_names(), [])
        self.assertEqual(self.desktop_trash(), {})

    def test_first_sync_with_identical_files_transfers_nothing(self):
        self.mkfile("Music/same.mp3", "S")
        self.drive_put(f"{self.remote}/same.mp3", "S")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.calls_of("upload"), [])
        self.assertEqual(self.calls_of("download"), [])

    def test_first_sync_with_different_files_keeps_both(self):
        self.mkfile("Music/song.mp3", "laptop")
        self.drive_put(f"{self.remote}/song.mp3", "drive")
        self.ok("sync")
        self.assertEqual(self.read("Music/song.mp3"), "drive")
        conflicts = [p.name for p in (self.home / "Music").iterdir() if "conflict" in p.name]
        self.assertEqual(len(conflicts), 1)
        self.assertRegex(conflicts[0], r"^song \(conflict .+\)\.mp3$")
        self.assertEqual(self.read(f"Music/{conflicts[0]}"), "laptop")
        self.assertEqual(self.drive_read(f"{self.remote}/{conflicts[0]}"), "laptop")

    def test_local_change_is_uploaded(self):
        self.mkfile("Music/a.mp3", "v1")
        self.first_sync()
        self.mkfile("Music/a.mp3", "v2", mtime=time.time() + 5)
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/a.mp3"), "v2")

    def test_drive_change_is_downloaded_with_its_modification_time(self):
        self.mkfile("Music/a.mp3", "v1")
        self.first_sync()
        stamp = 1700000000
        self.drive_put(f"{self.remote}/a.mp3", "v2 from phone", mtime=stamp)
        self.ok("sync")
        self.assertEqual(self.read("Music/a.mp3"), "v2 from phone")
        self.assertEqual(int((self.home / "Music/a.mp3").stat().st_mtime), stamp)
        self.assertIn("a.mp3", self.desktop_trash())

    def test_new_file_on_drive_is_downloaded(self):
        self.first_sync()
        self.drive_put(f"{self.remote}/sub/new.mp3", "N")
        self.ok("sync")
        self.assertEqual(self.read("Music/sub/new.mp3"), "N")

    def test_both_changed_differently_is_a_conflict(self):
        self.mkfile("Music/a.mp3", "v1")
        self.first_sync()
        self.mkfile("Music/a.mp3", "laptop edit", mtime=time.time() + 5)
        self.drive_put(f"{self.remote}/a.mp3", "drive edit")
        self.ok("sync")
        self.assertEqual(self.read("Music/a.mp3"), "drive edit")
        conflict = [p.name for p in (self.home / "Music").iterdir() if "conflict" in p.name]
        self.assertEqual(len(conflict), 1)
        self.assertEqual(self.read(f"Music/{conflict[0]}"), "laptop edit")
        self.assertEqual(self.drive_read(f"{self.remote}/{conflict[0]}"), "laptop edit")

    def test_both_changed_to_the_same_content_transfers_nothing(self):
        self.mkfile("Music/a.mp3", "v1")
        self.first_sync()
        self.mkfile("Music/a.mp3", "same", mtime=time.time() + 5)
        self.drive_put(f"{self.remote}/a.mp3", "same")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.calls_of("upload"), [])
        self.assertEqual(self.calls_of("download"), [])

    def test_touched_but_unchanged_file_is_not_transferred(self):
        self.mkfile("Music/a.mp3", "v1")
        self.first_sync()
        os.utime(self.home / "Music/a.mp3", (time.time() + 9, time.time() + 9))
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.calls_of("upload"), [])

    def test_local_deletion_goes_to_drive_trash(self):
        self.mkfile("Music/a.mp3")
        self.mkfile("Music/b.mp3")
        self.first_sync()
        (self.home / "Music/a.mp3").unlink()
        self.ok("sync")
        self.assertFalse(self.drive_exists(f"{self.remote}/a.mp3"))
        self.assertIn("a.mp3", self.drive_trash_names())
        self.assertTrue(self.drive_exists(f"{self.remote}/b.mp3"))

    def test_drive_deletion_goes_to_desktop_trash(self):
        self.mkfile("Music/a.mp3", "A")
        self.first_sync()
        self.drive_trash(f"{self.remote}/a.mp3")
        self.ok("sync")
        self.assertFalse((self.home / "Music/a.mp3").exists())
        trash = self.desktop_trash()
        self.assertIn("a.mp3", trash)
        self.assertTrue(trash["a.mp3"].endswith("/Music/a.mp3"))
        self.assertEqual((self.trash / "files" / "a.mp3").read_text(), "A")

    def test_deleted_on_one_side_changed_on_the_other_keeps_the_change(self):
        self.mkfile("Music/a.mp3", "v1")
        self.mkfile("Music/b.mp3", "v1")
        self.first_sync()
        (self.home / "Music/a.mp3").unlink()
        self.drive_put(f"{self.remote}/a.mp3", "changed on drive")
        self.drive_trash(f"{self.remote}/b.mp3")
        self.mkfile("Music/b.mp3", "changed on laptop", mtime=time.time() + 5)
        self.ok("sync")
        self.assertEqual(self.read("Music/a.mp3"), "changed on drive")
        self.assertEqual(self.drive_read(f"{self.remote}/b.mp3"), "changed on laptop")

    def test_deleted_folders_are_mirrored(self):
        self.mkfile("Music/album/1.mp3")
        self.mkfile("Music/album/2.mp3")
        self.drive_put(f"{self.remote}/other/3.mp3", "3")
        self.first_sync()
        shutil.rmtree(self.home / "Music/album")
        self.drive_trash(f"{self.remote}/other")
        self.ok("sync")
        self.assertEqual(self.drive_trash_names().count("album"), 1)
        self.assertFalse((self.home / "Music/other").exists())
        self.assertIn("other", self.desktop_trash())

    def test_new_folders_are_created_on_both_sides(self):
        self.first_sync()
        (self.home / "Music/empty-local").mkdir()
        with self.drive() as d:
            d.mkdir_path(f"{self.remote}/empty-drive")
        self.ok("sync")
        self.assertTrue(self.drive_exists(f"{self.remote}/empty-local"))
        self.assertTrue((self.home / "Music/empty-drive").is_dir())

    def test_excluded_names_are_ignored_on_both_sides(self):
        self.exclude("*.tmp")
        self.mkfile("Music/a.tmp")
        self.drive_put(f"{self.remote}/b.tmp", "b")
        self.ok("sync")
        self.assertFalse(self.drive_exists(f"{self.remote}/a.tmp"))
        self.assertFalse((self.home / "Music/b.tmp").exists())
        (self.home / "Music/a.tmp").unlink()
        self.ok("sync")
        self.assertTrue(self.drive_exists(f"{self.remote}/b.tmp"))

    def test_missing_drive_folder_after_first_sync_is_not_treated_as_deleted(self):
        self.mkfile("Music/a.mp3")
        self.first_sync()
        self.drive_trash(self.remote)
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 1)
        self.assertTrue((self.home / "Music/a.mp3").exists())

    def test_drive_folder_is_created_on_first_sync(self):
        self.mkfile("Music/a.mp3", "A")
        self.sync("~/Music : /my-files/Media/Laptop Music")
        self.ok("sync")
        self.assertEqual(self.drive_read("/my-files/Media/Laptop Music/a.mp3"), "A")

    def test_deletion_limit_counts_both_sides(self):
        self.settings(f"backup-root = {BACKUP_ROOT}\ndelete-limit = 2\n")
        for n in range(2):
            self.mkfile(f"Music/l{n}.mp3")
            self.mkfile(f"Music/r{n}.mp3")
        self.first_sync()
        for n in range(2):
            (self.home / f"Music/l{n}.mp3").unlink()
            self.drive_trash(f"{self.remote}/r{n}.mp3")
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 3)
        self.assertTrue(self.drive_exists(f"{self.remote}/l0.mp3"))
        self.assertTrue((self.home / "Music/r0.mp3").exists())
        self.ok("sync", "--yes")
        self.assertFalse(self.drive_exists(f"{self.remote}/l0.mp3"))
        self.assertFalse((self.home / "Music/r0.mp3").exists())

    def test_sync_one_pair_by_path(self):
        self.sync("~/Music : /my-files/Music", "~/Videos : /my-files/Videos")
        self.mkfile("Music/a.mp3")
        self.mkfile("Videos/b.mp4")
        self.ok("sync", str(self.home / "Videos"))
        self.assertTrue(self.drive_exists("/my-files/Videos/b.mp4"))
        self.assertFalse(self.drive_exists("/my-files/Music/a.mp3"))

    def test_file_changed_during_the_run_is_left_for_next_time(self):
        # FAKE_PD_HOOK runs a shell command before every fake call, so a file can change
        # between ezproton's scan and its transfers.
        self.mkfile("Music/a.mp3", "v1")
        self.first_sync()
        self.mkfile("Music/a.mp3", "v2", mtime=time.time() + 5)
        target = self.home / "Music/a.mp3"
        hook = f"case \"$*\" in *upload*) printf v3 > '{target}'; touch -d '+60 seconds' '{target}';; esac"
        result = self.run_ez("sync", env={"FAKE_PD_HOOK": hook})
        self.assertIn(result.returncode, (0, 2))
        # The next run must settle on the newest content, without inventing a conflict.
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/a.mp3"), "v3")
        self.assertEqual(self.read("Music/a.mp3"), "v3")
        self.assertEqual([p.name for p in (self.home / "Music").iterdir()], ["a.mp3"])


# --------------------------------------------------------------------------------------------
# Time limits (issue #1)
# --------------------------------------------------------------------------------------------


class TimeoutTests(EzTestCase):
    """EZPROTON_CALL_TIMEOUT lowers the limit for quick calls, so the tests don't wait for long."""

    def test_uploads_have_no_time_limit(self):
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt", "A")
        self.ok("backup", env={"EZPROTON_CALL_TIMEOUT": "1", "FAKE_PD_SLOW": "upload=2.5"})
        self.assertEqual(self.drive_read(f"{BACKUP_ROOT}/Documents/a.txt"), "A")

    def test_downloads_have_no_time_limit(self):
        self.sync("~/Music : /my-files/Music")
        (self.home / "Music").mkdir()
        self.drive_put("/my-files/Music/a.mp3", "A")
        self.ok("sync", env={"EZPROTON_CALL_TIMEOUT": "1", "FAKE_PD_SLOW": "download=2.5"})
        self.assertEqual(self.read("Music/a.mp3"), "A")

    def test_a_hung_quick_call_times_out(self):
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt")
        started = time.time()
        result = self.run_ez("backup", env={"EZPROTON_CALL_TIMEOUT": "1", "FAKE_PD_SLOW": "info=5"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("timed out", result.stderr)
        self.assertLess(time.time() - started, 4.5)


# --------------------------------------------------------------------------------------------
# check, preview, last
# --------------------------------------------------------------------------------------------


class InspectionTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.backup("~/Documents")
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Documents/a.txt")
        self.mkfile("Music/song.mp3")

    def test_check_lists_entries_and_transfers_nothing(self):
        result = self.ok("check")
        self.assertIn("~/Documents", result.stdout)
        self.assertIn("~/Music", result.stdout)
        self.assertIn("/my-files/Music", result.stdout)
        self.assertEqual(self.calls_of("upload") + self.calls_of("download") + self.calls_of("trash"), [])

    def test_check_can_be_limited_to_one_feature(self):
        result = self.ok("check", "sync")
        self.assertIn("~/Music", result.stdout)
        self.assertNotIn("~/Documents", result.stdout)

    def test_check_reports_a_missing_folder(self):
        self.backup("~/Documents", "~/Gone")
        result = self.run_ez("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Gone", result.stdout + result.stderr)

    def test_preview_lists_actions_and_changes_nothing(self):
        self.drive_put("/my-files/Music/from-phone.mp3", "P")
        result = self.ok("preview")
        out = result.stdout
        self.assertRegex(out, r"upload.*a\.txt")
        self.assertRegex(out, r"upload.*song\.mp3")
        self.assertRegex(out, r"download.*from-phone\.mp3")
        self.assertFalse(self.drive_exists(f"{BACKUP_ROOT}/Documents/a.txt"))
        self.assertFalse((self.home / "Music/from-phone.mp3").exists())
        self.assertEqual(self.calls_of("upload") + self.calls_of("download"), [])

    def test_preview_shows_trash_actions(self):
        self.ok("backup")
        self.ok("sync")
        (self.home / "Documents/a.txt").unlink()
        self.drive_trash("/my-files/Music/song.mp3")
        out = self.ok("preview").stdout
        self.assertRegex(out, r"trash.*Drive.*a\.txt|a\.txt.*trash.*Drive")
        self.assertRegex(out, r"trash.*(locally|desktop).*song\.mp3|song\.mp3.*trash.*(locally|desktop)")
        self.assertTrue(self.drive_exists(f"{BACKUP_ROOT}/Documents/a.txt"))

    def test_preview_excluded_lists_skipped_paths(self):
        self.exclude("*.log")
        self.mkfile("Documents/debug.log")
        out = self.ok("preview", "backup", "--excluded").stdout
        self.assertIn("debug.log", out)
        self.assertIn("*.log", out)

    def test_preview_warns_about_the_deletion_limit(self):
        self.settings(f"backup-root = {BACKUP_ROOT}\ndelete-limit = 1\n")
        self.mkfile("Documents/b.txt")
        self.ok("backup")
        (self.home / "Documents/a.txt").unlink()
        (self.home / "Documents/b.txt").unlink()
        result = self.run_ez("preview", "backup")
        self.assertIn("--yes", result.stdout + result.stderr)

    def test_last_reports_each_run(self):
        self.ok("backup")
        out = self.ok("last").stdout
        self.assertIn("~/Documents", out)
        self.assertIn("success", out.lower())
        self.assertIn("~/Music", out)
        self.assertIn("never", out.lower())

    def test_last_reports_a_partial_run_and_its_log(self):
        self.mkfile("Documents/bad.txt")
        self.run_ez("backup", env={"FAKE_PD_FAIL": "bad.txt"})
        out = self.ok("last", "backup").stdout
        self.assertIn("partial", out.lower())
        self.assertIn("bad.txt", out)
        self.assertIn("Transfer summary", self.ok("last", "backup", "--log").stdout)


# --------------------------------------------------------------------------------------------
# undo
# --------------------------------------------------------------------------------------------


class UndoTests(EzTestCase):
    def test_undo_backup_trashes_new_uploads_and_restores_trashed_files(self):
        self.backup("~/Documents")
        root = f"{BACKUP_ROOT}/Documents"
        self.mkfile("Documents/old.txt", "O")
        self.ok("backup")
        (self.home / "Documents/old.txt").unlink()
        self.mkfile("Documents/new.txt", "N")
        self.ok("backup")
        self.ok("undo", "last", "backup", "--yes")
        self.assertFalse(self.drive_exists(f"{root}/new.txt"))
        self.assertEqual(self.drive_read(f"{root}/old.txt"), "O")

    def test_undo_lists_new_versions_for_manual_restore(self):
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt", "v1")
        self.ok("backup")
        self.mkfile("Documents/a.txt", "v2", mtime=time.time() + 5)
        self.ok("backup")
        result = self.run_ez("undo", "last", "backup", "--yes")
        self.assertEqual(result.returncode, 2)
        self.assertIn("a.txt", result.stdout)
        self.assertIn("version", result.stdout.lower())

    def test_undo_sync_restores_laptop_files(self):
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a.mp3", "laptop v1")
        self.mkfile("Music/b.mp3", "B")
        self.ok("sync")
        self.drive_put("/my-files/Music/a.mp3", "drive v2")
        self.drive_trash("/my-files/Music/b.mp3")
        self.drive_put("/my-files/Music/new.mp3", "N")
        self.ok("sync")
        self.ok("undo", "last", "sync", "--yes")
        self.assertEqual(self.read("Music/a.mp3"), "laptop v1")
        self.assertEqual(self.read("Music/b.mp3"), "B")
        self.assertFalse((self.home / "Music/new.mp3").exists())

    def test_undo_sync_conflict_restores_the_original_name(self):
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a.mp3", "v1")
        self.ok("sync")
        self.mkfile("Music/a.mp3", "laptop edit", mtime=time.time() + 5)
        self.drive_put("/my-files/Music/a.mp3", "drive edit")
        self.ok("sync")
        self.ok("undo", "last", "sync", "--yes")
        self.assertEqual(self.read("Music/a.mp3"), "laptop edit")
        self.assertEqual([p.name for p in (self.home / "Music").iterdir()], ["a.mp3"])
        with self.drive() as d:
            names = [c["name"] for c in d.children(d.resolve_live("/my-files/Music"))]
        self.assertEqual(names, ["a.mp3"])

    def test_undo_skips_items_changed_since_the_run(self):
        self.sync("~/Music : /my-files/Music")
        (self.home / "Music").mkdir()
        self.ok("sync")
        self.drive_put("/my-files/Music/new.mp3", "N")
        self.ok("sync")
        self.mkfile("Music/new.mp3", "edited after", mtime=time.time() + 5)
        result = self.run_ez("undo", "last", "sync", "--yes")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.read("Music/new.mp3"), "edited after")

    def test_a_run_can_only_be_undone_once(self):
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt")
        self.ok("backup")
        self.ok("undo", "last", "backup", "--yes")
        self.assertEqual(self.run_ez("undo", "last", "backup", "--yes").returncode, 1)

    def test_undo_without_a_terminal_needs_yes(self):
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt")
        self.ok("backup")
        result = self.run_ez("undo", "last", "backup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--yes", result.stderr)
        self.assertTrue(self.drive_exists(f"{BACKUP_ROOT}/Documents/a.txt"))

    def test_next_backup_after_undo_redoes_the_same_work(self):
        self.backup("~/Documents")
        self.mkfile("Documents/a.txt")
        self.ok("backup")
        self.ok("undo", "last", "backup", "--yes")
        self.assertFalse(self.drive_exists(f"{BACKUP_ROOT}/Documents/a.txt"))
        self.ok("backup")
        self.assertTrue(self.drive_exists(f"{BACKUP_ROOT}/Documents/a.txt"))

    def _trash_with_a_same_named_blocker(self):
        """Trash essay.txt through a backup, with an older same-named item ahead of it in the trash."""
        self.backup("~/Documents")
        self.drive_put("/my-files/Elsewhere/essay.txt", "someone else's")
        self.drive_trash("/my-files/Elsewhere/essay.txt")
        self.mkfile("Documents/essay.txt", "mine")
        self.ok("backup")
        (self.home / "Documents/essay.txt").unlink()
        self.ok("backup")
        self.assertEqual(self.drive_trash_names(), ["essay.txt", "essay.txt"])

    def test_undo_with_a_same_named_item_ahead_defaults_to_manual(self):
        self._trash_with_a_same_named_blocker()
        result = self.run_ez("undo", "last", "backup", "--yes")
        self.assertEqual(result.returncode, 2)
        self.assertIn("drive.proton.me", result.stdout)
        self.assertFalse(self.drive_exists(f"{BACKUP_ROOT}/Documents/essay.txt"))
        self.assertEqual(self.drive_trash_names(), ["essay.txt", "essay.txt"])

    def test_undo_can_move_same_named_items_aside(self):
        self._trash_with_a_same_named_blocker()
        code, out = self.run_tty("undo", "last", "backup", "--yes", answers=["s"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.drive_read(f"{BACKUP_ROOT}/Documents/essay.txt"), "mine")
        self.assertEqual(self.drive_trash_names(), ["essay.txt"])
        self.assertFalse(self.drive_exists("/my-files/Elsewhere/essay.txt"))

    def test_undo_can_permanently_delete_same_named_items_after_typing_delete(self):
        self._trash_with_a_same_named_blocker()
        code, out = self.run_tty("undo", "last", "backup", "--yes", answers=["d", "delete"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.drive_read(f"{BACKUP_ROOT}/Documents/essay.txt"), "mine")
        self.assertEqual(self.drive_trash_names(), [])

    def test_permanent_delete_needs_the_word_delete(self):
        self._trash_with_a_same_named_blocker()
        code, out = self.run_tty("undo", "last", "backup", "--yes", answers=["d", "yes"])
        self.assertEqual(code, 2, out)
        self.assertEqual(self.drive_trash_names(), ["essay.txt", "essay.txt"])


# --------------------------------------------------------------------------------------------
# edit
# --------------------------------------------------------------------------------------------


class EditTests(EzTestCase):
    def editor(self, content):
        """An 'editor' that replaces the file it's given with `content`."""
        script = self.tmp / f"editor-{len(list(self.tmp.glob('editor-*')))}.py"
        script.write_text(f"import sys\nopen(sys.argv[1], 'w').write({content!r})\n")
        return f"{sys.executable} {script}"

    def test_edit_saves_a_valid_file(self):
        self.ok("edit", "backup", "--editor", self.editor("~/Documents\n"))
        self.assertEqual((self.config / "backup").read_text(), "~/Documents\n")

    def test_edit_creates_a_missing_file_with_an_example(self):
        script = self.tmp / "keep.py"
        script.write_text("pass\n")
        self.ok("edit", "sync", "--editor", f"{sys.executable} {script}")
        text = (self.config / "sync").read_text()
        self.assertTrue(all(line.startswith("#") or not line.strip() for line in text.splitlines()))
        self.assertIn(":", text)

    def test_invalid_edit_can_be_discarded(self):
        self.backup("~/Documents")
        code, out = self.run_tty("edit", "backup", "--editor", self.editor("Documents\n"), answers=["d"])
        self.assertIn("Documents", out)
        self.assertEqual((self.config / "backup").read_text(), "~/Documents\n")

    def test_invalid_edit_can_be_kept_anyway(self):
        code, out = self.run_tty("edit", "backup", "--editor", self.editor("Documents\n"), answers=["k"])
        self.assertEqual((self.config / "backup").read_text(), "Documents\n")

    def test_editor_precedence(self):
        visual, editor = self.editor("~/FromVisual\n"), self.editor("~/FromEditor\n")
        self.ok("edit", "backup", env={"VISUAL": visual, "EDITOR": editor})
        self.assertEqual((self.config / "backup").read_text(), "~/FromVisual\n")
        self.ok("edit", "backup", env={"EDITOR": editor})
        self.assertEqual((self.config / "backup").read_text(), "~/FromEditor\n")
        self.ok("edit", "backup", "--editor", self.editor("~/FromFlag\n"), env={"VISUAL": visual})
        self.assertEqual((self.config / "backup").read_text(), "~/FromFlag\n")

    def test_edit_unknown_file_is_an_error(self):
        self.assertEqual(self.run_ez("edit", "folders", "--editor", "true").returncode, 1)


# --------------------------------------------------------------------------------------------
# Interrupted runs (issue #3)
# --------------------------------------------------------------------------------------------


def signal_on(command, signal_name):
    """A FAKE_PD_HOOK that signals ezproton when it calls `proton-drive filesystem <command>`."""
    return f'case " $* " in *" {command} "*) kill -{signal_name} "$FAKE_PD_PARENT"; sleep 3;; esac'


class InterruptTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.backup("~/Documents")
        self.root = f"{BACKUP_ROOT}/Documents"
        self.mkfile("Documents/a.txt", "A")
        self.mkfile("Documents/b.txt", "B")
        self.ok("backup")
        # Next run: upload c.txt, then trash b.txt (interrupted there).
        self.mkfile("Documents/c.txt", "C")
        (self.home / "Documents/b.txt").unlink()

    def test_interrupted_backup_is_recorded_as_interrupted(self):
        result = self.run_ez("backup", env={"FAKE_PD_HOOK": signal_on("trash", "TERM")})
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertIn("interrupted", (result.stdout + result.stderr).lower())
        self.assertIn("interrupted", self.ok("last", "backup").stdout.lower())

    def test_ctrl_c_is_handled_the_same_way(self):
        result = self.run_ez("backup", env={"FAKE_PD_HOOK": signal_on("trash", "INT")})
        self.assertEqual(result.returncode, 130)
        self.assertIn("interrupted", self.ok("last", "backup").stdout.lower())

    def test_undo_reverses_the_finished_part_of_an_interrupted_run(self):
        self.run_ez("backup", env={"FAKE_PD_HOOK": signal_on("trash", "TERM")})
        self.assertEqual(self.drive_read(f"{self.root}/c.txt"), "C")
        self.ok("undo", "last", "backup", "--yes")
        self.assertFalse(self.drive_exists(f"{self.root}/c.txt"))
        self.assertTrue(self.drive_exists(f"{self.root}/b.txt"))

    def test_next_run_finishes_without_redoing_the_finished_part(self):
        self.run_ez("backup", env={"FAKE_PD_HOOK": signal_on("trash", "TERM")})
        self.clear_calls()
        self.ok("backup")
        self.assertEqual(self.calls_of("upload"), [])
        self.assertFalse(self.drive_exists(f"{self.root}/b.txt"))
        self.assertIn("b.txt", self.drive_trash_names())

    def test_a_killed_run_can_still_be_undone(self):
        # SIGKILL can't be caught: what was done must already be on disk.
        result = self.run_ez("backup", env={"FAKE_PD_HOOK": signal_on("trash", "KILL")})
        self.assertEqual(result.returncode, -9)
        self.assertIn("didn't finish", self.ok("last", "backup").stdout)
        self.ok("undo", "last", "backup", "--yes")
        self.assertFalse(self.drive_exists(f"{self.root}/c.txt"))

    def test_interrupted_sync_keeps_what_it_finished(self):
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a.mp3", "a1")
        self.mkfile("Music/b.mp3", "b1")
        self.ok("sync")
        self.mkfile("Music/a.mp3", "a2 laptop", mtime=time.time() + 5)
        self.drive_put("/my-files/Music/b.mp3", "b2 drive")
        result = self.run_ez("sync", env={"FAKE_PD_HOOK": signal_on("download", "TERM")})
        self.assertEqual(result.returncode, 130)
        self.assertEqual(self.drive_read("/my-files/Music/a.mp3"), "a2 laptop")
        self.assertFalse((self.home / "Music" / ".ezproton-tmp").exists())
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.calls_of("upload"), [])
        self.assertEqual(self.read("Music/b.mp3"), "b2 drive")
        self.assertEqual(sorted(p.name for p in (self.home / "Music").iterdir()), ["a.mp3", "b.mp3"])


# --------------------------------------------------------------------------------------------
# Progress (issue #4)
# --------------------------------------------------------------------------------------------


class ProgressTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.backup("~/Documents")
        self.sync("~/Music : /my-files/Music")
        for n in range(3):
            self.mkfile(f"Documents/d{n}/file{n}.txt", "x" * (n + 1) * 1000)
        (self.home / "Music").mkdir()
        for n in range(3):
            self.drive_put(f"/my-files/Music/album{n}/song{n}.mp3", "s" * 2000)
        self.mkfile("Music/local.mp3", "L")

    def test_output_without_a_terminal_has_no_control_characters(self):
        for command in ("backup", "sync", "preview"):
            result = self.ok(command)
            for stream in (result.stdout, result.stderr):
                self.assertNotIn("\r", stream)
                self.assertNotIn("\x1b", stream)

    def test_without_a_terminal_each_phase_gets_a_plain_line(self):
        backup = self.ok("backup").stderr
        self.assertIn("Uploading", backup)
        sync = self.ok("sync").stderr
        self.assertIn("Listing Drive", sync)
        self.assertIn("Downloading", sync)

    def test_quiet_shows_only_the_summary(self):
        result = self.ok("backup", "--quiet")
        self.assertEqual(result.stderr, "")
        self.assertIn("success", result.stdout)
        self.assertEqual(self.ok("sync", "--quiet").stderr, "")

    def test_quiet_is_refused_where_it_means_nothing(self):
        self.assertEqual(self.run_ez("check", "--quiet").returncode, 1)

    def test_progress_bars_in_a_terminal(self):
        code, out = self.run_tty("sync", env={"COLUMNS": "100"})
        self.assertEqual(code, 0, out)
        self.assertIn("Listing Drive", out)
        self.assertIn("Downloading", out)
        self.assertRegex(out, "[█░]")
        code, out = self.run_tty("backup", env={"COLUMNS": "100"})
        self.assertEqual(code, 0, out)
        self.assertIn("Uploading", out)
        self.assertRegex(out, r"\d+(\.\d)? (B|KiB) / \d+(\.\d)? (B|KiB)")

    def test_a_very_narrow_terminal_still_works(self):
        code, out = self.run_tty("sync", env={"COLUMNS": "12"})
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read("Music/album0/song0.mp3"), "s" * 2000)

    def test_undo_and_preview_show_progress_in_a_terminal(self):
        code, out = self.run_tty("preview", env={"COLUMNS": "100"})
        self.assertEqual(code, 0, out)
        self.assertIn("Listing Drive", out)
        self.ok("backup")
        code, out = self.run_tty("undo", "last", "backup", "--yes", env={"COLUMNS": "100"})
        self.assertEqual(code, 0, out)
        self.assertIn("Undoing", out)


# --------------------------------------------------------------------------------------------
# Leftover temporary folder (issue #5)
# --------------------------------------------------------------------------------------------


class LeftoverTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a.mp3", "A")
        self.ok("sync")
        # What a crashed sync leaves behind: a partial download in .ezproton-tmp.
        self.mkfile("Music/.ezproton-tmp/f0/partial.mp3", "p" * 5000)

    def test_next_sync_removes_a_leftover_temp_folder(self):
        self.ok("sync")
        self.assertFalse((self.home / "Music/.ezproton-tmp").exists())
        with self.drive() as d:
            names = [n["name"] for n in d.nodes()]
        self.assertNotIn("partial.mp3", names)
        self.assertNotIn(".ezproton-tmp", names)

    def test_check_mentions_a_leftover_temp_folder(self):
        out = self.ok("check").stdout
        self.assertIn(".ezproton-tmp", out)
        self.assertRegex(out, r"4\.9 KiB|5\.0 KiB|5000 B")
        self.assertTrue((self.home / "Music/.ezproton-tmp").exists())


# --------------------------------------------------------------------------------------------
# Excluded folders on Drive aren't opened (issue #6)
# --------------------------------------------------------------------------------------------


class ExcludedWalkTests(EzTestCase):
    def test_sync_does_not_open_excluded_drive_folders(self):
        self.exclude("node_modules")
        self.sync("~/Code : /my-files/Code")
        (self.home / "Code").mkdir()
        self.drive_put("/my-files/Code/proj/src/app.js", "app")
        self.drive_put("/my-files/Code/proj/node_modules/lib/deep/x.js", "dep")
        self.ok("sync")
        listed = self.listed_folders()
        self.assertIn("src", listed)
        for name in ("node_modules", "lib", "deep"):
            self.assertNotIn(name, listed)
        self.assertEqual(self.read("Code/proj/src/app.js"), "app")
        self.assertFalse((self.home / "Code/proj/node_modules").exists())
        self.assertTrue(self.drive_exists("/my-files/Code/proj/node_modules/lib/deep/x.js"))

    def test_mirror_backup_trashes_an_excluded_drive_folder_without_opening_it(self):
        self.backup("~/Documents : mirror")
        self.mkfile("Documents/a.txt")
        self.ok("backup")
        self.drive_put(f"{BACKUP_ROOT}/Documents/node_modules/deep/x.js", "dep")
        self.exclude("node_modules")
        self.clear_calls()
        self.ok("backup")
        self.assertIn("node_modules", self.drive_trash_names())
        self.assertNotIn("node_modules", self.listed_folders())
        self.assertNotIn("deep", self.listed_folders())


# --------------------------------------------------------------------------------------------
# Honest "Listing Drive" line (issue #7)
# --------------------------------------------------------------------------------------------


class ListingProgressTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        (self.home / "Music").mkdir()
        for n in range(4):
            self.drive_put(f"/my-files/Music/a{n}/b{n}/c{n}/song.mp3", "s")

    def listing_lines(self, out):
        """Every state the live "Listing Drive" line was drawn in."""
        lines = []
        for chunk in out.replace("\r\n", "\n").replace("\n", "\r").split("\r"):
            clean = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", chunk)
            if "Listing Drive" in clean:
                lines.append(clean)
        return lines

    def test_listing_says_found_so_far_and_never_guesses_time_left(self):
        code, out = self.run_tty("sync", env={"COLUMNS": "120", "FAKE_PD_SLOW": "list=0.6"})
        self.assertEqual(code, 0, out)
        lines = self.listing_lines(out)
        live = [l for l in lines if "found so far" in l]
        self.assertTrue(live, lines)
        for line in lines:
            self.assertNotIn("left", line)
            self.assertNotIn("░", line)

    def test_the_final_listing_line_reports_the_count(self):
        result = self.ok("sync")
        self.assertRegex(result.stderr, r"Listing Drive: 13 folders")


# --------------------------------------------------------------------------------------------
# Faster listing, coping with throttling (issue #8)
# --------------------------------------------------------------------------------------------


class ListingSpeedTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        (self.home / "Music").mkdir()
        for n in range(12):
            self.drive_put(f"/my-files/Music/album{n}/song.mp3", f"s{n}")

    def peak(self):
        path = self.drive_root / "peak.count"
        return int(path.read_text()) if path.exists() else 0

    def test_many_folders_are_listed_at_the_same_time(self):
        self.ok("sync", env={"FAKE_PD_LIST_DELAY": "0.5"})
        self.assertGreaterEqual(self.peak(), 10)

    def test_the_number_listed_at_once_can_be_set(self):
        self.ok("sync", env={"FAKE_PD_LIST_DELAY": "0.2", "EZPROTON_LIST_WORKERS": "2"})
        self.assertLessEqual(self.peak(), 2)
        self.assertEqual(self.read("Music/album11/song.mp3"), "s11")

    def test_throttled_listings_are_retried(self):
        result = self.run_ez("sync", env={"FAKE_PD_THROTTLE": "4", "EZPROTON_RETRY_DELAY": "0.05"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for n in range(12):
            self.assertEqual(self.read(f"Music/album{n}/song.mp3"), f"s{n}")

    def test_throttling_that_never_stops_fails_cleanly(self):
        started = time.time()
        result = self.run_ez("sync", env={"FAKE_PD_THROTTLE": "100000", "EZPROTON_RETRY_DELAY": "0.05"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("too many requests", result.stderr.lower())
        self.assertLess(time.time() - started, 30)


# --------------------------------------------------------------------------------------------
# Warning for a huge first sync (issue #9)
# --------------------------------------------------------------------------------------------


class BigFirstSyncTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        for n in range(6):
            self.mkfile(f"Music/album{n % 2}/song{n}.mp3", "s" * 100)
        self.small = {"EZPROTON_WARN_FILES": "5"}

    def test_a_big_first_sync_is_announced(self):
        result = self.ok("sync", env=self.small)
        self.assertIn("first sync", result.stderr.lower())
        self.assertIn("6 files", result.stderr)
        self.assertIn("exclude", result.stderr.lower())

    def test_preview_announces_it_too(self):
        self.assertIn("first sync", self.ok("preview", env=self.small).stderr.lower())

    def test_a_small_first_sync_is_not_announced(self):
        self.assertNotIn("first sync", self.ok("sync", env={"EZPROTON_WARN_FILES": "100"}).stderr.lower())

    def test_only_the_first_sync_is_announced(self):
        self.ok("sync", env=self.small)
        self.mkfile("Music/album0/new.mp3", "n")
        self.assertNotIn("first sync", self.ok("sync", env=self.small).stderr.lower())


# --------------------------------------------------------------------------------------------
# A failing or throttled Drive walk (issue #10)
# --------------------------------------------------------------------------------------------


class StuckWalkTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Big : /my-files/Big")
        (self.home / "Big").mkdir()
        with self.drive() as d:
            for a in range(12):
                for b in range(5):
                    d.mkdir_path(f"/my-files/Big/a{a}/b{b}")

    def test_the_first_real_failure_stops_the_walk(self):
        started = time.time()
        result = self.run_ez("sync", env={"EZPROTON_LIST_WORKERS": "4", "FAKE_PD_LIST_FAIL_AFTER": "15",
                                          "FAKE_PD_LIST_DELAY": "0.05", "EZPROTON_RETRY_DELAY": "0.05"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("Internal server error", result.stderr)
        # An unfamiliar error is tried 3 times per folder; the 4 busy workers stop with it, and the
        # other ~40 queued folders are never listed.
        self.assertLessEqual(len(self.calls_of("list")), 15 + 4 * 3 + 2)
        self.assertLess(time.time() - started, 15)

    def test_ctrl_c_stops_the_walk_quickly(self):
        flag = self.drive_root / "signalled"
        hook = (f'n=$(grep -c \'"list"\' {self.drive_root}/calls.log); '
                f'if [ "$n" -ge 12 ] && mkdir {flag} 2>/dev/null; then kill -INT "$FAKE_PD_PARENT"; fi; true')
        started = time.time()
        result = self.run_ez("sync", env={"EZPROTON_LIST_WORKERS": "4", "FAKE_PD_LIST_DELAY": "0.2",
                                          "FAKE_PD_HOOK": hook})
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertLessEqual(len(self.calls_of("list")), 12 + 4 + 2)
        self.assertLess(time.time() - started, 15)

    def test_retries_are_shown_while_they_happen(self):
        env = {"FAKE_PD_THROTTLE": "2", "EZPROTON_RETRY_DELAY": "0.8", "EZPROTON_LIST_WORKERS": "4"}
        self.assertIn("retrying", self.ok("sync", env=env).stderr)
        (self.drive_root / "throttled.count").unlink()
        shutil.rmtree(self.state)
        code, out = self.run_tty("sync", env=dict(env, COLUMNS="140"))
        self.assertEqual(code, 0, out)
        self.assertIn("slowing requests", out)

    def test_throttling_halves_the_number_of_listings_at_once(self):
        # The first listings are refused; afterwards fewer run at once, then it ramps back up.
        self.ok("sync", env={"FAKE_PD_THROTTLE": "4", "EZPROTON_RETRY_DELAY": "0.3",
                             "EZPROTON_LIST_WORKERS": "8", "FAKE_PD_LIST_DELAY": "0.1"})
        levels = [int(x) for x in (self.drive_root / "concurrency.log").read_text().split()]
        self.assertLessEqual(max(levels[:4]), 4, levels[:12])

    def test_preview_keeps_a_log_of_the_error(self):
        result = self.run_ez("preview", env={"FAKE_PD_LIST_FAIL_AFTER": "0"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("preview.log", result.stderr)
        self.assertIn("Internal server error", (self.state / "preview.log").read_text())


# --------------------------------------------------------------------------------------------
# A locked proton-drive cache (issue #11)
# --------------------------------------------------------------------------------------------


class LockedCacheTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.backup("~/Documents")
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Documents/a.txt", "A")
        (self.home / "Music").mkdir()
        self.drive_put("/my-files/Music/album/song.mp3", "S")

    def test_a_locked_cache_is_retried_for_any_command(self):
        env = {"FAKE_PD_LOCKED": "3", "EZPROTON_RETRY_DELAY": "0.05"}
        self.ok("backup", env=env)
        self.assertEqual(self.drive_read(f"{BACKUP_ROOT}/Documents/a.txt"), "A")
        (self.drive_root / "locked.count").unlink()
        self.ok("sync", env=env)
        self.assertEqual(self.read("Music/album/song.mp3"), "S")

    def test_errors_show_the_meaningful_line(self):
        result = self.run_ez("sync", env={"FAKE_PD_LOCKED": "100000", "EZPROTON_RETRY_DELAY": "0.01"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("database is locked", result.stderr)
        self.assertNotIn("=====", result.stderr)


# --------------------------------------------------------------------------------------------
# A short preview (issue #12)
# --------------------------------------------------------------------------------------------


class PreviewSummaryTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        for n in range(300):
            self.mkfile(f"Music/album{n % 10}/song{n:03}.mp3", "x" * 10)

    def test_preview_shows_a_summary_with_a_few_examples(self):
        out = self.ok("preview").stdout
        self.assertLess(len(out.splitlines()), 40, out)
        self.assertRegex(out, r"upload\s+300 files, 2\.9 KiB")
        self.assertIn("song", out)
        self.assertIn("preview.txt", out)

    def test_the_full_list_is_saved(self):
        self.ok("preview")
        text = (self.state / "preview.txt").read_text()
        for n in range(300):
            self.assertIn(f"song{n:03}.mp3", text)

    def test_preview_list_prints_every_path(self):
        out = self.ok("preview", "--list").stdout
        for n in range(300):
            self.assertIn(f"song{n:03}.mp3", out)

    def test_small_runs_still_show_every_path(self):
        self.sync("~/Small : /my-files/Small")
        self.mkfile("Small/one.txt")
        self.mkfile("Small/two.txt")
        out = self.ok("preview").stdout
        self.assertRegex(out, r"one\.txt")
        self.assertRegex(out, r"two\.txt")
        self.assertNotIn("preview.txt", out)

    def test_the_deletion_limit_stop_shows_a_summary(self):
        self.settings(f"backup-root = {BACKUP_ROOT}\ndelete-limit = 5\n")
        self.ok("sync")
        shutil.rmtree(self.home / "Music")
        (self.home / "Music").mkdir()
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 3)
        self.assertLess(len(result.stdout.splitlines()), 40, result.stdout)
        self.assertRegex(result.stdout, r"trash on Drive\s+10 items")


# --------------------------------------------------------------------------------------------
# Logs and messages for failures while planning (issue #13)
# --------------------------------------------------------------------------------------------


class PlanningFailureTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        (self.home / "Music").mkdir()
        self.drive_put("/my-files/Music/album/song.mp3", "S")

    def test_a_failure_while_listing_is_logged_and_the_log_named(self):
        result = self.run_ez("sync", env={"FAKE_PD_LIST_FAIL_AFTER": "0"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("sync.log", result.stderr)
        self.assertIn("Internal server error", (self.state / "sync.log").read_text())

    def test_the_real_message_is_quoted_not_error_details(self):
        result = self.run_ez("sync", env={"FAKE_PD_FLAKY": "1000", "EZPROTON_RETRY_DELAY": "0.01"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("socket connection was closed unexpectedly", result.stderr)
        self.assertIn("ECONNRESET", result.stderr)
        self.assertNotIn("Error details:", result.stderr)

    def test_an_unfamiliar_listing_error_is_retried(self):
        self.ok("sync", env={"FAKE_PD_FLAKY": "2", "EZPROTON_RETRY_DELAY": "0.01"})
        self.assertEqual(self.read("Music/album/song.mp3"), "S")

    def test_backup_keeps_a_log_too(self):
        self.backup("~/Documents : mirror")
        self.mkfile("Documents/a.txt")
        self.drive_put(f"{BACKUP_ROOT}/Documents/x.txt", "x")
        result = self.run_ez("backup", env={"FAKE_PD_LIST_FAIL_AFTER": "0"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("backup.log", result.stderr)
        self.assertTrue((self.state / "backup.log").exists())


# --------------------------------------------------------------------------------------------
# Read-only folders and unexpected errors (issue #14)
# --------------------------------------------------------------------------------------------


class ReadOnlyTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/locked/song.mp3", "laptop")
        self.mkfile("Music/open/other.mp3", "O")
        self.drive_put("/my-files/Music/locked/song.mp3", "drive")       # a conflict...
        self.drive_put("/my-files/Music/locked/new.mp3", "N")            # ...and a download
        (self.home / "Music/locked").chmod(0o555)                         # ...in a read-only folder

    def test_a_read_only_folder_is_reported_not_a_crash(self):
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        self.assertIn("read-only", (result.stdout + result.stderr).lower())
        # The rest went through.
        self.assertEqual(self.drive_read("/my-files/Music/open/other.mp3"), "O")

    def test_a_conflict_that_cant_be_renamed_is_left_alone(self):
        self.run_ez("sync")
        names = sorted(p.name for p in (self.home / "Music/locked").iterdir())
        self.assertEqual(names, ["song.mp3"])
        self.assertEqual(self.read("Music/locked/song.mp3"), "laptop")
        with self.drive() as d:
            remote = sorted(n["name"] for n in d.children(d.resolve_live("/my-files/Music/locked")))
        self.assertEqual(remote, ["new.mp3", "song.mp3"])

    def test_the_run_is_recorded(self):
        self.run_ez("sync")
        out = self.ok("last", "sync").stdout.lower()
        self.assertIn("partial", out)
        self.assertNotIn("running", out)

    def test_an_unexpected_error_is_a_short_message_and_a_recorded_failure(self):
        # After the 3 listings of planning, Drive listings come back malformed, so the run fails
        # in a way ezproton can't plan for, partway through.
        (self.home / "Music/locked").chmod(0o755)
        bad = self.tmp / "bin" / "proton-drive"
        counter = self.tmp / "lists"
        trap = (f'case "$*" in *" list "*) n=$(cat {counter} 2>/dev/null || echo 0); n=$((n+1)); '
                f'echo $n > {counter}; if [ $n -gt 3 ]; then echo \'[{{"name": 5}}]\'; exit 0; fi;; esac\n')
        bad.write_text(bad.read_text().replace('exec "', trap + 'exec "', 1))
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("sync.log", result.stderr)
        self.assertNotIn("running", self.ok("last", "sync").stdout.lower())


# --------------------------------------------------------------------------------------------
# Downloads: parallel, stall detection, honest progress (issue #15)
# --------------------------------------------------------------------------------------------


class DownloadTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        (self.home / "Music").mkdir()
        self.ok("sync")   # first sync of an empty pair, so later Drive files are plain downloads
        for n in range(8):
            self.drive_put(f"/my-files/Music/album{n}/song.mp3", f"s{n}")
            self.drive_put(f"/my-files/Music/album{n}/other.mp3", f"o{n}")

    def peak(self):
        path = self.drive_root / "download-peak.count"
        return int(path.read_text()) if path.exists() else 0

    def test_several_folders_download_at_once(self):
        self.ok("sync", env={"FAKE_PD_DOWNLOAD_DELAY": "0.5"})
        self.assertGreaterEqual(self.peak(), 3)
        for n in range(8):
            self.assertEqual(self.read(f"Music/album{n}/song.mp3"), f"s{n}")

    def test_a_stalled_download_is_stopped_and_retried(self):
        started = time.time()
        self.ok("sync", env={"FAKE_PD_DOWNLOAD_HANG": "2", "EZPROTON_STALL_TIMEOUT": "1"})
        self.assertLess(time.time() - started, 30)
        for n in range(8):
            self.assertEqual(self.read(f"Music/album{n}/other.mp3"), f"o{n}")

    def test_a_download_that_keeps_stalling_is_reported(self):
        result = self.run_ez("sync", env={"FAKE_PD_DOWNLOAD_HANG": "1000", "EZPROTON_STALL_TIMEOUT": "1"})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("stalled", result.stdout)

    def test_progress_moves_while_a_big_file_arrives(self):
        self.drive_put("/my-files/Music/big/film.mkv", "x" * (2 * 1024 * 1024))
        code, out = self.run_tty("sync", env={"COLUMNS": "140", "FAKE_PD_CHUNK_DELAY": "0.6"})
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"Downloading.*\b(0\.[5-9]|1\.[0-9]) MiB / 2\.0 MiB")


class TimeLeftTests(unittest.TestCase):
    """Time left weighs files and bytes together."""

    def phase_detail(self, done, total, done_bytes, total_bytes, elapsed):
        import importlib.machinery, types
        loader = importlib.machinery.SourceFileLoader("ezproton_module", str(EZPROTON))
        module = types.ModuleType(loader.name)
        loader.exec_module(module)
        phase = module.Phase(module.Progress("quiet"), "Downloading", total, total_bytes)
        phase.done, phase.done_bytes = done, done_bytes
        phase.started = time.time() - elapsed
        return phase.detail()

    def test_many_small_files_dont_give_a_wild_estimate(self):
        # 10 of 1000 files, but 900 of 1000 bytes, after 100 s: bytes alone say ~11 s left,
        # files alone say ~2 h 45 min; together it should be in between.
        text = self.phase_detail(10, 1000, 900, 1000, 100)
        minutes = re.search(r"(\d+) min", text)
        self.assertIsNotNone(minutes, text)
        self.assertNotIn(" h ", text)


# --------------------------------------------------------------------------------------------
# One quiet check of uploaded folders (issue #16)
# --------------------------------------------------------------------------------------------


class UploadCheckTests(EzTestCase):
    def test_uploaded_folders_are_checked_under_one_line(self):
        self.sync("~/Music : /my-files/Music")
        for n in range(6):
            self.mkfile(f"Music/album{n}/song.mp3", f"s{n}")
        self.drive_put("/my-files/Music/placeholder.txt", "p")
        result = self.ok("sync")
        self.assertEqual(result.stderr.count("Listing Drive"), 1, result.stderr)
        self.assertEqual(result.stderr.count("Checking uploads"), 1, result.stderr)
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.calls_of("upload"), [])


# --------------------------------------------------------------------------------------------
# Thumbnails that can't be made (issue #17)
# --------------------------------------------------------------------------------------------


class ThumbnailTests(EzTestCase):
    def test_sync_uploads_files_proton_cant_make_a_thumbnail_for(self):
        self.sync("~/Pics : /my-files/Pics")
        self.mkfile("Pics/real.jpg", "jpg")
        self.mkfile("Pics/odd.png", "not really a png")
        self.mkfile("Pics/sub/odd2.png", "nope")
        self.drive_put("/my-files/Pics/placeholder.txt", "p")
        result = self.run_ez("sync", env={"FAKE_PD_THUMB_FAIL": "*.png"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.drive_read("/my-files/Pics/odd.png"), "not really a png")
        self.assertEqual(self.drive_read("/my-files/Pics/sub/odd2.png"), "nope")

    def test_backup_too(self):
        self.backup("~/Pics")
        self.mkfile("Pics/odd.png", "x")
        self.ok("backup", env={"FAKE_PD_THUMB_FAIL": "*.png"})
        self.assertEqual(self.drive_read(f"{BACKUP_ROOT}/Pics/odd.png"), "x")

    def test_other_files_keep_their_thumbnails(self):
        self.backup("~/Pics")
        self.mkfile("Pics/fine.jpg", "j")
        self.ok("backup")
        uploads = self.calls_of("upload")
        self.assertTrue(uploads)
        self.assertFalse(any("--skip-thumbnails" in call for call in uploads))


# --------------------------------------------------------------------------------------------
# Drive names too long for Linux (issue #18)
# --------------------------------------------------------------------------------------------

# 158 zero-width spaces make this name 532 bytes, like the real ones; Linux allows 255.
LONG_NAME = "".join(c + "\u200b" * 4 for c in "Call of Duty HQ 2024-07-23") + ".mp4"


class LongNameTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.assertGreater(len(LONG_NAME.encode()), 255)
        self.sync("~/Videos : /my-files/Videos")
        (self.home / "Videos").mkdir()
        self.drive_put(f"/my-files/Videos/clips/{LONG_NAME}", "video")
        self.drive_put("/my-files/Videos/clips/fine.mp4", "fine")
        self.drive_put(f"/my-files/Videos/newfolder/{LONG_NAME}", "video2")
        self.drive_put("/my-files/Videos/newfolder/also-fine.mp4", "ok")

    def test_names_too_long_for_linux_are_skipped_and_explained(self):
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("255", result.stdout)
        self.assertEqual(self.read("Videos/clips/fine.mp4"), "fine")
        self.assertEqual(self.read("Videos/newfolder/also-fine.mp4"), "ok")
        for call in self.calls_of("download"):
            self.assertFalse(any(LONG_NAME in arg for arg in call), call)
            self.assertFalse(any(arg.endswith("/newfolder") for arg in call), call)

    def test_preview_points_them_out(self):
        out = self.ok("preview").stdout
        self.assertIn("255", out)
        self.assertIn("drive.proton.me", out)


# --------------------------------------------------------------------------------------------
# A short list of skipped files at the end of a run (issue #19)
# --------------------------------------------------------------------------------------------


class SkippedSummaryTests(EzTestCase):
    def test_skipped_files_are_grouped_by_reason(self):
        self.backup("~/Documents")
        for n in range(20):
            self.mkfile(f"Documents/f{n:02}.bad", "x")
        self.mkfile("Documents/good.txt", "g")
        result = self.run_ez("backup", env={"FAKE_PD_FAIL": "*.bad"})
        self.assertEqual(result.returncode, 2)
        self.assertLess(len(result.stdout.splitlines()), 12, result.stdout)
        self.assertRegex(result.stdout, r"20 files .*upload failed")
        self.assertIn("ezproton last backup", result.stdout)
        out = self.ok("last", "backup").stdout
        for n in range(20):
            self.assertIn(f"f{n:02}.bad", out)


# --------------------------------------------------------------------------------------------
# Moved and renamed items (issue #20)
# --------------------------------------------------------------------------------------------


class MoveTestCase(EzTestCase):
    def drive_uid(self, path):
        with self.drive() as d:
            node = d.resolve_live(path)
            return node["uid"] if node else None

    def drive_move(self, path, new_parent, new_name=None):
        """Move or rename something on the fake Drive, as another device would."""
        with self.drive() as d:
            node = d.resolve_live(path)
            parent = d.mkdir_path(new_parent)
            node["parent"] = parent["uid"]
            if new_name:
                node["name"] = new_name

    def drive_names(self, folder):
        with self.drive() as d:
            node = d.resolve_live(folder)
            return sorted(c["name"] for c in d.children(node)) if node else None

    def local_names(self, folder):
        path = self.home / folder
        return sorted(p.name for p in path.iterdir()) if path.is_dir() else None

    def transfers(self):
        return self.calls_of("upload") + self.calls_of("download")

    def move_calls(self):
        return self.calls_of("move") + self.calls_of("rename")


class SyncMoveTests(MoveTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        (self.home / "Music").mkdir()
        self.remote = "/my-files/Music"

    def test_file_renamed_on_the_laptop_is_renamed_on_drive(self):
        self.mkfile("Music/a.mp3", "A")
        self.ok("sync")
        uid = self.drive_uid(f"{self.remote}/a.mp3")
        os.rename(self.home / "Music/a.mp3", self.home / "Music/b.mp3")
        self.clear_calls()
        result = self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.calls_of("trash"), [])
        self.assertEqual(len(self.calls_of("rename")), 1)
        self.assertEqual(self.drive_names(self.remote), ["b.mp3"])
        self.assertEqual(self.drive_uid(f"{self.remote}/b.mp3"), uid)
        self.assertEqual(self.drive_revisions(f"{self.remote}/b.mp3"), 1)
        self.assertEqual(self.drive_trash_names(), [])
        self.assertIn("1 moved", result.stdout)
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers() + self.move_calls() + self.calls_of("trash"), [])

    def test_file_moved_into_another_folder_on_the_laptop_is_moved_on_drive(self):
        self.mkfile("Music/a.mp3", "A")
        self.mkfile("Music/album/b.mp3", "B")
        self.ok("sync")
        os.rename(self.home / "Music/a.mp3", self.home / "Music/album/a.mp3")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.calls_of("trash"), [])
        self.assertEqual(self.drive_names(f"{self.remote}/album"), ["a.mp3", "b.mp3"])
        self.assertEqual(self.drive_names(self.remote), ["album"])

    def test_big_folder_renamed_on_the_laptop_is_one_call_and_not_a_deletion(self):
        self.settings(f"backup-root = {BACKUP_ROOT}\ndelete-limit = 2\n")
        for n in range(10):
            self.mkfile(f"Music/old/{n}.mp3", str(n))
        self.mkfile("Music/old/deep/x.mp3", "x")
        self.ok("sync")
        os.rename(self.home / "Music/old", self.home / "Music/new")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.calls_of("trash"), [])
        self.assertEqual(len(self.move_calls()), 1)
        self.assertEqual(self.drive_names(self.remote), ["new"])
        self.assertEqual(self.drive_read(f"{self.remote}/new/deep/x.mp3"), "x")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers() + self.move_calls() + self.calls_of("trash"), [])

    def test_folder_moved_into_a_new_folder_on_the_laptop(self):
        self.mkfile("Music/album/1.mp3", "1")
        self.ok("sync")
        (self.home / "Music/2024/live").mkdir(parents=True)
        os.rename(self.home / "Music/album", self.home / "Music/2024/live/album")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.drive_read(f"{self.remote}/2024/live/album/1.mp3"), "1")
        self.assertEqual(self.drive_names(self.remote), ["2024"])

    def test_moved_and_renamed_at_once_on_the_laptop(self):
        self.mkfile("Music/a.mp3", "A")
        self.mkfile("Music/sub/a.mp3", "other A")
        self.ok("sync")
        os.rename(self.home / "Music/a.mp3", self.home / "Music/sub/z.mp3")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.drive_names(f"{self.remote}/sub"), ["a.mp3", "z.mp3"])
        self.assertEqual(self.drive_read(f"{self.remote}/sub/z.mp3"), "A")
        self.assertEqual(self.drive_read(f"{self.remote}/sub/a.mp3"), "other A")

    def test_file_renamed_on_drive_is_renamed_on_the_laptop(self):
        self.mkfile("Music/a.mp3", "A")
        self.ok("sync")
        inode = (self.home / "Music/a.mp3").stat().st_ino
        self.drive_move(f"{self.remote}/a.mp3", self.remote, "b.mp3")
        self.clear_calls()
        result = self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.local_names("Music"), ["b.mp3"])
        self.assertEqual((self.home / "Music/b.mp3").stat().st_ino, inode)
        self.assertEqual(self.desktop_trash(), {})
        self.assertIn("1 moved", result.stdout)
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers() + self.move_calls() + self.calls_of("trash"), [])

    def test_folder_moved_on_drive_is_moved_on_the_laptop(self):
        for n in range(5):
            self.mkfile(f"Music/album/{n}.mp3", str(n))
        self.ok("sync")
        self.drive_move(f"{self.remote}/album", f"{self.remote}/2024")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.local_names("Music"), ["2024"])
        self.assertEqual(self.read("Music/2024/album/3.mp3"), "3")
        self.assertEqual(self.desktop_trash(), {})

    def test_moved_on_the_laptop_and_changed_on_drive_keeps_the_change(self):
        self.mkfile("Music/a.mp3", "v1")
        self.ok("sync")
        os.rename(self.home / "Music/a.mp3", self.home / "Music/b.mp3")
        self.drive_put(f"{self.remote}/a.mp3", "v2 from drive")
        self.ok("sync")
        self.assertEqual(self.local_names("Music"), ["b.mp3"])
        self.assertEqual(self.read("Music/b.mp3"), "v2 from drive")
        self.assertEqual(self.drive_names(self.remote), ["b.mp3"])
        self.assertEqual(self.drive_read(f"{self.remote}/b.mp3"), "v2 from drive")

    def test_moved_on_drive_and_changed_on_the_laptop_keeps_the_change(self):
        self.mkfile("Music/a.mp3", "v1")
        self.ok("sync")
        self.drive_move(f"{self.remote}/a.mp3", f"{self.remote}/sub")
        self.mkfile("Music/a.mp3", "v2 laptop", mtime=time.time() + 5)
        self.ok("sync")
        self.assertEqual(self.local_names("Music"), ["sub"])
        self.assertEqual(self.read("Music/sub/a.mp3"), "v2 laptop")
        self.assertEqual(self.drive_read(f"{self.remote}/sub/a.mp3"), "v2 laptop")

    def test_same_move_on_both_sides_changes_nothing(self):
        self.mkfile("Music/a.mp3", "A")
        self.ok("sync")
        os.rename(self.home / "Music/a.mp3", self.home / "Music/b.mp3")
        self.drive_move(f"{self.remote}/a.mp3", self.remote, "b.mp3")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers() + self.move_calls() + self.calls_of("trash"), [])
        self.assertEqual(self.local_names("Music"), ["b.mp3"])
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers() + self.move_calls() + self.calls_of("trash"), [])

    def test_different_moves_on_each_side_keep_both_copies(self):
        self.mkfile("Music/a.mp3", "A")
        self.ok("sync")
        os.rename(self.home / "Music/a.mp3", self.home / "Music/laptop.mp3")
        self.drive_move(f"{self.remote}/a.mp3", self.remote, "drive.mp3")
        self.ok("sync")
        self.assertEqual(self.local_names("Music"), ["drive.mp3", "laptop.mp3"])
        self.assertEqual(self.drive_names(self.remote), ["drive.mp3", "laptop.mp3"])

    def test_moved_on_the_laptop_and_deleted_on_drive_keeps_the_laptop_copy(self):
        self.mkfile("Music/a.mp3", "A")
        self.ok("sync")
        os.rename(self.home / "Music/a.mp3", self.home / "Music/b.mp3")
        self.drive_trash(f"{self.remote}/a.mp3")
        self.ok("sync")
        self.assertEqual(self.read("Music/b.mp3"), "A")
        self.assertEqual(self.drive_read(f"{self.remote}/b.mp3"), "A")
        self.assertEqual(self.desktop_trash(), {})

    def test_moved_on_drive_and_deleted_on_the_laptop_keeps_the_drive_copy(self):
        self.mkfile("Music/a.mp3", "A")
        self.ok("sync")
        self.drive_move(f"{self.remote}/a.mp3", self.remote, "b.mp3")
        (self.home / "Music/a.mp3").unlink()
        self.ok("sync")
        self.assertEqual(self.read("Music/b.mp3"), "A")
        self.assertEqual(self.drive_names(self.remote), ["b.mp3"])

    def test_move_onto_a_name_taken_on_drive_falls_back_to_a_conflict(self):
        self.mkfile("Music/a.mp3", "A")
        self.ok("sync")
        os.rename(self.home / "Music/a.mp3", self.home / "Music/b.mp3")
        self.drive_put(f"{self.remote}/b.mp3", "new on drive")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/b.mp3"), "new on drive")
        names = self.local_names("Music")
        self.assertEqual(len(names), 2, names)
        conflict = next(n for n in names if "conflict" in n)
        self.assertEqual(self.read(f"Music/{conflict}"), "A")
        self.assertEqual(self.drive_read(f"{self.remote}/{conflict}"), "A")
        self.assertNotIn("a.mp3", self.drive_names(self.remote))

    def test_failed_move_is_left_for_the_next_run(self):
        self.mkfile("Music/old/1.mp3", "1")
        self.mkfile("Music/old/2.mp3", "2")
        self.ok("sync")
        os.rename(self.home / "Music/old", self.home / "Music/new")
        self.mkfile("Music/new/3.mp3", "3")
        self.clear_calls()
        result = self.run_ez("sync", env={"FAKE_PD_MOVE_FAIL": "1"})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("new", result.stdout)
        self.assertEqual(self.calls_of("upload"), [])
        self.assertEqual(self.calls_of("trash"), [])
        self.assertEqual(self.drive_names(self.remote), ["old"])
        self.ok("sync")
        self.assertEqual(self.drive_names(self.remote), ["new"])
        self.assertEqual(self.drive_names(f"{self.remote}/new"), ["1.mp3", "2.mp3", "3.mp3"])
        self.assertEqual(self.drive_revisions(f"{self.remote}/new/1.mp3"), 1)
        self.assertEqual(self.drive_trash_names(), [])

    def test_folder_renamed_on_the_laptop_and_file_moved_out_of_it_on_drive(self):
        self.mkfile("Music/old/a.mp3", "A")
        self.mkfile("Music/old/b.mp3", "B")
        self.mkfile("Music/other/c.mp3", "C")
        self.ok("sync")
        os.rename(self.home / "Music/old", self.home / "Music/new")
        self.drive_move(f"{self.remote}/old/a.mp3", f"{self.remote}/other")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.local_names("Music/new"), ["b.mp3"])
        self.assertEqual(self.local_names("Music/other"), ["a.mp3", "c.mp3"])
        self.assertEqual(self.drive_names(self.remote), ["new", "other"])
        self.assertEqual(self.drive_names(f"{self.remote}/new"), ["b.mp3"])

    def test_folder_renamed_on_drive_and_file_renamed_inside_it_on_the_laptop(self):
        self.mkfile("Music/old/a.mp3", "A")
        self.ok("sync")
        self.drive_move(f"{self.remote}/old", self.remote, "new")
        os.rename(self.home / "Music/old/a.mp3", self.home / "Music/old/z.mp3")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.local_names("Music"), ["new"])
        self.assertEqual(self.local_names("Music/new"), ["z.mp3"])
        self.assertEqual(self.drive_names(f"{self.remote}/new"), ["z.mp3"])

    def test_records_from_before_this_change_still_recognise_a_moved_file(self):
        self.mkfile("Music/a.mp3", "A")
        self.mkfile("Music/sub/keep.mp3", "K")
        self.ok("sync")
        state_file = next((self.state / "sync").glob("*.json"))
        data = json.loads(state_file.read_text())
        for record in data["items"].values():
            record.pop("ino", None)
            record.pop("uid", None)
        state_file.write_text(json.dumps(data))
        os.rename(self.home / "Music/a.mp3", self.home / "Music/sub/a.mp3")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.drive_names(f"{self.remote}/sub"), ["a.mp3", "keep.mp3"])
        data = json.loads(state_file.read_text())
        for rel, record in data["items"].items():
            self.assertIn("ino", record, rel)
            self.assertIn("uid", record, rel)

    def test_copies_with_the_same_content_are_not_mistaken_for_a_move(self):
        self.mkfile("Music/a.mp3", "same", mtime=1700000000)
        self.ok("sync")
        state_file = next((self.state / "sync").glob("*.json"))
        data = json.loads(state_file.read_text())
        for record in data["items"].values():
            record.pop("ino", None)
        state_file.write_text(json.dumps(data))
        (self.home / "Music/a.mp3").unlink()
        self.mkfile("Music/b.mp3", "same", mtime=1700000000)
        self.mkfile("Music/c.mp3", "same", mtime=1700000000)
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.move_calls(), [])
        self.assertEqual(self.drive_names(self.remote), ["b.mp3", "c.mp3"])
        self.assertIn("a.mp3", self.drive_trash_names())

    def test_interrupted_moves_are_finished_by_the_next_run(self):
        self.mkfile("Music/old/1.mp3", "1")
        self.mkfile("Music/x.mp3", "X")
        self.ok("sync")
        os.rename(self.home / "Music/old", self.home / "Music/new")
        self.drive_move(f"{self.remote}/x.mp3", self.remote, "y.mp3")
        result = self.run_ez("sync", env={"FAKE_PD_HOOK": signal_on("rename", "TERM")})
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers() + self.calls_of("trash"), [])
        self.assertEqual(self.local_names("Music"), ["new", "y.mp3"])
        self.assertEqual(self.drive_names(self.remote), ["new", "y.mp3"])
        self.assertEqual(self.drive_trash_names(), [])
        self.assertEqual(self.desktop_trash(), {})

    def test_preview_lists_moves_and_changes_nothing(self):
        self.mkfile("Music/a.mp3", "A")
        self.mkfile("Music/b.mp3", "B")
        self.ok("sync")
        os.rename(self.home / "Music/a.mp3", self.home / "Music/a2.mp3")
        self.drive_move(f"{self.remote}/b.mp3", self.remote, "b2.mp3")
        self.clear_calls()
        out = self.ok("preview", "sync").stdout
        self.assertIn("move on Drive", out)
        self.assertIn("move locally", out)
        self.assertIn("a2.mp3", out)
        self.assertIn("b2.mp3", out)
        self.assertNotIn("trash", out)
        self.assertEqual(self.move_calls() + self.transfers(), [])
        self.assertEqual(self.local_names("Music"), ["a2.mp3", "b.mp3"])

    def test_undo_moves_things_back(self):
        self.mkfile("Music/a.mp3", "A")
        self.mkfile("Music/dir/b.mp3", "B")
        self.ok("sync")
        os.rename(self.home / "Music/a.mp3", self.home / "Music/a2.mp3")
        self.drive_move(f"{self.remote}/dir", self.remote, "dir2")
        self.ok("sync")
        self.assertEqual(self.local_names("Music"), ["a2.mp3", "dir2"])
        self.ok("undo", "last", "sync", "--yes")
        # The run's own moves are reversed; the ones made by hand stay.
        self.assertEqual(self.local_names("Music"), ["a2.mp3", "dir"])
        self.assertEqual(self.drive_names(self.remote), ["a.mp3", "dir2"])
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.local_names("Music"), ["a2.mp3", "dir2"])
        self.assertEqual(self.drive_names(self.remote), ["a2.mp3", "dir2"])


class BackupMoveTests(MoveTestCase):
    def setUp(self):
        super().setUp()
        self.backup("~/Documents")
        self.root = f"{BACKUP_ROOT}/Documents"

    def test_folder_renamed_on_the_laptop_is_renamed_in_the_backup(self):
        self.settings(f"backup-root = {BACKUP_ROOT}\ndelete-limit = 2\n")
        for n in range(5):
            self.mkfile(f"Documents/old/{n}.txt", str(n))
        self.ok("backup")
        os.rename(self.home / "Documents/old", self.home / "Documents/new")
        self.clear_calls()
        result = self.ok("backup")
        self.assertEqual(self.calls_of("upload"), [])
        self.assertEqual(self.calls_of("trash"), [])
        self.assertEqual(self.drive_names(self.root), ["new"])
        self.assertEqual(self.drive_read(f"{self.root}/new/3.txt"), "3")
        self.assertIn("1 moved", result.stdout)
        self.clear_calls()
        self.ok("backup")
        self.assertEqual(self.calls_of("upload") + self.move_calls() + self.calls_of("trash"), [])

    def test_file_moved_on_the_laptop_is_moved_in_the_backup(self):
        self.mkfile("Documents/a.txt", "A")
        self.mkfile("Documents/sub/b.txt", "B")
        self.ok("backup")
        os.rename(self.home / "Documents/a.txt", self.home / "Documents/sub/c.txt")
        self.clear_calls()
        self.ok("backup")
        self.assertEqual(self.calls_of("upload"), [])
        self.assertEqual(self.drive_names(f"{self.root}/sub"), ["b.txt", "c.txt"])
        self.assertEqual(self.drive_names(self.root), ["sub"])

    def test_moved_file_missing_from_drive_is_uploaded(self):
        self.mkfile("Documents/a.txt", "A")
        self.ok("backup")
        self.drive_trash(f"{self.root}/a.txt")
        os.rename(self.home / "Documents/a.txt", self.home / "Documents/b.txt")
        self.ok("backup")
        self.assertEqual(self.drive_read(f"{self.root}/b.txt"), "A")
        self.clear_calls()
        self.ok("backup")
        self.assertEqual(self.calls_of("upload") + self.move_calls(), [])

    def test_mirror_mode_moves_too(self):
        self.backup("~/Documents : mirror")
        self.mkfile("Documents/a.txt", "A")
        self.ok("backup")
        os.rename(self.home / "Documents/a.txt", self.home / "Documents/b.txt")
        self.clear_calls()
        self.ok("backup")
        self.assertEqual(self.calls_of("upload"), [])
        self.assertEqual(self.drive_names(self.root), ["b.txt"])

    def test_undo_moves_the_backup_copy_back(self):
        self.mkfile("Documents/a.txt", "A")
        self.ok("backup")
        os.rename(self.home / "Documents/a.txt", self.home / "Documents/b.txt")
        self.ok("backup")
        self.ok("undo", "last", "backup", "--yes")
        self.assertEqual(self.drive_names(self.root), ["a.txt"])


# --------------------------------------------------------------------------------------------
# README (issue #2)
# --------------------------------------------------------------------------------------------


class ReadmeTests(EzTestCase):
    def readme(self):
        return (HERE.parent / "README.md").read_text()

    def test_readme_is_no_longer_a_specification(self):
        text = self.readme().lower()
        self.assertNotIn("status: specification", text)
        self.assertNotIn("written before the code", text)

    def test_readme_names_the_tested_proton_drive_version(self):
        self.assertRegex(self.readme(), r"(?i)tested with[^\n]*0\.9\.0|0\.9\.0[^\n]*tested")

    def test_readme_covers_every_command_and_option_in_the_help(self):
        help_text, readme = self.ok("--help").stdout, self.readme()
        commands = set(re.findall(r"^  ezproton (\w+)", help_text, re.M))
        options = set(re.findall(r"(--[a-z][a-z-]+)", help_text))
        self.assertTrue(commands and options)
        for word in sorted(commands):
            self.assertIn(f"ezproton {word}", readme)
        for option in sorted(options):
            self.assertIn(option, readme)

    def test_readme_documents_behaviour_without_a_terminal(self):
        readme = self.readme()
        self.assertRegex(readme, r"(?s)`check`.{0,600}exits with 1")
        self.assertRegex(readme, r"(?s)Without a terminal.{0,200}`--yes`")
        self.assertRegex(readme, r"(?s)Without a terminal.{0,200}not saved")


# --------------------------------------------------------------------------------------------
# The fake proton-drive
# --------------------------------------------------------------------------------------------


def now_iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t if t is not None else time.time()))


class FakeDrive:
    """The fake Drive's database: a JSON file of nodes plus a folder of file contents."""

    def __init__(self, root):
        self.root = Path(root)
        self.db_path = self.root / "db.json"
        (self.root / "blobs").mkdir(exist_ok=True)

    def __enter__(self):
        self.lock = open(self.root / "db.lock", "w")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        if self.db_path.exists():
            self.db = json.loads(self.db_path.read_text())
        else:
            self.db = {"seq": 0, "nodes": {"ROOT": self.node("ROOT", None, ROOT_NAME, "folder")}}
        return self

    def __exit__(self, *exc):
        if exc[0] is None:
            self.db_path.write_text(json.dumps(self.db))
        self.lock.close()

    # Nodes ------------------------------------------------------------------------------

    def next_seq(self):
        self.db["seq"] += 1
        return self.db["seq"]

    def node(self, uid, parent, name, kind):
        t = time.time()
        return {"uid": uid, "parent": parent, "name": name, "type": kind, "created": t, "modified": t,
                "trashed": None, "trash_seq": None, "revisions": []}

    def new_node(self, parent, name, kind):
        seq = self.next_seq()
        uid = "VOL~" + hashlib.sha1(f"node{seq}".encode()).hexdigest()[:22] + "=="
        node = self.node(uid, parent["uid"], name, kind)
        node["created_seq"] = seq
        self.db["nodes"][uid] = node
        return node

    def nodes(self):
        return self.db["nodes"].values()

    def is_live(self, node):
        while node is not None:
            if node["trashed"] is not None:
                return False
            node = self.db["nodes"].get(node["parent"]) if node["parent"] else None
        return True

    def children(self, folder):
        kids = [n for n in self.nodes() if n["parent"] == folder["uid"] and n["trashed"] is None]
        return sorted(kids, key=lambda n: n.get("created_seq", 0))

    def trashed_top(self):
        return sorted((n for n in self.nodes() if n["trashed"] is not None), key=lambda n: n.get("created_seq", 0))

    def descendants(self, node):
        out = []
        for n in list(self.nodes()):
            if n["parent"] == node["uid"]:
                out.append(n)
                out.extend(self.descendants(n))
        return out

    # Paths ------------------------------------------------------------------------------

    @staticmethod
    def split(path):
        parts, current, escape = [], "", False
        for ch in path.lstrip("/"):
            if escape:
                current += ch
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == "/":
                parts.append(current)
                current = ""
            else:
                current += ch
        parts.append(current)
        return [p for p in parts if p != ""]

    def resolve_live(self, path, allow_trashed=False):
        """Resolve /my-files/... by names. Like proton-drive 0.9.0, a node UID works as a path
        segment at any depth (it finds that node wherever it is, even in the trash)."""
        parts = self.split(path)
        if not parts or parts[0] != ROOT_NAME:
            return None
        node = self.db["nodes"]["ROOT"]
        for part in parts[1:]:
            if part in self.db["nodes"] and part != "ROOT":
                node = self.db["nodes"][part]
                continue
            match = next((k for k in self.children(node) if k["name"] == part), None)
            if match is None:
                return None
            node = match
        if not allow_trashed and not self.is_live(node):
            return None
        return node

    def resolve_trash(self, path):
        parts = self.split(path)
        if len(parts) != 2 or parts[0] != "trash":
            return None
        return next((n for n in self.trashed_top() if n["name"] == parts[1]), None)

    def path_of(self, node):
        names = []
        while node is not None and node["uid"] != "ROOT":
            names.append(node["name"].replace("/", "\\/"))
            node = self.db["nodes"].get(node["parent"])
        return "/" + "/".join([ROOT_NAME] + names[::-1])

    def mkdir_path(self, path):
        node = self.db["nodes"]["ROOT"]
        for part in self.split(path)[1:]:
            match = next((k for k in self.children(node) if k["name"] == part), None)
            node = match or self.new_node(node, part, "folder")
        return node

    # Content ----------------------------------------------------------------------------

    def store(self, data):
        sha1 = hashlib.sha1(data).hexdigest()
        (self.root / "blobs" / sha1).write_bytes(data)
        return sha1

    def content(self, node):
        return (self.root / "blobs" / node["revisions"][-1]["sha1"]).read_bytes()

    def add_revision(self, node, data, mtime):
        seq = self.next_seq()
        node["revisions"].append({"uid": f"REV{seq}", "sha1": self.store(data), "size": len(data),
                                  "mtime": mtime if mtime is not None else time.time(), "created": time.time()})
        node["modified"] = time.time()

    def put_file(self, path, data, mtime=None):
        parts = self.split(path)
        parent = self.mkdir_path("/" + "/".join(parts[:-1]))
        node = next((k for k in self.children(parent) if k["name"] == parts[-1]), None)
        if node is None:
            node = self.new_node(parent, parts[-1], "file")
        self.add_revision(node, data, mtime)
        return node

    def trash(self, node):
        node["trashed"] = time.time()
        node["trash_seq"] = self.next_seq()

    # JSON output, shaped like proton-drive 0.9.0 ------------------------------------------

    def to_json(self, node):
        out = {
            "uid": node["uid"],
            "parentUid": node["parent"],
            "name": {"ok": True, "value": node["name"]},
            "type": node["type"],
            "creationTime": now_iso(node["created"]),
            "modificationTime": now_iso(node["modified"]),
            "trashTime": now_iso(node["trashed"]) if node["trashed"] is not None else None,
        }
        if node["type"] == "file" and node["revisions"]:
            rev = node["revisions"][-1]
            out["totalStorageSize"] = rev["size"]
            out["activeRevision"] = {
                "uid": rev["uid"],
                "state": "active",
                "creationTime": now_iso(rev["created"]),
                "storageSize": rev["size"],
                "claimedSize": rev["size"],
                "claimedModificationTime": now_iso(rev["mtime"]),
                "claimedDigests": {"sha1": rev["sha1"], "sha1Verified": False},
            }
        return out


OPTION_KEYS = {"-f": "f", "--file-conflict-strategy": "f", "-d": "d", "--folder-conflict-strategy": "d",
               "-t": "t", "--type": "t"}


def fake_main(argv):
    root = os.environ["FAKE_PD_ROOT"]
    with open(Path(root) / "calls.log", "a") as log:
        log.write(json.dumps(argv) + "\n")
    hook = os.environ.get("FAKE_PD_HOOK")
    if hook:
        # FAKE_PD_PARENT is ezproton's process ID, so a hook can signal it.
        subprocess.run(["sh", "-c", hook, "hook", *argv], env=dict(os.environ, FAKE_PD_PARENT=str(os.getppid())))
    for rule in filter(None, os.environ.get("FAKE_PD_SLOW", "").split(",")):
        command, _, seconds = rule.partition("=")
        if argv[1:2] == [command] or argv[:1] == [command]:
            time.sleep(float(seconds))
    locked = int(os.environ.get("FAKE_PD_LOCKED") or 0)
    if locked and argv[:1] != ["version"] and fake_counter(root, "locked", 1) <= locked:
        # What proton-drive 0.9.0 prints when its local cache is locked by another call.
        print('SQLiteError: database is locked\n      errno: 5,\n       code: "SQLITE_BUSY"\n'
              "      at setEntity (src/cache/sqliteCache.ts:26:15)\n"
              "Error details:\n{ code: 'SQLITE_BUSY', errno: 5, byteOffset: -1 }")
        print("=" * 47, file=sys.stderr)
        return 1
    if argv[1:2] == ["list"]:
        return fake_tracked_list(root, argv)
    if argv[1:2] == ["download"]:
        return fake_tracked_download(root, argv)
    if os.environ.get("FAKE_PD_OFFLINE"):
        print("Error: fetch failed (network unreachable)", file=sys.stderr)
        return 1
    if argv[:1] == ["version"]:
        print("Proton Drive CLI cli-drive@0.9.0+fake")
        return 0
    if os.environ.get("FAKE_PD_LOGGED_OUT"):
        print("You are not logged in. Run: proton-drive auth login", file=sys.stderr)
        return 1
    if len(argv) < 2 or argv[0] not in ("filesystem", "fs"):
        print(f"Command not found: {' '.join(argv)}", file=sys.stderr)
        return 1

    command, rest = argv[1], argv[2:]
    as_json = False
    options, args = {}, []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg in ("-j", "--json"):
            as_json = True
        elif arg in OPTION_KEYS:
            options[OPTION_KEYS[arg]] = rest[i + 1]
            i += 1
        elif arg == "--skip-thumbnails":
            options["skip_thumbnails"] = True
        else:
            args.append(arg)
        i += 1

    with FakeDrive(root) as d:
        return FAKE_COMMANDS[command](d, args, options, as_json)


def fake_counter(root, name, change):
    """A small shared counter file, for counting calls across fake processes."""
    path = Path(root) / f"{name}.count"
    with open(Path(root) / "counter.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = int(path.read_text()) if path.exists() else 0
        value += change
        path.write_text(str(value))
        if name == "running":
            peak = Path(root) / "peak.count"
            if value > (int(peak.read_text()) if peak.exists() else 0):
                peak.write_text(str(value))
        return value


def fake_tracked_list(root, argv):
    """list, with FAKE_PD_THROTTLE (refuse the first N listings) and a record of how many
    listings ran at the same time (peak.count)."""
    throttle = int(os.environ.get("FAKE_PD_THROTTLE") or 0)
    if throttle and fake_counter(root, "throttled", 1) <= throttle:
        print("Error: Too many requests (429). Please slow down.", file=sys.stderr)
        return 1
    flaky = int(os.environ.get("FAKE_PD_FLAKY") or 0)
    if flaky and fake_counter(root, "flaky", 1) <= flaky:
        # An unfamiliar error, printed the way proton-drive 0.9.0 prints errors.
        print("SocketClosedUnexpectedly: The socket connection was closed unexpectedly\n"
              "      at fetch (unknown:1:1)\nError details:\n{ code: 'ECONNRESET', errno: 0 }")
        print("=" * 47, file=sys.stderr)
        return 1
    fail_after = os.environ.get("FAKE_PD_LIST_FAIL_AFTER")
    if fail_after is not None and fake_counter(root, "listed", 1) > int(fail_after):
        print("Error: Internal server error", file=sys.stderr)
        return 1
    running = fake_counter(root, "running", 1)
    with open(Path(root) / "concurrency.log", "a") as log:
        log.write(f"{running}\n")
    try:
        time.sleep(float(os.environ.get("FAKE_PD_LIST_DELAY") or 0))
        if os.environ.get("FAKE_PD_OFFLINE"):
            print("Error: fetch failed (network unreachable)", file=sys.stderr)
            return 1
        rest = argv[2:]
        as_json = "--json" in rest or "-j" in rest
        args = [a for a in rest if a not in ("--json", "-j")]
        with FakeDrive(root) as d:
            return fake_list(d, args, {}, as_json)
    finally:
        fake_counter(root, "running", -1)


def fake_tracked_download(root, argv):
    """download, without holding the fake Drive's lock while "transferring", so several can run at
    once. FAKE_PD_DOWNLOAD_DELAY slows each call, FAKE_PD_DOWNLOAD_HANG makes the first N calls
    hang without writing anything, FAKE_PD_CHUNK_DELAY writes files in 4 slow chunks."""
    rest, options, args = argv[2:], {}, []
    i = 0
    while i < len(rest):
        if rest[i] in OPTION_KEYS:
            options[OPTION_KEYS[rest[i]]] = rest[i + 1]
            i += 2
            continue
        args.append(rest[i])
        i += 1
    *sources, target = args
    files = []
    with FakeDrive(root) as d:
        def collect(node, folder):
            dest = os.path.join(folder, node["name"])
            if node["type"] == "folder":
                files.append((dest, None))
                for kid in d.children(node):
                    collect(kid, dest)
            else:
                files.append((dest, d.content(node)))
        for source in sources:
            node = d.resolve_live(source)
            if node is None:
                print(f"Node not found: {source}", file=sys.stderr)
                return 1
            collect(node, target)
    hang = int(os.environ.get("FAKE_PD_DOWNLOAD_HANG") or 0)
    if hang and fake_counter(root, "hung", 1) <= hang:
        time.sleep(3600)
    fake_counter(root, "downloading", 1)
    try:
        peak = Path(root) / "download-peak.count"
        with open(Path(root) / "counter.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            now = int((Path(root) / "downloading.count").read_text())
            if now > (int(peak.read_text()) if peak.exists() else 0):
                peak.write_text(str(now))
        time.sleep(float(os.environ.get("FAKE_PD_DOWNLOAD_DELAY") or 0))
        chunk_delay = float(os.environ.get("FAKE_PD_CHUNK_DELAY") or 0)
        count = 0
        for dest, data in files:
            if data is None:
                os.makedirs(dest, exist_ok=True)
                continue
            with open(dest, "wb") as handle:
                if chunk_delay:
                    step = max(1, len(data) // 4)
                    for start in range(0, len(data), step):
                        handle.write(data[start:start + step])
                        handle.flush()
                        time.sleep(chunk_delay)
                else:
                    handle.write(data)
            count += 1
        print(f"Transfer summary:\n  Downloaded: {count} items")
        return 0
    finally:
        fake_counter(root, "downloading", -1)


def fake_info(d, args, options, as_json):
    path = args[0]
    node = d.resolve_trash(path) if path.startswith("/trash/") else d.resolve_live(path, allow_trashed=True)
    if node is None:
        print("Trashed node not found" if path.startswith("/trash/") else f"Node not found: {path}", file=sys.stderr)
        return 1
    print(json.dumps(d.to_json(node)) if as_json else f"{node['type']} {node['name']}")
    return 0


def fake_list(d, args, options, as_json):
    path = args[0]
    if path.rstrip("/") == "/trash":
        items = d.trashed_top()
    else:
        node = d.resolve_live(path)
        if node is None or node["type"] != "folder":
            print(f"Node not found: {path}", file=sys.stderr)
            return 1
        items = d.children(node)
    if as_json:
        print(json.dumps([d.to_json(n) for n in items]))
    else:
        for n in items:
            print(f"{'🗂️ ' if n['type'] == 'folder' else '📄 '} {n['name']}")
    return 0


def fake_create_folder(d, args, options, as_json):
    parent = d.resolve_live(args[0])
    if parent is None:
        print(f"Node not found: {args[0]}", file=sys.stderr)
        return 1
    if any(k["name"] == args[1] for k in d.children(parent)):
        print("A file or folder with that name already exists", file=sys.stderr)
        return 1
    print(json.dumps(d.to_json(d.new_node(parent, args[1], "folder")), indent=2))
    return 0


def fake_upload(d, args, options, as_json):
    *sources, target = args
    parent = d.resolve_live(target)
    if parent is None:
        print(f"Node not found: {target}", file=sys.stderr)
        return 1
    strategy = options.get("f")
    fail_pattern = os.environ.get("FAKE_PD_FAIL")
    stats = {"uploaded": 0, "bytes": 0, "skipped": 0, "failed": []}

    thumb_fail = os.environ.get("FAKE_PD_THUMB_FAIL")

    def upload_file(folder, path):
        name = os.path.basename(path)
        if fail_pattern and fnmatch.fnmatch(name, fail_pattern):
            stats["failed"].append(f"{name}: Error: simulated upload failure")
            return
        if thumb_fail and fnmatch.fnmatch(name, thumb_fail) and not options.get("skip_thumbnails"):
            stats["failed"].append(f"{name}: ValidationError: Failed to generate thumbnails (use --skip-thumbnails "
                                   "to upload without thumbnails): Image: unrecognised format")
            return
        try:
            data = Path(path).read_bytes()
        except OSError as error:
            stats["failed"].append(f"{name}: Error: EACCES: permission denied, open '{path}' ({error.strerror})")
            return
        mtime = os.stat(path).st_mtime
        existing = next((k for k in d.children(folder) if k["name"] == name), None)
        if existing is not None and existing["type"] == "file":
            if existing["revisions"] and existing["revisions"][-1]["sha1"] == hashlib.sha1(data).hexdigest():
                stats["skipped"] += 1
                return
            if strategy == "skip":
                stats["skipped"] += 1
                return
            if strategy == "replace":
                d.trash(existing)
                existing = None
            elif strategy != "create-new-revision":
                stats["failed"].append(f"{name}: Error: conflict, no strategy")
                return
        node = existing or d.new_node(folder, name, "file")
        d.add_revision(node, data, mtime)
        stats["uploaded"] += 1
        stats["bytes"] += len(data)
        print(f"  - {name}")

    def upload_dir(folder, path):
        name = os.path.basename(path.rstrip("/"))
        existing = next((k for k in d.children(folder) if k["name"] == name and k["type"] == "folder"), None)
        if existing is None:
            existing = d.new_node(folder, name, "folder")
            stats["uploaded"] += 1
        for entry in sorted(os.listdir(path)):
            full = os.path.join(path, entry)
            if os.path.islink(full):
                continue
            (upload_dir if os.path.isdir(full) else upload_file)(existing, full)

    for source in sources:
        if os.path.isdir(source) and not os.path.islink(source):
            upload_dir(parent, source)
        elif os.path.exists(source):
            upload_file(parent, source)
        else:
            stats["failed"].append(f"{os.path.basename(source)}: Error: ENOENT: no such file or directory")

    print("Transfer summary:")
    print(f"  Uploaded: {stats['uploaded']} items ({stats['bytes']} B)")
    if stats["skipped"]:
        print(f"  Skipped: {stats['skipped']} items")
    if stats["failed"]:
        print(f"  Failed: {len(stats['failed'])} items")
        for line in stats["failed"]:
            print(f"  - {line}")
        print(f"{len(stats['failed'])} item(s) failed to upload")
        return 1
    return 0


def fake_download(d, args, options, as_json):
    *sources, target = args
    strategy = options.get("f", "skip")
    if strategy not in ("rename", "remove", "skip"):
        print(f'Invalid conflict strategy "{strategy}". Expected one of: rename, remove, skip', file=sys.stderr)
        return 1
    count = 0

    def write(node, folder):
        nonlocal count
        dest = os.path.join(folder, node["name"])
        if node["type"] == "folder":
            os.makedirs(dest, exist_ok=True)
            for kid in d.children(node):
                write(kid, dest)
            return
        if os.path.exists(dest):
            if strategy == "skip":
                return
            if strategy == "rename":
                dest += " (1)"
        Path(dest).write_bytes(d.content(node))
        count += 1

    for source in sources:
        node = d.resolve_live(source)
        if node is None:
            print(f"Node not found: {source}", file=sys.stderr)
            return 1
        write(node, target)
    print(f"Transfer summary:\n  Downloaded: {count} items")
    return 0


def fake_trash(d, args, options, as_json):
    nodes = []
    for path in args:
        node = d.resolve_live(path)
        if node is None:
            print(f"Node not found: {d.split(path)[-1]}", file=sys.stderr)
            return 1
        nodes.append(node)
    for node in nodes:
        d.trash(node)
        print(f"✅ {node['name']}")
    return 0


def fake_restore(d, args, options, as_json):
    status = 0
    for path in args:
        if not path.startswith("/trash/"):
            print(f'Path "{path}" is not supported', file=sys.stderr)
            return 1
        node = d.resolve_trash(path)
        if node is None:
            print("Trashed node not found", file=sys.stderr)
            return 1
        parent = d.db["nodes"].get(node["parent"])
        if parent is None or not d.is_live(parent):
            print(f"❌ {node['name']}: Parent folder not found")
            status = 1
            continue
        if any(k["name"] == node["name"] for k in d.children(parent)):
            print(f"❌ {node['name']}: A file or folder with that name already exists")
            status = 1
            continue
        node["trashed"] = None
        node["trash_seq"] = None
        print(f"✅ {node['name']}")
    return status


def fake_delete(d, args, options, as_json):
    for path in args:
        node = d.resolve_trash(path)
        if node is None:
            print("Trashed node not found", file=sys.stderr)
            return 1
        for n in [node] + d.descendants(node):
            d.db["nodes"].pop(n["uid"], None)
        print(f"✅ {node['name']}")
    return 0


def fake_move(d, args, options, as_json):
    # Like proton-drive 0.9.0: every path is checked first ("Node not found", exit 1, nothing
    # moved); then each item prints ✅ or ❌ (a name already taken), and the exit status is 0.
    *sources, target = args
    parent = d.resolve_live(target)
    nodes = []
    for path in sources:
        node = d.resolve_live(path)
        if node is None:
            print(f"Node not found: {d.split(path)[-1]}", file=sys.stderr)
            return 1
        nodes.append(node)
    if parent is None or parent["type"] != "folder":
        print(f"Node not found: {d.split(target)[-1]}", file=sys.stderr)
        return 1
    for node in nodes:
        if os.environ.get("FAKE_PD_MOVE_FAIL"):
            print(f"❌ {node['name']}: Error: simulated move failure")
        elif any(k["name"] == node["name"] and k["uid"] != node["uid"] for k in d.children(parent)):
            print(f"❌ {node['name']}: An item with that name already exists in destination folder")
        else:
            node["parent"] = parent["uid"]
            print(f"✅ {node['name']}")
    return 0


def fake_rename(d, args, options, as_json):
    path, name = args
    node = d.resolve_live(path)
    if node is None:
        print(f"Node not found: {d.split(path)[-1]}", file=sys.stderr)
        return 1
    if os.environ.get("FAKE_PD_MOVE_FAIL"):
        print("Error: simulated rename failure", file=sys.stderr)
        return 1
    parent = d.db["nodes"][node["parent"]]
    if any(k["name"] == name and k["uid"] != node["uid"] for k in d.children(parent)):
        print("A file or folder with that name already exists", file=sys.stderr)
        return 1
    node["name"] = name
    print(f"{{\n  uid: '{node['uid']}',\n  name: {{ ok: true, value: '{name}' }}\n}}")
    return 0


FAKE_COMMANDS = {
    "info": fake_info,
    "list": fake_list,
    "create-folder": fake_create_folder,
    "upload": fake_upload,
    "up": fake_upload,
    "download": fake_download,
    "trash": fake_trash,
    "restore": fake_restore,
    "delete": fake_delete,
    "move": fake_move,
    "rename": fake_rename,
}


if __name__ == "__main__":
    if sys.argv[1:2] == ["--fake-proton-drive"]:
        sys.exit(fake_main(sys.argv[2:]))
    unittest.main()
