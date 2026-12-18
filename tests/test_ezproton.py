#!/usr/bin/env python3
"""Tests for ezproton.

Run from the repository root:  python3 -m unittest discover tests

Every test runs the real `ezproton` program against a fake `ezproton-drive`. The fake is at the
bottom of this file, which acts as that program when it's run with --fake-ezproton-drive. Its Drive
is a temporary folder.
"""

import contextlib
import fcntl
import fnmatch
import hashlib
import importlib.machinery
import io
import json
import os
import pty
import random
import re
import select
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
EZPROTON = HERE.parent / "ezproton"
ROOT_NAME = "my-files"


# --------------------------------------------------------------------------------------------
# Test helpers
# --------------------------------------------------------------------------------------------


def load_ezproton():
    loader = importlib.machinery.SourceFileLoader("ezproton_module", str(EZPROTON))
    module = types.ModuleType(loader.name)
    loader.exec_module(module)
    return module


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
        fake = bin_dir / "ezproton-drive"
        fake.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{Path(__file__).resolve()}" --fake-ezproton-drive "$@"\n')
        fake.chmod(0o755)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{bin_dir}:/usr/local/bin:/usr/bin:/bin",
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "XDG_STATE_HOME": str(self.home / ".local" / "state"),
            "XDG_CACHE_HOME": str(self.home / ".cache"),
            "XDG_DATA_HOME": str(self.home / ".local" / "share"),
            "FAKE_ROOT": str(self.drive_root),
            "NO_COLOR": "1",
            "LANG": "C.UTF-8",
            "EZPROTON_KEEP_FREE": "0",
        }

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

    def run_tty(self, *args, answers=(), env=None, timeout=60, program=(sys.executable, str(EZPROTON))):
        """Run ezproton in a pseudo-terminal, sending each answer when output goes quiet."""
        full_env = dict(self.env, **(env or {}))
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(self.home)
            os.execve(program[0], [*program, *args], full_env)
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
        return [c for c in self.calls() if c[0] == command]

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
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt")
        result = self.ok()
        self.assertIn("Usage", result.stdout)
        self.assertEqual(self.calls(), [])

    def test_help_and_version(self):
        self.assertRegex(self.ok("--version").stdout, r"ezproton \d+\.\d+")
        commands = re.findall(r"^  (\w+)  ", self.ok("--help").stdout, re.M)
        self.assertIn("sync", commands)
        for command in commands:
            with self.subTest(command=command):
                self.assertIn(f"Usage: ezproton {command}", self.ok(command, "--help").stdout)
        self.assertIn("--for TIME", self.ok("restore", "--help").stdout)
        self.assertEqual(self.calls(), [])

    def test_unknown_command_is_an_error(self):
        result = self.run_ez("bakup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("bakup", result.stderr)

    def test_unknown_option_is_an_error(self):
        self.assertEqual(self.run_ez("sync", "--dry").returncode, 1)
        self.assertEqual(self.run_ez("last", "--files").returncode, 1)

    def test_path_argument_must_match_a_configured_entry(self):
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt")
        (self.home / "Other").mkdir()
        result = self.run_ez("sync", str(self.home / "Other"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("Documents", result.stderr)
        self.assertEqual(self.calls_of("upload"), [])

    def test_arguments_that_mean_nothing_are_refused(self):
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/sub/a.txt")
        for args in (["pause", "x"], ["resume", "x"], ["service", "maybe"], ["edit", "sync", "rules"], ["edit"], ["mode"],
                     ["undo", "Documents/sub"], ["preview", "Documents/sub"], ["pause", "--for"], ["pause", "--for", "soon"],
                     ["offload", "Documents/sub", "--now", "--after", "3d"], ["resume", "--for", "3d"]):
            with self.subTest(args=args):
                result = self.run_ez(*args)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("ezproton --help", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_a_pair_named_twice_is_handled_once(self):
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt")
        self.assertEqual(self.ok("preview", "Documents", "~/Documents").stdout.count("↔"), 1)

    def test_relative_path_argument_is_resolved_from_the_current_folder(self):
        self.sync("~/Documents : /my-files/Documents", "~/Work : /my-files/Work")
        self.mkfile("Documents/a.txt")
        self.mkfile("Work/b.txt")
        self.ok("sync", ".", cwd=str(self.home / "Documents"))
        self.assertTrue(self.drive_exists("/my-files/Documents/a.txt"))
        self.assertFalse(self.drive_exists("/my-files/Work"))

    def test_double_dash_allows_paths_starting_with_a_dash(self):
        self.sync("~/-notes : /my-files/-notes")
        self.mkfile("-notes/a.txt")
        self.ok("sync", "--", "-notes", cwd=str(self.home))
        self.assertTrue(self.drive_exists("/my-files/-notes/a.txt"))


# --------------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------------


class ConfigTests(EzTestCase):
    def test_comments_spaces_windows_line_endings_and_duplicates_are_ignored(self):
        self.write_config("sync", "  # comment\r\n\r\n  ~/Documents/ : /my-files/Documents  \r\n~/Documents/ : /my-files/Documents\r\n")
        self.write_config("exclude", " node_modules \r\n#x\r\n")
        self.mkfile("Documents/a.txt")
        self.mkfile("Documents/node_modules/dep.js")
        self.ok("sync")
        self.assertTrue(self.drive_exists("/my-files/Documents/a.txt"))
        self.assertFalse(self.drive_exists("/my-files/Documents/node_modules"))

    def test_relative_paths_in_config_are_refused(self):
        self.sync("Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt")
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Documents", result.stderr)
        self.assertEqual(self.calls_of("upload"), [])

    def test_drive_path_must_be_inside_my_files(self):
        self.sync("~/Music : /Music")
        self.mkfile("Music/a.mp3")
        self.assertEqual(self.run_ez("sync").returncode, 1)

    def test_escaped_separator_in_a_path(self):
        self.sync(r"~/Times 12\:30 : /my-files/Times")
        self.mkfile("Times 12:30/a.txt", "t")
        self.ok("sync")
        self.assertEqual(self.drive_read("/my-files/Times/a.txt"), "t")

    def test_mistakes_are_explained_and_nothing_is_done(self):
        self.mkfile("Music/a.mp3")
        pair = "~/Music : /my-files/Music\n"
        for name, text, said in (
                ("settings", "delete-limit 5", 'expected "name = value"'),
                ("settings", "delete-limit = many", "whole number"),
                ("settings", "drive-check = often", "must be a time"),
                ("settings", "backup-root = /my-files/Backups", 'unknown setting "backup-root"'),
                ("sync", "~/Music", "local folder : Drive folder"),
                ("sync", "~/Music : /my-files/Music : x", "local folder : Drive folder"),
                ("settings", "autolink = maybe", "must be on or off"),
                ("sync", "~/Music : /my-files/../x", "must be /my-files or a folder inside it"),
                ("sync", "~/Music : /Music", "must be /my-files or a folder inside it"),
                ("sync", pair + "~/Music/Live : /my-files/Music/Live", "~/Music/Live is inside ~/Music"),
                ("sync", "/ : /my-files/Everything", "not / itself"),
                ("sync", pair + "~/Music : /my-files/Other", "listed twice"),
                ("sync", pair + "~/Videos : /my-files/Music", "listed twice")):
            with self.subTest(text=text):
                self.settings("")
                self.write_config("rules", "~/Music/Live/old : upload\n")
                self.write_config("sync", pair)
                self.write_config(name, text + "\n")
                result = self.run_ez("sync")
                self.assertEqual(result.returncode, 1)
                self.assertIn(said, result.stderr)
                self.assertIn(said, self.run_ez("check").stdout)
        self.assertEqual(self.calls_of("upload"), [])

    def test_settings_are_used(self):
        self.settings("delete-limit = 0   # none\noffload-after = 2h\ndrive-check = 1s\n")
        module = load_ezproton()
        with mock.patch.object(module, "CONFIG_DIR", str(self.config)):
            config = module.load_config()
        self.assertEqual((config.problems, config.delete_limit, config.offload_after, config.drive_check), ([], 0, 7200, 3600))

    def test_nothing_set_up_says_what_to_do(self):
        for command in ("sync", "preview", "check", "status"):
            self.assertIn("ezproton edit sync", self.ok(command).stdout, command)

    def test_a_missing_folder_is_left_out_and_the_rest_goes_on(self):
        self.sync("~/Gone : /my-files/Gone", "~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt")
        for command in ("preview", "sync"):
            result = self.run_ez(command)
            self.assertEqual(result.returncode, 2)
            self.assertIn("~/Gone doesn't exist, so it wasn't synced.", result.stderr)
        self.assertTrue(self.drive_exists("/my-files/Documents/a.txt"))
        self.assertFalse(self.drive_exists("/my-files/Gone"))
        self.assertEqual(self.run_ez("sync", "Gone").returncode, 1)

    def test_exclude_line_with_a_slash_is_ignored_with_a_warning(self):
        self.sync("~/Documents : /my-files/Documents")
        self.exclude("sub/a.txt")
        self.mkfile("Documents/sub/a.txt")
        result = self.ok("sync")
        self.assertIn("sub/a.txt", result.stderr)
        self.assertTrue(self.drive_exists("/my-files/Documents/sub/a.txt"))



# --------------------------------------------------------------------------------------------
# Uploads, and what every sync does first
# --------------------------------------------------------------------------------------------


class UploadTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Documents : /my-files/Documents")
        self.root = "/my-files/Documents"

    def test_first_sync_uploads_files_but_not_excluded_names_or_symlinks(self):
        self.exclude("node_modules", "*.iso")
        self.mkfile("Documents/a.txt", "A")
        self.mkfile("Documents/sub/b.txt", "B")
        self.mkfile("Documents/proj/node_modules/dep.js")
        self.mkfile("Documents/big.iso")
        os.symlink("/etc/hostname", self.home / "Documents/link")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.root}/a.txt"), "A")
        self.assertEqual(self.drive_read(f"{self.root}/sub/b.txt"), "B")
        self.assertTrue(self.drive_exists(f"{self.root}/proj"))
        self.assertFalse(self.drive_exists(f"{self.root}/proj/node_modules"))
        self.assertFalse(self.drive_exists(f"{self.root}/big.iso"))
        self.assertFalse(self.drive_exists(f"{self.root}/link"))

    def test_unchanged_files_are_not_uploaded_again(self):
        self.mkfile("Documents/a.txt", "A")
        self.ok("sync")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.calls_of("upload"), [])

    def test_changed_file_becomes_a_new_version(self):
        self.mkfile("Documents/a.txt", "v1")
        self.ok("sync")
        self.mkfile("Documents/a.txt", "version 2", mtime=time.time() + 5)
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.root}/a.txt"), "version 2")
        self.assertEqual(self.drive_revisions(f"{self.root}/a.txt"), 2)

    def test_deleted_file_goes_to_drive_trash(self):
        self.mkfile("Documents/a.txt")
        self.mkfile("Documents/b.txt")
        self.ok("sync")
        (self.home / "Documents/a.txt").unlink()
        self.ok("sync")
        self.assertFalse(self.drive_exists(f"{self.root}/a.txt"))
        self.assertTrue(self.drive_exists(f"{self.root}/b.txt"))
        self.assertIn("a.txt", self.drive_trash_names())

    def test_deleted_folder_is_trashed_as_one_item(self):
        self.mkfile("Documents/old/x.txt")
        self.mkfile("Documents/old/y.txt")
        self.mkfile("Documents/keep.txt")
        self.ok("sync")
        shutil.rmtree(self.home / "Documents/old")
        self.ok("sync")
        self.assertEqual(self.drive_trash_names(), ["old"])
        self.assertTrue(self.drive_exists(f"{self.root}/keep.txt"))

    def test_newly_excluded_file_is_left_on_drive(self):
        self.mkfile("Documents/a.txt")
        self.mkfile("Documents/b.log")
        self.ok("sync")
        self.exclude("*.log")
        self.ok("sync")
        self.assertTrue(self.drive_exists(f"{self.root}/b.log"))

    def test_unreadable_file_is_skipped_and_its_drive_copy_kept(self):
        self.mkfile("Documents/a.txt", "A")
        secret = self.mkfile("Documents/s.txt", "S")
        self.ok("sync")
        self.mkfile("Documents/s.txt", "S2", mtime=time.time() + 5)
        secret.chmod(0)
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 2)
        self.assertIn("s.txt", result.stdout + result.stderr)
        self.assertEqual(self.drive_read(f"{self.root}/s.txt"), "S")

    def test_upload_failure_is_partial_and_retried_next_run(self):
        self.mkfile("Documents/a.txt", "A")
        self.mkfile("Documents/bad.txt", "B")
        result = self.run_ez("sync", env={"FAKE_FAIL": "bad.txt"})
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.drive_exists(f"{self.root}/bad.txt"))
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.root}/bad.txt"), "B")

    def test_lost_state_reuploads_and_deletes_nothing(self):
        self.mkfile("Documents/a.txt")
        self.mkfile("Documents/b.txt")
        self.ok("sync")
        shutil.rmtree(self.state)
        (self.home / "Documents/b.txt").unlink()
        self.ok("sync")
        self.assertTrue(self.drive_exists(f"{self.root}/b.txt"))
        (self.home / "Documents/a.txt").unlink()
        self.ok("sync")
        self.assertFalse(self.drive_exists(f"{self.root}/a.txt"))

    def test_deletion_limit_stops_before_changing_anything(self):
        self.settings("delete-limit = 2\n")
        for n in range(4):
            self.mkfile(f"Documents/f{n}.txt")
        self.ok("sync")
        for n in range(4):
            (self.home / f"Documents/f{n}.txt").unlink()
        self.mkfile("Documents/new.txt")
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 3)
        self.assertIn("--yes", result.stdout + result.stderr)
        self.assertTrue(self.drive_exists(f"{self.root}/f0.txt"))
        self.assertFalse(self.drive_exists(f"{self.root}/new.txt"))
        self.ok("sync", "--yes")
        self.assertFalse(self.drive_exists(f"{self.root}/f0.txt"))
        self.assertTrue(self.drive_exists(f"{self.root}/new.txt"))

    def test_emptying_a_pair_takes_its_name_not_only_yes(self):
        """Issue #45: everything in ~/Pictures was deleted through a symlink, and --yes sent it all to
        Drive's trash."""
        self.settings("delete-limit = 2\n")
        for n in range(4):
            self.mkfile(f"Documents/sub/f{n}.txt", "0123456789")
        self.ok("sync")
        shutil.rmtree(self.home / "Documents/sub")
        said = "This empties ~/Documents on Drive: all 4 files (40 B) go to Drive's trash."
        self.assertIn(said, self.ok("preview").stdout)
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 3)
        self.assertRegex(result.stdout, r"trash on Drive\s+1 item \(4 files\), 40 B")
        self.assertIn(said, result.stdout)
        result = self.run_ez("sync", "--yes")   # no terminal to type the name in
        self.assertEqual(result.returncode, 3)
        self.assertIn("--yes isn't enough for that", result.stdout)
        code, out = self.run_tty("sync", "--yes", answers=["yes"])
        self.assertEqual(code, 3, out)
        self.assertIn("Nothing was changed.", out)
        self.assertTrue(self.drive_exists(f"{self.root}/sub/f0.txt"))
        self.assertEqual(self.drive_trash_names(), [])
        code, out = self.run_tty("sync", "--yes", answers=["Documents"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.drive_trash_names(), ["sub"])

    def test_emptying_and_adding_something_only_takes_yes(self):
        self.settings("delete-limit = 2\n")
        for n in range(4):
            self.mkfile(f"Documents/f{n}.txt")
        self.ok("sync")
        self.ok("preview")
        for n in range(4):
            (self.home / f"Documents/f{n}.txt").unlink()
        self.mkfile("Documents/new.txt")
        self.assertNotIn("This empties", self.run_ez("sync").stdout)
        self.ok("sync", "--yes")

    def test_offline_fails_before_doing_anything(self):
        self.mkfile("Documents/a.txt")
        result = self.run_ez("sync", env={"FAKE_OFFLINE": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.drive_exists(f"{self.root}/a.txt"))

    def test_logged_out_mentions_how_to_log_in(self):
        self.mkfile("Documents/a.txt")
        result = self.run_ez("sync", env={"FAKE_LOGGED_OUT": "/"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("ezproton-drive login", result.stderr)

    def test_only_one_run_at_a_time(self):
        self.mkfile("Documents/a.txt")
        self.state.mkdir(parents=True, exist_ok=True)
        with open(self.state / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.run_ez("sync")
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
        self.settings("delete-limit = 2\n")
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
        # FAKE_HOOK runs a shell command before every fake call, so a file can change
        # between ezproton's scan and its transfers.
        self.mkfile("Music/a.mp3", "v1")
        self.first_sync()
        self.mkfile("Music/a.mp3", "v2", mtime=time.time() + 5)
        target = self.home / "Music/a.mp3"
        hook = f"case \"$*\" in *upload*) printf v3 > '{target}'; touch -d '+60 seconds' '{target}';; esac"
        result = self.run_ez("sync", env={"FAKE_HOOK": hook})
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
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt", "A")
        self.ok("sync", env={"EZPROTON_CALL_TIMEOUT": "1", "FAKE_SLOW": "upload=2.5"})
        self.assertEqual(self.drive_read("/my-files/Documents/a.txt"), "A")

    def test_downloads_have_no_time_limit(self):
        self.sync("~/Music : /my-files/Music")
        (self.home / "Music").mkdir()
        self.drive_put("/my-files/Music/a.mp3", "A")
        self.ok("sync", env={"EZPROTON_CALL_TIMEOUT": "1", "FAKE_SLOW": "download=2.5"})
        self.assertEqual(self.read("Music/a.mp3"), "A")

    def test_a_hung_quick_call_times_out(self):
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt")
        started = time.time()
        result = self.run_ez("sync", env={"EZPROTON_CALL_TIMEOUT": "1", "FAKE_SLOW": "info=5"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("timed out", result.stderr)
        self.assertLess(time.time() - started, 4.5)


# --------------------------------------------------------------------------------------------
# check, preview, last
# --------------------------------------------------------------------------------------------


class InspectionTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Documents : /my-files/Documents", "~/Music : /my-files/Music")
        self.mkfile("Documents/a.txt")
        self.mkfile("Music/song.mp3")

    def test_check_lists_entries_and_transfers_nothing(self):
        result = self.ok("check")
        self.assertIn("~/Documents", result.stdout)
        self.assertIn("~/Music", result.stdout)
        self.assertIn("/my-files/Music", result.stdout)
        self.assertEqual(self.calls_of("upload") + self.calls_of("download") + self.calls_of("trash"), [])

    def test_check_says_what_it_knows(self):
        self.assertIn("not created yet", self.ok("check", "Music").stdout)
        self.ok("sync")
        out = self.ok("check", "Music").stdout
        self.assertNotIn("not created yet", out)
        self.assertNotIn("~/Documents", out)
        self.assertRegex(out, r"last sync: +success")
        result = self.run_ez("check", env={"FAKE_OFFLINE": "1"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("can't reach Proton Drive", result.stdout)
        self.assertRegex(result.stdout, r"on Drive: +unknown")

    def test_check_reports_a_missing_folder(self):
        self.sync("~/Documents : /my-files/Documents", "~/Gone : /my-files/Gone")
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
        self.assertFalse(self.drive_exists("/my-files/Documents/a.txt"))
        self.assertFalse((self.home / "Music/from-phone.mp3").exists())
        self.assertEqual(self.calls_of("upload") + self.calls_of("download"), [])

    def test_preview_shows_trash_actions(self):
        self.ok("sync")
        (self.home / "Documents/a.txt").unlink()
        self.drive_trash("/my-files/Music/song.mp3")
        out = self.ok("preview").stdout
        self.assertRegex(out, r"trash.*Drive.*a\.txt|a\.txt.*trash.*Drive")
        self.assertRegex(out, r"trash.*(locally|desktop).*song\.mp3|song\.mp3.*trash.*(locally|desktop)")
        self.assertTrue(self.drive_exists("/my-files/Documents/a.txt"))

    def test_preview_excluded_lists_skipped_paths(self):
        self.exclude("*.log")
        self.mkfile("Documents/debug.log")
        out = self.ok("preview", "--excluded").stdout
        self.assertIn("debug.log", out)
        self.assertIn("*.log", out)

    def test_preview_warns_about_the_deletion_limit(self):
        self.settings("delete-limit = 1\n")
        self.mkfile("Documents/b.txt")
        self.ok("sync")
        (self.home / "Documents/a.txt").unlink()
        (self.home / "Documents/b.txt").unlink()
        result = self.run_ez("preview")
        self.assertIn("--yes", result.stdout + result.stderr)

    def test_last_reports_each_run(self):
        self.ok("sync", "~/Documents")
        out = self.ok("last").stdout
        self.assertIn("~/Documents", out)
        self.assertIn("success", out.lower())
        self.assertIn("~/Music", out)
        self.assertIn("never", out.lower())

    def test_last_reports_a_partial_run_and_its_log(self):
        self.mkfile("Documents/bad.txt")
        self.run_ez("sync", env={"FAKE_FAIL": "bad.txt"})
        out = self.ok("last").stdout
        self.assertIn("partial", out.lower())
        self.assertIn("bad.txt", out)
        self.assertIn("simulated upload failure", self.ok("last", "--log").stdout)


# --------------------------------------------------------------------------------------------
# undo
# --------------------------------------------------------------------------------------------


class UndoTests(EzTestCase):
    def test_undo_trashes_new_uploads_and_restores_trashed_files(self):
        self.sync("~/Documents : /my-files/Documents")
        root = "/my-files/Documents"
        self.mkfile("Documents/old.txt", "O")
        self.ok("sync")
        (self.home / "Documents/old.txt").unlink()
        self.mkfile("Documents/new.txt", "N")
        self.ok("sync")
        self.ok("undo", "--yes")
        self.assertFalse(self.drive_exists(f"{root}/new.txt"))
        self.assertEqual(self.drive_read(f"{root}/old.txt"), "O")

    def test_undo_lists_new_versions_for_manual_restore(self):
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt", "v1")
        self.ok("sync")
        self.mkfile("Documents/a.txt", "v2", mtime=time.time() + 5)
        self.ok("sync")
        result = self.run_ez("undo", "--yes")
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
        self.ok("undo", "--yes")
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
        self.ok("undo", "--yes")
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
        result = self.run_ez("undo", "--yes")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.read("Music/new.mp3"), "edited after")

    def test_a_run_can_only_be_undone_once(self):
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt")
        self.ok("sync")
        self.ok("undo", "--yes")
        self.assertEqual(self.run_ez("undo", "--yes").returncode, 1)

    def test_undo_without_a_terminal_needs_yes(self):
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt")
        self.ok("sync")
        result = self.run_ez("undo")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--yes", result.stderr)
        self.assertTrue(self.drive_exists("/my-files/Documents/a.txt"))

    def test_undo_asks_first(self):
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt")
        self.ok("sync")
        code, out = self.run_tty("undo", answers=["n"])
        self.assertEqual(code, 0)
        self.assertIn("Nothing was changed.", out)
        self.assertTrue(self.drive_exists("/my-files/Documents/a.txt"))

    def test_next_sync_after_undo_redoes_the_same_work(self):
        self.sync("~/Documents : /my-files/Documents")
        self.mkfile("Documents/a.txt")
        self.ok("sync")
        self.ok("undo", "--yes")
        self.assertFalse(self.drive_exists("/my-files/Documents/a.txt"))
        self.ok("sync")
        self.assertTrue(self.drive_exists("/my-files/Documents/a.txt"))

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
        self.ok("edit", "sync", env={"EDITOR": self.editor("~/Documents : /my-files/x\n")})
        self.assertEqual((self.config / "sync").read_text(), "~/Documents : /my-files/x\n")

    def test_edit_creates_a_missing_file_with_an_example(self):
        script = self.tmp / "keep.py"
        script.write_text("pass\n")
        self.ok("edit", "sync", env={"EDITOR": f"{sys.executable} {script}"})
        text = (self.config / "sync").read_text()
        self.assertTrue(all(line.startswith("#") or not line.strip() for line in text.splitlines()))
        self.assertIn(":", text)

    def test_invalid_edit_can_be_discarded(self):
        self.sync("~/Documents : /my-files/Documents")
        code, out = self.run_tty("edit", "sync", env={"EDITOR": self.editor("Documents : /my-files/x\n")}, answers=["d"])
        self.assertIn("Documents", out)
        self.assertEqual((self.config / "sync").read_text(), "~/Documents : /my-files/Documents\n")

    def test_invalid_edit_can_be_kept_anyway(self):
        code, out = self.run_tty("edit", "sync", env={"EDITOR": self.editor("Documents : /my-files/x\n")}, answers=["k"])
        self.assertEqual((self.config / "sync").read_text(), "Documents : /my-files/x\n")

    def test_editor_precedence(self):
        visual, editor = self.editor("~/FromVisual : /my-files/x\n"), self.editor("~/FromEditor : /my-files/x\n")
        self.ok("edit", "sync", env={"VISUAL": visual, "EDITOR": editor})
        self.assertEqual((self.config / "sync").read_text(), "~/FromVisual : /my-files/x\n")
        self.ok("edit", "sync", env={"EDITOR": editor})
        self.assertEqual((self.config / "sync").read_text(), "~/FromEditor : /my-files/x\n")

    def test_the_file_can_be_chosen_from_a_menu(self):
        code, out = self.run_tty("edit", env={"EDITOR": self.editor("*.iso\n")}, answers=["3"])
        self.assertEqual(code, 0, out)
        self.assertEqual((self.config / "exclude").read_text(), "*.iso\n")

    def test_an_editor_that_fails_changes_nothing(self):
        result = self.run_ez("edit", "sync", env={"EDITOR": "false"})
        self.assertEqual(result.returncode, 1)
        self.assertFalse((self.config / "sync").exists())
        self.assertEqual(list(self.config.glob("*.edit")), [])

    def test_edit_without_a_terminal_refuses_problems(self):
        self.assertEqual(self.run_ez("edit", "sync", env={"EDITOR": self.editor("x\n")}).returncode, 1)
        self.assertFalse((self.config / "sync").exists())

    def test_edit_unknown_file_is_an_error(self):
        self.assertEqual(self.run_ez("edit", "folders", env={"EDITOR": "true"}).returncode, 1)


# --------------------------------------------------------------------------------------------
# Interrupted runs (issue #3)
# --------------------------------------------------------------------------------------------


def signal_on(command, signal_name):
    """A FAKE_HOOK that signals ezproton when it asks ezproton-drive for `command`."""
    return f'case " $* " in *" {command} "*) kill -{signal_name} "$FAKE_PARENT"; sleep 3;; esac'


class InterruptTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Documents : /my-files/Documents")
        self.root = "/my-files/Documents"
        self.mkfile("Documents/a.txt", "A")
        self.mkfile("Documents/b.txt", "B")
        self.ok("sync")
        # Next run: upload c.txt, then trash b.txt (interrupted there).
        self.mkfile("Documents/c.txt", "C")
        (self.home / "Documents/b.txt").unlink()

    def test_interrupted_sync_is_recorded_as_interrupted(self):
        result = self.run_ez("sync", env={"FAKE_HOOK": signal_on("trash", "TERM")})
        self.assertEqual(result.returncode, 130, result.stdout + result.stderr)
        self.assertIn("interrupted", (result.stdout + result.stderr).lower())
        self.assertIn("interrupted", self.ok("last").stdout.lower())

    def test_ctrl_c_is_handled_the_same_way(self):
        result = self.run_ez("sync", env={"FAKE_HOOK": signal_on("trash", "INT")})
        self.assertEqual(result.returncode, 130)
        self.assertIn("interrupted", self.ok("last").stdout.lower())

    def test_undo_reverses_the_finished_part_of_an_interrupted_run(self):
        self.run_ez("sync", env={"FAKE_HOOK": signal_on("trash", "TERM")})
        self.assertEqual(self.drive_read(f"{self.root}/c.txt"), "C")
        self.ok("undo", "--yes")
        self.assertFalse(self.drive_exists(f"{self.root}/c.txt"))
        self.assertTrue(self.drive_exists(f"{self.root}/b.txt"))

    def test_next_run_finishes_without_redoing_the_finished_part(self):
        self.run_ez("sync", env={"FAKE_HOOK": signal_on("trash", "TERM")})
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.calls_of("upload"), [])
        self.assertFalse(self.drive_exists(f"{self.root}/b.txt"))
        self.assertIn("b.txt", self.drive_trash_names())

    def test_a_killed_run_can_still_be_undone(self):
        # SIGKILL can't be caught: what was done must already be on disk.
        result = self.run_ez("sync", env={"FAKE_HOOK": signal_on("trash", "KILL")})
        self.assertEqual(result.returncode, -9)
        self.assertIn("didn't finish", self.ok("last").stdout)
        self.ok("undo", "--yes")
        self.assertFalse(self.drive_exists(f"{self.root}/c.txt"))

    def test_interrupted_sync_keeps_what_it_finished(self):
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a.mp3", "a1")
        self.mkfile("Music/b.mp3", "b1")
        self.ok("sync")
        self.mkfile("Music/a.mp3", "a2 laptop", mtime=time.time() + 5)
        self.drive_put("/my-files/Music/b.mp3", "b2 drive")
        result = self.run_ez("sync", env={"FAKE_HOOK": signal_on("download", "TERM")})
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
        self.sync("~/Documents : /my-files/Documents", "~/Music : /my-files/Music")
        for n in range(3):
            self.mkfile(f"Documents/d{n}/file{n}.txt", "x" * (n + 1) * 1000)
        (self.home / "Music").mkdir()
        for n in range(3):
            self.drive_put(f"/my-files/Music/album{n}/song{n}.mp3", "s" * 2000)
        self.mkfile("Music/local.mp3", "L")

    def test_output_without_a_terminal_has_no_control_characters(self):
        for command in ("preview", "sync"):
            result = self.ok(command)
            for stream in (result.stdout, result.stderr):
                self.assertNotIn("\r", stream)
                self.assertNotIn("\x1b", stream)

    def test_without_a_terminal_each_phase_gets_a_plain_line(self):
        sync = self.ok("sync").stderr
        self.assertIn("Uploading", sync)
        self.assertIn("Listing Drive", sync)
        self.assertIn("Downloading", sync)

    def test_quiet_shows_only_the_summary(self):
        result = self.ok("sync", "--quiet")
        self.assertEqual(result.stderr, "")
        self.assertIn("success", result.stdout)

    def test_quiet_is_refused_where_it_means_nothing(self):
        self.assertEqual(self.run_ez("check", "--quiet").returncode, 1)

    def test_progress_bars_in_a_terminal(self):
        code, out = self.run_tty("sync", env={"COLUMNS": "100"})
        self.assertEqual(code, 0, out)
        self.assertIn("Listing Drive", out)
        self.assertIn("Downloading", out)
        self.assertRegex(out, "[█░]")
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
        self.ok("sync")
        code, out = self.run_tty("undo", "--yes", env={"COLUMNS": "100"})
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
        code, out = self.run_tty("sync", env={"COLUMNS": "120", "FAKE_SLOW": "list=0.6"})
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
        path = self.drive_root / "listing.peak"
        return int(path.read_text()) if path.exists() else 0

    def test_many_folders_are_listed_at_the_same_time(self):
        self.ok("sync", env={"FAKE_LIST_DELAY": "2"})
        self.assertEqual(self.peak(), 8)

    def test_the_number_listed_at_once_can_be_set(self):
        self.ok("sync", env={"FAKE_LIST_DELAY": "0.2", "EZPROTON_LIST_WORKERS": "2"})
        self.assertLessEqual(self.peak(), 2)
        self.assertEqual(self.read("Music/album11/song.mp3"), "s11")

    def test_throttled_listings_are_retried(self):
        result = self.run_ez("sync", env={"FAKE_THROTTLE": "4", "EZPROTON_RETRY_DELAY": "0.05"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for n in range(12):
            self.assertEqual(self.read(f"Music/album{n}/song.mp3"), f"s{n}")

    def test_throttling_that_never_stops_fails_cleanly(self):
        started = time.time()
        result = self.run_ez("sync", env={"FAKE_THROTTLE": "100000", "EZPROTON_RETRY_DELAY": "0.05"})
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
        result = self.run_ez("sync", env={"EZPROTON_LIST_WORKERS": "4", "FAKE_LIST_FAIL_AFTER": "15",
                                          "FAKE_LIST_DELAY": "0.05", "EZPROTON_RETRY_DELAY": "0.05"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("Internal server error", result.stderr)
        # An unfamiliar error is tried 3 times per folder; the 4 busy workers stop with it, and the
        # other ~40 queued folders are never listed.
        self.assertLessEqual(len(self.calls_of("list")), 15 + 4 * 3 + 2)
        self.assertLess(time.time() - started, 15)

    def test_ctrl_c_stops_the_walk_quickly(self):
        flag = self.drive_root / "signalled"
        hook = (f'n=$(grep -c \'"list"\' {self.drive_root}/calls.log); '
                f'if [ "$n" -ge 12 ] && mkdir {flag} 2>/dev/null; then kill -INT "$FAKE_PARENT"; fi; true')
        started = time.time()
        result = self.run_ez("sync", env={"EZPROTON_LIST_WORKERS": "4", "FAKE_LIST_DELAY": "0.2",
                                          "FAKE_HOOK": hook})
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertLessEqual(len(self.calls_of("list")), 12 + 4 + 2)
        self.assertLess(time.time() - started, 15)

    def test_a_signal_never_interrupts_a_pool_at_work(self):
        """Wherever the main thread is, the error comes out of results(), or of shutdown()."""
        ez = load_ezproton()
        signals = []

        def give_signal():
            signals.append(1)
            ez._signals = 0
            ez._on_signal(2, None)

        with self.assertRaises(ez.Interrupted):
            give_signal()   # no pool: at once
        done = []
        with self.assertRaises(ez.Interrupted):
            with ez.Pool(2) as pool:
                pool.start("a", done.append, "a")
                give_signal()
                pool.start("b", done.append, "b")
                done.append("no error yet")
                for _ in pool.results():
                    done.append("never")
        self.assertIn("no error yet", done)
        self.assertNotIn("never", done)
        with self.assertRaises(ez.Interrupted):
            with ez.Pool(2) as pool:
                self.assertEqual(pool.map(str, range(20)), [str(n) for n in range(20)])
                give_signal()
                done.append("after results()")
        self.assertEqual(done[-1], "after results()")
        self.assertEqual((ez.Pool.open, len(signals)), ([], 3))

    def test_retries_are_shown_while_they_happen(self):
        env = {"FAKE_THROTTLE": "2", "EZPROTON_RETRY_DELAY": "0.8", "EZPROTON_LIST_WORKERS": "4"}
        self.assertIn("retrying", self.ok("sync", env=env).stderr)
        (self.drive_root / "throttle.count").unlink()
        shutil.rmtree(self.state)
        code, out = self.run_tty("sync", env=dict(env, COLUMNS="140"))
        self.assertEqual(code, 0, out)
        self.assertIn("slowing requests", out)

    def test_throttling_halves_the_number_of_listings_at_once(self):
        # The first listings are refused; afterwards fewer run at once, then it ramps back up.
        self.ok("sync", env={"FAKE_THROTTLE": "4", "EZPROTON_RETRY_DELAY": "0.3",
                             "EZPROTON_LIST_WORKERS": "8", "FAKE_LIST_DELAY": "0.1"})
        levels = [int(x) for x in (self.drive_root / "concurrency.log").read_text().split()]
        self.assertLessEqual(max(levels[:4]), 4, levels[:12])

    def test_preview_keeps_a_log_of_the_error(self):
        result = self.run_ez("preview", env={"FAKE_LIST_FAIL_AFTER": "0"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("preview.log", result.stderr)
        self.assertIn("Internal server error", (self.state / "preview.log").read_text())


# --------------------------------------------------------------------------------------------
# ezproton-drive itself: starting, ending, and not answering (issue #23)
# --------------------------------------------------------------------------------------------


class ProgramTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/here", "H")
        self.drive_put("/my-files/Music/dir/there", "T")

    def helpers(self):
        log = self.drive_root / "helpers.log"
        return len(log.read_text().split()) if log.exists() else 0

    def fail_again(self):
        (self.drive_root / "breaks.count").unlink(missing_ok=True)

    def assert_synced(self):
        self.assertEqual(self.read("Music/dir/there"), "T")
        self.assertEqual(self.drive_read("/my-files/Music/here"), "H")

    def test_one_of_it_does_everything_when_it_works(self):
        self.ok("sync")
        self.assert_synced()
        self.assertEqual(self.helpers(), 1)
        self.assertIn("Proton Drive: logged in", self.ok("check").stdout)
        self.assertIn('$ ezproton-drive upload {"files": ["', self.ok("last", "--log").stdout)

    def test_it_must_be_installed_and_signed_in(self):
        result = self.run_ez("sync", env={"FAKE_LOGGED_OUT": "/"})
        self.assertEqual(result.returncode, 1)
        self.assertIn('Log in with "ezproton-drive login"', result.stderr)
        program = self.tmp / "bin/ezproton-drive"
        self.env["PATH"] = str(program.parent)   # never a real one that's installed
        program.chmod(0o644)
        self.assertIn("ezproton-drive can't be started: Permission denied", self.run_ez("sync").stderr)
        program.unlink()
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 1)
        self.assertIn("ezproton-drive isn't installed", result.stderr)

    def test_it_never_outlives_ezproton(self):
        for signal_name, code in (("TERM", 130), ("KILL", -9)):
            result = self.run_ez("sync", env={"FAKE_HOOK": signal_on("list", signal_name)})
            self.assertEqual(result.returncode, code, result.stderr)
            deadline = time.time() + 10
            while any(os.path.exists(f"/proc/{pid}") for pid in (self.drive_root / "helpers.log").read_text().split()):
                self.assertLess(time.time(), deadline, "it's still there")
                time.sleep(0.05)

    def test_names_that_are_hard_to_pass_on(self):
        names = ["it's", 'a "b" c', "back\\slash", " spaces ", "tab\tbed", "$HOME `x` *?", "é 日本 🎉",
                 "line\nbreak", "car\rriage", "line\u2028separator", "'", '"']
        for content in ("1", "22"):   # the second time, the folder is looked up by its name
            for name in names:
                self.mkfile(f"Music/{name}/in/{content}", name)
            self.ok("sync")
            for name in names:
                self.assertEqual(self.drive_read(f"/my-files/Music/{name}/in/{content}"), name)

    def test_listing_goes_on_with_a_new_one_when_it_ends(self):
        for how in ("dies", "vanishes", "babbles"):
            with self.subTest(how):
                self.fail_again()
                before = self.helpers()
                self.ok("sync", env={"FAKE_BREAKS": f"list={how}", "EZPROTON_RETRY_DELAY": "0.05"})
                self.assertEqual(self.helpers(), before + 2)
                self.assert_synced()

    def test_why_it_ended_is_reported(self):
        for how, why in (("dies", "TypeError: undefined is not a function"), ("vanishes", "exit code 7"),
                         ("babbles", "unreadable answer")):
            with self.subTest(how):
                self.fail_again()
                result = self.run_ez("sync", env={"FAKE_BREAKS": f"info={how}"})
                self.assertEqual(result.returncode, 1)
                self.assertIn(f"ezproton-drive stopped: {why}", result.stderr)

    def test_a_change_it_didnt_finish_is_left_for_the_next_run(self):
        self.ok("sync")
        for what, change in (("upload", lambda: self.mkfile("Music/new", "N")),
                             ("trash", lambda: (self.home / "Music/here").unlink()),
                             ("download", lambda: self.drive_put("/my-files/Music/more", "M"))):
            with self.subTest(what):
                change()
                self.fail_again()
                self.clear_calls()
                result = self.run_ez("sync", env={"FAKE_BREAKS": f"{what}=dies"})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(self.calls_of(what), [])   # not tried again
                self.ok("sync")
        self.assertEqual(self.drive_read("/my-files/Music/new"), "N")
        self.assertFalse(self.drive_exists("/my-files/Music/here"))
        self.assertEqual(self.read("Music/more"), "M")

    def test_a_folder_that_isnt_created(self):
        self.mkfile("Other/file", "O")
        self.sync("~/Other : /my-files/New/Other")
        for how, why in (("hangs", "ezproton-drive create timed out after 4 s"),
                         ("dies", "can't create /my-files/New on Drive: ezproton-drive stopped")):
            with self.subTest(how):
                self.fail_again()
                result = self.run_ez("sync", env={"FAKE_BREAKS": f"create={how}", "EZPROTON_CALL_TIMEOUT": "4",
                                                  "EZPROTON_CANCEL_TIMEOUT": "0.5"})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(why, result.stdout + result.stderr)
        self.ok("sync")
        self.assertEqual(self.drive_read("/my-files/New/Other/file"), "O")

    def test_a_folder_that_someone_else_creates_at_the_same_moment(self):
        self.mkfile("Other/file", "O")
        self.sync("~/Other : /my-files/New/Other")
        self.ok("sync", env={"FAKE_BEATEN": "1"})
        self.assertEqual(self.drive_read("/my-files/New/Other/file"), "O")

    def test_a_download_that_cant_be_stopped_is_stopped_the_hard_way(self):
        self.ok("sync", env={"FAKE_BREAKS": "download=hangs", "EZPROTON_STALL_TIMEOUT": "2",
                             "EZPROTON_CANCEL_TIMEOUT": "0.5"})
        self.assertEqual(self.helpers(), 2)
        self.assert_synced()

    def test_undo_restores_the_right_one_of_several_with_the_same_name(self):
        self.ok("sync")
        (self.home / "Music/here").unlink()
        self.ok("sync")
        for content in ("other 1", "other 2"):
            self.drive_put("/my-files/here", content)
            with self.drive() as d:
                d.trash(d.resolve_live("/my-files/here"))
        self.ok("undo", "--yes")
        self.assertEqual(self.drive_read("/my-files/Music/here"), "H")
        self.assertEqual(self.drive_trash_names(), ["here", "here"])


class InstallTestCase(EzTestCase):
    """install.sh and sdk/build.sh, with stand-ins for systemctl and everything that downloads or builds."""

    SYSTEMCTL = """#!/bin/sh
echo "$*" >>"$HOME/systemctl-calls"
[ ! -e "$HOME/no-systemd" ]
"""
    GIT = """#!/bin/sh
echo "git $*" >>"$HOME/built"
case "$1" in
    init) mkdir -p "$3/cli/src" ;;
    clone) for folder; do :; done; mkdir "$folder"; cp -r "$REPO/ezproton" "$REPO/ezproton.service" "$REPO/install.sh" "$REPO/integrations" "$REPO/sdk" "$folder" ;;
esac
"""
    BUN = """#!/bin/sh
[ "$1" != --version ] || { echo %s; exit; }
echo "bun $1" >>"$HOME/built"
[ ! -e "$HOME/fail-$(basename "$1")" ] || { echo "error: $1 failed" >&2; exit 1; }
[ "$1" = install ] && mkdir node_modules && exit
# The SDK's source is in a folder next to this one.
[ -d ../node_modules/ ] && [ -f src/ezproton/serve.ts ] && mkdir release && cat >release/ezproton-drive <<END && chmod +x release/ezproton-drive
#!/bin/sh
echo "\\$1" >>"$HOME/ran"
case "\\$1" in
    version) echo "$CLI_APP_VERSION_NAME@$CLI_VERSION js@$JS_VERSION"; [ ! -e "$HOME/broken" ] ;;
    logout) [ ! -e "$HOME/offline" ] ;;
esac
END
"""
    CURL = """#!/bin/sh
echo "curl $*" >>"$HOME/built"
while [ "$1" != -o ]; do shift; done
cp "$HOME/bun.zip" "$2" 2>/dev/null
"""

    def setUp(self):
        super().setUp()
        self.bun_version = re.search(r"(?m)^bun_version=(\S+)", (HERE.parent / "sdk/build.sh").read_text())[1]
        for name, script in (("systemctl", self.SYSTEMCTL), ("git", self.GIT), ("bun", self.BUN % self.bun_version),
                             ("curl", self.CURL)):
            self.program(name, script)
        self.bin = self.home / ".local/bin"
        self.unit = self.home / ".local/share/systemd/user/ezproton.service"
        (self.tmp / "work").mkdir()
        self.env.update(TMPDIR=str(self.tmp / "work"), REPO=str(HERE.parent))

    def tearDown(self):
        self.assertEqual(list((self.tmp / "work").iterdir()), [])
        super().tearDown()

    def program(self, name, text):
        path = self.tmp / "bin" / name
        path.write_text(text)
        path.chmod(0o755)

    def install(self, *args, code=0, piped=False):
        script = HERE.parent / "install.sh"
        (self.home / "systemctl-calls").write_text("")
        (self.home / "built").write_text("")
        result = subprocess.run(["bash", "-s", "--", *args] if piped else [str(script), *args], env=self.env, cwd=self.tmp,
                                input=script.read_text() if piped else "", capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def turned_on(self):
        return "--user enable --now ezproton.service" in (self.home / "systemctl-calls").read_text()


class InstallTests(InstallTestCase):
    def test_the_service_is_installed_and_turned_on(self):
        out = self.install("--user")
        self.assertIn("The service is on", out)
        self.assertIn("ezproton-drive login", out)
        self.assertIn("unofficial", out)
        self.assertTrue(self.turned_on())
        self.assertIn(f"ExecStart={self.bin}/ezproton service\n", self.unit.read_text())
        self.assertEqual((self.bin / "ezproton").read_text(), EZPROTON.read_text())
        self.assertEqual(sorted(os.listdir(self.bin)), ["ezproton", "ezproton-drive"])
        # An update leaves it as it is now, which may be off.
        self.assertNotIn("login", self.install("--user"))
        self.assertFalse(self.turned_on())
        self.assertIn("--user try-restart ezproton.service", (self.home / "systemctl-calls").read_text())

    def test_the_integrations_come_along_and_are_updated(self):
        self.program("folio", "#!/bin/sh\n")
        self.sync("~/School : /my-files/School")
        out = self.install("--user")
        self.assertNotIn("Folio", out)
        self.assertNotIn("pdate", out)
        installed = [str(self.bin / "ezproton"), "integrations"]
        subprocess.run([*installed, "install", "folio"], env=self.env, check=True, capture_output=True)
        plugin = self.home / ".local/share/folio/plugins/proton-drive/proton-drive"
        self.assertTrue(plugin.exists())
        self.assertNotIn("Folio", self.install("--user"))
        plugin.write_text("an older one")
        self.assertIn("Updated the Folio menu", self.install("--user"))
        self.assertEqual(plugin.read_text(), (HERE.parent / "integrations/folio/proton-drive/proton-drive").read_text())
        self.install("--user", "--uninstall", "--yes")
        self.assertFalse((self.home / ".local/share/ezproton").exists())

    def test_without_the_service(self):
        self.install("--user", "--no-service")
        self.assertTrue((self.bin / "ezproton").exists())
        self.assertFalse(self.unit.exists())
        self.assertFalse(self.turned_on())
        self.install("--user")
        self.assertTrue(self.turned_on())

    def test_without_systemd(self):
        (self.home / "no-systemd").touch()
        self.assertIn("needs systemd", self.install("--user"))
        self.assertTrue((self.bin / "ezproton").exists())

    def test_uninstalling(self):
        self.install("--user")
        (self.home / "ran").unlink()
        self.assertIn("Removed", self.install("--user", "--uninstall", "--yes"))
        self.assertIn("--user disable --now ezproton.service", (self.home / "systemctl-calls").read_text())
        self.assertEqual((self.unit.exists(), os.listdir(self.bin)), (False, []))
        self.assertEqual(self.read("ran"), "logout\n")
        self.assertIn("isn't installed", self.install("--user", "--uninstall", "--yes"))

    def test_uninstalling_offline_says_that_the_session_stays(self):
        self.install("--user")
        (self.home / "offline").touch()
        self.assertIn("Couldn't sign out", self.install("--user", "--uninstall", "--yes"))
        self.assertEqual(os.listdir(self.bin), [])

    def test_without_a_clone(self):
        self.install("--user", piped=True)
        self.assertIn("--branch main https://github.com/RubyDevil/ezproton ", self.read("built"))
        self.assertTrue(self.turned_on())
        self.assertEqual((self.bin / "ezproton").read_text(), EZPROTON.read_text())

    def test_ezproton_drive_is_built_when_it_changed(self):
        self.install("--user")
        built = self.read("built")
        self.assertRegex(built, r"fetch -q --depth 1 https://github.com/ProtonDriveApps/sdk [0-9a-f]{40}\n")
        self.assertIn(f"apply {HERE.parent}/sdk/proton.patch\n", built)
        self.assertNotIn("curl", built)   # Bun is already there
        says = subprocess.run([str(self.bin / "ezproton-drive"), "version"], env=self.env, capture_output=True, text=True).stdout
        self.assertRegex(says, rf"^external-drive-ezproton@{re.escape(load_ezproton().VERSION)}-stable\+[0-9a-f]{{8}} js@[0-9.]+\n$")
        self.install("--user")
        self.assertEqual(self.read("built"), "")
        (self.bin / "ezproton-drive").write_text("#!/bin/sh\necho another version\n")
        self.install("--user")
        self.assertIn("bun install", self.read("built"))

    def test_a_failed_build_changes_nothing(self):
        for step in ("fail-install", "fail-build-cli.mjs", "broken"):
            (self.home / step).touch()
            self.assertIn("The build failed.\nNothing was installed.", self.install("--user", code=1))
            (self.home / step).unlink()
        self.assertFalse(self.bin.exists())

    def test_bun_is_downloaded_and_checked(self):
        self.program("bun", "#!/bin/sh\necho 1.0.0\n")
        self.program("uname", "#!/bin/sh\necho aarch64\n")
        self.assertIn("Couldn't download Bun", self.install("--user", code=1))
        self.assertIn(f"/bun-v{self.bun_version}/bun-linux-aarch64", self.read("built"))
        (self.home / "bun.zip").write_text("something else")
        self.assertIn("failed its SHA-256 check", self.install("--user", code=1))
        self.assertFalse(self.bin.exists())
        # As if the right one was downloaded.
        for platform in ("aarch64", "aarch64-musl"):
            with zipfile.ZipFile(self.home / "bun.zip", "a" if platform != "aarch64" else "w") as archive:
                archive.writestr(f"bun-linux-{platform}/bun", self.BUN % self.bun_version)
        self.program("sha256sum", '#!/bin/sh\ncat >/dev/null\n[ "$1" = -c ] || echo 0123456789\n')
        self.install("--user")
        self.assertTrue((self.bin / "ezproton-drive").exists())
        self.program("uname", "#!/bin/sh\necho riscv64\n")
        (self.bin / "ezproton-drive").unlink()
        self.assertIn("can't be built for riscv64", self.install("--user", code=1))

    def test_it_asks_once_about_new_versions(self):
        for answer, setting in (("", "on"), ("n", "off")):
            with self.subTest(answer=answer):
                script = {"program": (str(HERE.parent / "install.sh"),), "answers": [answer]}
                code, out = self.run_tty("--user", **script)
                self.assertEqual(code, 0, out)
                self.assertIn("encryption", out)
                self.assertIn("Tell you about new versions? [Y/n]", out)
                settings = self.config / "settings"
                self.assertTrue(settings.read_text().endswith(f"\nupdate-check = {setting}\n"))
                self.assertNotIn("Tell you", self.run_tty("--user", **script)[1])
                settings.unlink()
        # Without anyone to ask, the default stays.
        self.install("--user")
        self.assertFalse(settings.exists())

    def test_options(self):
        self.assertIn("unknown option: --usr", self.install("--usr", code=1))
        self.assertIn("--no-service", self.install("--help"))
        for args in ((), ("--help",)):
            result = subprocess.run([str(HERE.parent / "sdk/build.sh"), *args], env=self.env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("sdk/build.sh FILE", result.stderr)


class UpdateTests(InstallTestCase):
    """ezproton update, with releases in a folder instead of on GitHub."""

    def setUp(self):
        super().setUp()
        self.installed = self.bin / "ezproton"
        self.version = load_ezproton().VERSION
        self.releases = self.tmp / "releases"
        self.releases.mkdir()
        self.env["EZPROTON_RELEASES"] = (self.releases / "list.json").as_uri()
        self.publish()
        self.install("--user")

    def publish(self, *versions, **more):
        """Make these the releases, next to the one that's installed."""
        listed = []
        for version in (self.version, *versions):
            name = f"ezproton-{version}"
            archive = self.releases / f"{name}.tar.gz"
            with tarfile.open(archive, "w:gz") as files:
                for part in ("install.sh", "ezproton.service", "integrations", "sdk"):
                    files.add(HERE.parent / part, f"{name}/{part}", filter=lambda f: None if "node_modules" in f.name else f)
                program = self.tmp / "program"
                program.write_text(EZPROTON.read_text().replace(f'VERSION = "{self.version}"', f'VERSION = "{version}"'))
                program.chmod(0o755)
                files.add(program, f"{name}/ezproton")
            checksum = self.releases / f"{name}.tar.gz.sha256"
            checksum.write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")
            listed.append({"tag_name": f"v{version}", "draft": False, "prerelease": False, "html_url": "https://example.org",
                           "body": f"### Added\n- News of {version}, see [the docs](https://example.org).\x1b[2J",
                           "assets": [{"name": f.name, "browser_download_url": f.as_uri()} for f in (archive, checksum)], **more})
        (self.releases / "list.json").write_text(json.dumps(listed))

    def update(self, *args, code=0):
        result = subprocess.run([str(self.installed), "update", *args], env=self.env, cwd=self.home, input="",
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def installed_version(self):
        return subprocess.run([str(self.installed), "--version"], env=self.env, capture_output=True, text=True).stdout.split()[1]

    def test_updating(self):
        self.assertIn("is the latest version", self.update())
        self.publish("99.0.0", "100.0.0")
        out = self.update("--check")
        self.assertLess(out.index("News of 100.0.0, see the docs."), out.index("News of 99.0.0"))
        self.assertNotIn("\x1b", out)
        self.assertIn("needs confirmation", self.update(code=1))
        code, out = self.run_tty("update", program=(str(self.installed),), answers=["n"])
        self.assertIn("Nothing was changed", out)
        self.assertEqual(self.installed_version(), self.version)
        (self.home / "systemctl-calls").write_text("")
        code, out = self.run_tty("update", program=(str(self.installed),), answers=[""])
        self.assertEqual((code, self.installed_version()), (0, "100.0.0"), out)
        self.assertNotIn("Tell you about", out)
        self.assertIn("try-restart", self.read("systemctl-calls"))
        self.assertFalse(self.turned_on())   # it stays on or off
        self.assertIn("is the latest version", self.update())

    def test_without_the_service(self):
        self.unit.unlink()
        self.publish("99.0.0")
        self.update("--yes")
        self.assertEqual((self.installed_version(), self.unit.exists()), ("99.0.0", False))

    def test_drafts_and_test_versions_dont_count(self):
        self.publish("99.0.0", prerelease=True)
        self.assertIn("is the latest version", self.update())
        self.publish("99.0.0-rc1", "0.9.0")
        self.assertIn("is the latest version", self.update())

    def test_what_goes_wrong_changes_nothing(self):
        before = self.installed.read_bytes()
        self.publish("99.0.0")
        checksum = self.releases / "ezproton-99.0.0.tar.gz.sha256"
        right = checksum.read_text()
        for wrong in ("0" * 64, ""):
            checksum.write_text(wrong)
            self.assertIn("doesn't match its checksum", self.update("--yes", code=1))
        checksum.write_text(right)
        (self.home / "fail-install").touch()
        self.assertIn("the update failed", self.update("--yes", code=1))
        self.publish("99.0.0", assets=[])
        self.assertIn("can't be downloaded this way", self.update("--yes", code=1))
        for answer in ("<html>", "{}", '{"message": "rate limit"}', "[1]"):
            (self.releases / "list.json").write_text(answer)
            self.assertIn("doesn't understand", self.update("--yes", code=1))
        (self.releases / "list.json").unlink()
        self.assertIn("can't be reached", self.update("--yes", code=1))
        self.assertEqual(self.installed.read_bytes(), before)

    def test_it_waits_for_a_sync(self):
        self.publish("99.0.0")
        self.state.mkdir(parents=True, exist_ok=True)
        with open(self.state / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            updating = subprocess.Popen([str(self.installed), "update", "--yes"], env=self.env, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True)
            time.sleep(2)
            self.assertIsNone(updating.poll())
            self.assertEqual(self.installed_version(), self.version)
        out, _ = updating.communicate(timeout=60)
        self.assertEqual((updating.returncode, self.installed_version()), (0, "99.0.0"), out)

    def test_other_ways_to_install(self):
        self.publish("99.0.0")
        self.assertIn("git pull", self.ok("update", "--yes").stdout)
        (self.home / ".local/share/ezproton/installed-in").unlink()
        self.assertIn("as a package", self.update("--yes"))
        self.assertEqual(self.installed_version(), self.version)

    def test_notify_is_a_setting(self):
        self.settings("delete-limit = 7\nupdate-check = on\n")
        self.update("notify", "off")
        self.assertEqual((self.config / "settings").read_text(), "delete-limit = 7\nupdate-check = off\n")
        self.update("notify", "on")
        self.assertEqual((self.config / "settings").read_text(), "delete-limit = 7\nupdate-check = on\n")
        self.update("notify", code=1)
        self.settings("update-check = maybe\n")
        self.assertIn("update-check must be on or off", self.run_ez("check").stdout + self.run_ez("check").stderr)

    def serve(self, until=lambda: False, seconds=3, **env):
        """Run the installed service until something is true, or for some seconds."""
        service = subprocess.Popen([str(self.installed), "service"], env=dict(self.env, **env), stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        end = time.time() + seconds
        while time.time() < end and not until():
            time.sleep(0.1)
        time.sleep(0.3)
        service.terminate()
        self.assertEqual(service.wait(30), 0)

    def test_the_service_tells_once_about_each_version(self):
        self.program("notify-send", '#!/bin/sh\necho "$*" >>"$HOME/told"\n')
        self.sync()
        self.publish("99.0.0")
        self.settings("update-check = off\n")
        self.serve()
        self.assertFalse((self.state / "update.json").exists())
        self.settings("")
        self.serve(lambda: self.read("told"), 20)
        self.assertEqual(self.read("told").count("ezproton 99.0.0 is available"), 1)
        self.assertIn("ezproton 99.0.0 is available", self.ok("status").stdout)
        self.assertEqual(self.installed_version(), self.version)   # it only tells
        # Not asked again on the same day, and not told again on the next.
        self.publish("99.0.0", "100.0.0")
        self.serve()
        self.assertNotIn("100.0.0", self.read("told"))
        self.publish("99.0.0")
        self.serve(EZPROTON_CLOCK="90000")
        self.assertEqual(self.read("told").count("\n"), 1)
        self.publish("99.0.0", "100.0.0")
        self.serve(lambda: "100.0.0" in self.read("told"), 20, EZPROTON_CLOCK="180000")
        self.assertIn("100.0.0", self.read("told"))

    def test_a_clone_doesnt_ask_github(self):
        self.sync()
        self.publish("99.0.0")
        self.installed = EZPROTON
        self.serve()
        self.assertFalse((self.state / "update.json").exists())


class UninstallTests(InstallTestCase):
    """ezproton uninstall, as it was installed."""

    def setUp(self):
        super().setUp()
        self.mkfile("School/a", "AAA")
        self.mkfile("School/Old/b", "BBB")
        self.sync("~/School : /my-files/School")
        self.ok("sync")
        self.install("--user")
        self.installed = self.bin / "ezproton"

    def uninstall(self, *args, code=0):
        result = subprocess.run([str(self.installed), "uninstall", *args], env=self.env, cwd=self.home, input="",
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_it_asks_and_keeps_files_settings_and_records(self):
        self.assertIn("needs confirmation", self.uninstall(code=1))
        for answer in ("", "n"):
            self.assertIn("Nothing was changed", self.run_tty("uninstall", program=(str(self.installed),), answers=[answer])[1])
        self.assertTrue(self.installed.exists() and self.unit.exists())
        self.assertNotIn("disable", self.read("systemctl-calls"))
        (self.home / "ran").unlink()
        code, out = self.run_tty("uninstall", program=(str(self.installed),), answers=["y"])
        self.assertEqual(code, 0, out)
        self.assertNotIn("offloaded", out)
        self.assertEqual((os.listdir(self.bin), self.unit.exists()), ([], False))
        self.assertFalse((self.home / ".local/share/ezproton").exists())
        self.assertIn("--user disable --now ezproton.service", self.read("systemctl-calls"))
        self.assertEqual(self.read("ran"), "logout\n")
        self.assertEqual((self.read("School/a"), self.drive_read("/my-files/School/a")), ("AAA", "AAA"))
        self.assertTrue((self.config / "sync").exists() and list(self.state.glob("*.json")))

    def test_purge(self):
        self.assertIn("also removes your settings and records", self.uninstall("--purge", "--yes"))
        self.assertFalse(self.config.exists() or self.state.exists())
        self.assertEqual((self.read("School/a"), self.drive_read("/my-files/School/a")), ("AAA", "AAA"))

    def test_it_warns_about_offloaded_files(self):
        self.ok("offload", "--now", "School/Old")
        self.assertFalse((self.home / "School/Old/b").exists())
        code, out = self.run_tty("uninstall", program=(str(self.installed),), answers=["n"])
        self.assertIn("1 file (3 B) is offloaded, so only on Drive", " ".join(out.split()))
        self.assertIn("ezproton restore", out)
        self.uninstall("--yes")
        self.assertTrue((self.home / "School/Old/b.offloaded").exists())
        self.assertEqual(self.drive_read("/my-files/School/Old/b"), "BBB")

    def test_it_warns_about_files_that_arent_on_drive_yet(self):
        self.assertNotIn("to be synced", self.run_tty("uninstall", program=(str(self.installed),), answers=["n"])[1])
        self.mkfile("School/new", "NEW")
        self.assertIn("1 file (3 B) still has to be synced", self.uninstall("--yes"))
        self.assertEqual(self.read("School/new"), "NEW")

    def test_integrations_and_symlinks_go_too(self):
        self.program("folio", "#!/bin/sh\n")
        self.mkfile("CEGEP/c", "CCC")
        self.sync("~/School : /my-files/School", "~/CEGEP : /my-files/School/CEGEP")
        self.ok("sync")
        link = self.home / "School/CEGEP"
        own = self.home / "School/own"
        own.symlink_to(self.home / "CEGEP")
        subprocess.run([str(self.installed), "integrations", "install", "folio"], env=self.env, check=True, capture_output=True)
        plugin = self.home / ".local/share/folio/plugins/proton-drive"
        self.assertTrue(link.is_symlink() and plugin.exists())
        self.uninstall("--yes")
        self.assertFalse(link.is_symlink() or plugin.exists())
        self.assertTrue(own.is_symlink())
        self.assertEqual(self.read("CEGEP/c"), "CCC")

    def test_a_service_that_stays_on(self):
        with open(self.state / "service.lock", "w") as lock:   # systemctl is only a stand-in here
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("still running", self.uninstall("--yes", code=1))
        self.assertTrue(self.installed.exists() and self.unit.exists())

    def test_it_waits_for_a_sync(self):
        with open(self.state / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            uninstalling = subprocess.Popen([str(self.installed), "uninstall", "--yes"], env=self.env, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT, text=True)
            time.sleep(2)
            self.assertIsNone(uninstalling.poll())
            self.assertTrue(self.installed.exists())
        out, _ = uninstalling.communicate(timeout=60)
        self.assertEqual((uninstalling.returncode, self.installed.exists()), (0, False), out)

    def test_other_ways_to_install(self):
        self.assertIn("./install.sh --uninstall", self.ok("uninstall", "--yes").stdout)
        (self.home / ".local/share/ezproton/installed-in").unlink()
        self.assertIn("as a package", self.uninstall("--yes"))
        self.assertTrue(self.installed.exists())

    def test_with_the_installer(self):
        self.assertIn("only for --uninstall", self.install("--user", "--purge", code=1))
        self.assertIn("needs confirmation", self.install("--user", "--uninstall", code=1))
        # Also a version that can't do it itself, and without a clone.
        self.installed.write_text("#!/bin/sh\nexit 1\n")
        self.install("--user", "--uninstall", "--purge", "--yes", piped=True)
        self.assertEqual((os.listdir(self.bin), self.unit.exists(), self.config.exists()), ([], False, False))


# --------------------------------------------------------------------------------------------
# Items Drive refuses to trash or restore (issue #26)
# --------------------------------------------------------------------------------------------


class RefusalTests(EzTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        for name in "abc":
            self.mkfile(f"Music/{name}.mp3", name)
        self.ok("sync")

    def test_what_drive_refuses_to_trash_isnt_counted_as_trashed(self):
        for name in "abc":
            (self.home / f"Music/{name}.mp3").unlink()
        result = self.run_ez("sync", env={"FAKE_REFUSES": "b.mp3"})
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("b.mp3", result.stdout + result.stderr)
        self.assertEqual(sorted(self.drive_trash_names()), ["a.mp3", "c.mp3"])
        self.ok("sync")   # it's trashed then, not downloaded as if it were new
        self.assertEqual(sorted(self.drive_trash_names()), ["a.mp3", "b.mp3", "c.mp3"])
        self.assertIsNone(self.read("Music/b.mp3"))

    def test_undo_says_what_wasnt_restored(self):
        (self.home / "Music/a.mp3").unlink()
        self.ok("sync")
        self.drive_put("/my-files/Music/a.mp3", "in its place")
        result = self.run_ez("undo", "--yes")
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("already exists", result.stdout + result.stderr)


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
        self.settings("delete-limit = 5\n")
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
        result = self.run_ez("sync", env={"FAKE_LIST_FAIL_AFTER": "0"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("sync.log", result.stderr)
        self.assertIn("Internal server error", (self.state / "sync.log").read_text())

    def test_the_real_message_is_quoted(self):
        result = self.run_ez("sync", env={"FAKE_FLAKY": "1000", "EZPROTON_RETRY_DELAY": "0.01"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("socket connection was closed unexpectedly", result.stderr)
        self.assertIn("ECONNRESET", result.stderr)

    def test_an_unfamiliar_listing_error_is_retried(self):
        self.ok("sync", env={"FAKE_FLAKY": "2", "EZPROTON_RETRY_DELAY": "0.01"})
        self.assertEqual(self.read("Music/album/song.mp3"), "S")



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
        out = self.ok("last").stdout.lower()
        self.assertIn("partial", out)
        self.assertNotIn("running", out)

    def test_an_unexpected_error_is_a_short_message_and_a_recorded_failure(self):
        # After the 3 listings of planning, Drive listings come back malformed, so the run fails
        # in a way ezproton can't plan for, partway through.
        (self.home / "Music/locked").chmod(0o755)
        result = self.run_ez("sync", env={"FAKE_MALFORMED_AFTER": "3"})
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("sync.log", result.stderr)
        self.assertNotIn("running", self.ok("last").stdout.lower())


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
        path = self.drive_root / "downloading.peak"
        return int(path.read_text()) if path.exists() else 0

    def test_several_folders_download_at_once(self):
        self.ok("sync", env={"FAKE_DOWNLOAD_DELAY": "0.5"})
        self.assertGreaterEqual(self.peak(), 3)
        for n in range(8):
            self.assertEqual(self.read(f"Music/album{n}/song.mp3"), f"s{n}")

    def test_a_stalled_download_is_stopped_and_retried(self):
        started = time.time()
        self.ok("sync", env={"FAKE_DOWNLOAD_HANG": "2", "EZPROTON_STALL_TIMEOUT": "1"})
        self.assertLess(time.time() - started, 30)
        for n in range(8):
            self.assertEqual(self.read(f"Music/album{n}/other.mp3"), f"o{n}")

    def test_a_download_that_keeps_stalling_is_reported(self):
        result = self.run_ez("sync", env={"FAKE_DOWNLOAD_HANG": "1000", "EZPROTON_STALL_TIMEOUT": "1"})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("stalled", result.stdout)

    def test_progress_moves_while_a_big_file_arrives(self):
        self.drive_put("/my-files/Music/big/film.mkv", "x" * (2 * 1024 * 1024))
        code, out = self.run_tty("sync", env={"COLUMNS": "140", "FAKE_CHUNK_DELAY": "0.6"})
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"Downloading.*\b(0\.[5-9]|1\.[0-9]) MiB / 2\.0 MiB")


class BadListingTests(EzTestCase):
    """A listing that's wrong must not stop a run for nothing, and never delete anything."""

    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a/one", "1")
        self.mkfile("Music/b", "2")
        self.ok("sync")

    def test_something_left_out_of_a_listing_is_not_trashed_here(self):
        for name in ("a", "b"):
            result = self.run_ez("sync", env={"FAKE_LIST_OMITS": name})
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("still on Drive", result.stdout)
            self.assertEqual((self.read("Music/a/one"), self.read("Music/b")), ("1", "2"))
        self.ok("sync")
        self.assertEqual((self.read("Music/a/one"), self.read("Music/b")), ("1", "2"))


class UndecryptableNameTests(EzTestCase):
    """Drive lists items whose names can't be decrypted, but doesn't find them by name. They're still there."""

    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a/one", "1")
        self.mkfile("Music/a/two", "2")
        self.mkfile("Music/b", "3")
        self.ok("sync")

    def files(self):
        return {str(path.relative_to(self.home / "Music")): path.read_text()
                for path in (self.home / "Music").rglob("*") if path.is_file()}

    def partial(self, secret, *args):
        result = self.run_ez("sync", *args, env={"FAKE_SECRET": secret})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        return result

    def test_nothing_is_trashed(self):
        before = self.files()
        for secret in ("b", "one", "a", "*[!c]"):
            for _ in range(2):
                self.partial(secret)
                self.assertEqual(self.files(), before, secret)
        self.assertEqual((self.desktop_trash(), self.drive_trash_names()), ({}, []))
        self.assertIn("nothing to do", self.ok("sync").stdout)

    def test_it_says_which(self):
        result = self.partial("a")
        self.assertIn("~/Music/a", result.stdout)
        self.assertNotIn("~/Music/a/one", result.stdout)
        self.assertIn("can't be decrypted", result.stdout)
        self.assertIn("can't be decrypted", self.run_ez("preview", env={"FAKE_SECRET": "a"}).stdout)

    def test_the_rest_is_synced(self):
        with self.drive() as d:
            d.trash(d.resolve_live("/my-files/Music/a/two"))
        self.mkfile("Music/c", "4")
        self.partial("one")
        self.assertEqual(self.files(), {"a/one": "1", "b": "3", "c": "4"})
        self.assertEqual(self.drive_read("/my-files/Music/c"), "4")

    def test_an_edit_waits_until_the_name_is_readable(self):
        self.mkfile("Music/a/one", "edited")
        self.partial("a")
        self.assertEqual(self.drive_read("/my-files/Music/a/one"), "1")
        self.ok("sync")
        self.assertEqual(self.drive_read("/my-files/Music/a/one"), "edited")

    def test_a_deletion_here_waits_too(self):
        (self.home / "Music/b").unlink()
        shutil.rmtree(self.home / "Music/a")
        self.partial("[bo]*")
        self.assertTrue(self.drive_exists("/my-files/Music/a/one"))
        self.assertTrue(self.drive_exists("/my-files/Music/b"))
        self.ok("sync")
        self.assertEqual(self.files(), {})
        self.assertFalse(self.drive_exists("/my-files/Music/b"))

    def test_records_without_an_id(self):
        record = next((self.state / "sync").glob("*/state.json"), None) or next((self.state / "sync").glob("*.json"))
        self.assertIn('"uid"', record.read_text())
        record.write_text(re.sub(r'"uid": "[^"]*"', '"uid": ""', record.read_text()))
        before = self.files()
        self.partial("b")
        self.assertEqual(self.files(), before)

    def test_one_that_was_also_moved(self):
        with self.drive() as d:
            d.resolve_live("/my-files/Music/b")["parent"] = d.resolve_live("/my-files/Music/a")["uid"]
        before = self.files()
        self.partial("b")
        self.assertEqual(self.files(), before)

    def test_one_that_becomes_unreadable_after_the_listing(self):
        """Left out of the listing, and then not found by name: only its ID shows that it's there."""
        before = self.files()
        result = self.run_ez("sync", env={"FAKE_LIST_OMITS": "b", "FAKE_SECRET": "b"})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.files(), before)

    def test_the_folder_of_the_pair(self):
        config = (self.config / "sync").read_text()
        before = self.files()
        for secret in ("Music", "*"):
            result = self.run_ez("sync", env={"FAKE_SECRET": secret})
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("can't be decrypted", result.stderr)
            self.assertEqual((self.config / "sync").read_text(), config)
            self.assertEqual(self.files(), before)
        result = self.run_ez("check", env={"FAKE_SECRET": "Music"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("can't be decrypted", result.stdout)
        self.assertIn("nothing to do", self.ok("sync").stdout)

    def test_a_folder_around_the_pair(self):
        self.sync("~/Music : /my-files/Around/Music")
        self.ok("sync")
        config = (self.config / "sync").read_text()
        result = self.run_ez("sync", env={"FAKE_SECRET": "Around"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual((self.config / "sync").read_text(), config)

    def test_a_single_file(self):
        self.mkfile("note", "mine")
        self.sync("~/note : /my-files/note")
        self.ok("sync")
        self.mkfile("note", "edited")
        result = self.run_ez("sync", env={"FAKE_SECRET": "note"})
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual((self.read("note"), self.drive_read("/my-files/note")), ("edited", "mine"))

    def test_an_offloaded_file_keeps_its_placeholder(self):
        self.ok("offload", "~/Music/a", "--now")
        self.ok("sync")
        self.assertTrue((self.home / "Music/a/one.offloaded").exists())
        for secret in ("one", "a"):
            self.run_ez("sync", "--full", env={"FAKE_SECRET": secret})
            self.assertTrue((self.home / "Music/a/one.offloaded").exists(), secret)
        self.ok("sync", "--full")
        self.assertTrue((self.home / "Music/a/one.offloaded").exists())

    def test_a_new_folder_with_one_inside(self):
        for name in ("readable", "secret"):
            self.drive_put(f"/my-files/Music/new/{name}", "5")
        self.partial("secret")
        self.assertEqual(self.files(), {"a/one": "1", "a/two": "2", "b": "3", "new/readable": "5"})
        self.ok("sync")
        self.assertEqual(self.read("Music/new/secret"), "5")

    def test_only_its_own_pair_mentions_it(self):
        self.sync("~/Music : /my-files/Music", "~/Other : /my-files/Other")
        self.mkfile("Other/b", "5")
        self.ok("sync")
        self.drive_put("/my-files/Music/new", "6")
        out = self.partial("new").stdout
        self.assertEqual(out.count("(unknown name)"), 1, out)
        self.assertRegex(out, "~/Other: success")

    def test_a_name_that_the_sdk_finds_too_long(self):
        """It comes as an error as well, but the name is known."""
        self.drive_put("/my-files/Music/" + "x" * 300, "5")
        self.assertIn("300 bytes", self.partial("").stdout)

    def test_one_that_was_never_here(self):
        """There's nothing to lose, so the service doesn't keep warning about it."""
        self.drive_put("/my-files/Music/new", "5")
        self.partial("new")
        result = self.run_ez("sync", env={"FAKE_SECRET": "new", "EZPROTON_SERVICE": "1"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.ok("sync")
        self.assertEqual(self.read("Music/new"), "5")


class FollowTests(EzTestCase):
    """Any run can be followed from outside, also while one big upload is under way."""

    def progress(self):
        try:
            return json.loads((self.state / "progress.json").read_text())
        except FileNotFoundError:
            return {}

    def follow(self, what):
        env = dict(self.env, FAKE_UPLOAD_WAIT="4")
        process = subprocess.Popen([str(EZPROTON), what], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        seen, status = [], None
        while process.poll() is None:
            now = self.progress()
            if now.get("step") == "Uploading" and now not in seen:
                seen.append(now)
                if now["fraction"] and status is None:
                    status = json.loads(self.ok("status", "--json").stdout)["service"]
            time.sleep(0.05)
        self.assertEqual(process.returncode, 0, process.communicate()[0])
        process.stdout.close()
        shares = [p["fraction"] for p in seen]
        self.assertGreater(len(set(shares)), 2, seen)
        self.assertEqual(shares, sorted(shares))
        self.assertTrue(all(s <= 1 for s in shares))
        self.assertEqual(seen[0]["path"], str(self.home / "Music"))
        self.assertEqual((status["running"], status["progress"]["step"]), (False, "Uploading"))
        self.assertEqual(self.progress(), {})
        self.assertIsNone(json.loads(self.ok("status", "--json").stdout)["service"]["progress"])

    def test_a_sync_can_be_followed(self):
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/film", "x" * 20000)
        self.follow("sync")
        self.assertEqual(self.drive_read("/my-files/Music/film"), "x" * 20000)

    def test_a_killed_run_is_not_shown_as_running(self):
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a", "A")
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "progress.json").write_text('{"step": "Uploading", "detail": "x", "fraction": 0.5}')
        self.assertIsNone(json.loads(self.ok("status", "--json").stdout)["service"]["progress"])


class TimeLeftTests(unittest.TestCase):
    """Time left weighs files and bytes together."""

    def phase_detail(self, done, total, done_bytes, total_bytes, elapsed):
        module = load_ezproton()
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


class OddNameTests(EzTestCase):
    """Names with characters that mean something to a shell, or on other systems."""

    NAMES = ("a[1].txt", "a1.txt", "b{c,d}.txt", "bc.txt", "s*r.txt", "star.txt", "q?.txt", "qq.txt", "back\\s.txt",
             "!bang", "(p|q)", "@(a)", "-dash", "[", "]", "**", "é[ö]", "a^b[^c]")

    def check(self, folder):
        for name in self.NAMES:
            self.mkfile(f"{folder}/{name}", f"1 {name}")
        self.ok("sync")
        for name in self.NAMES:
            self.mkfile(f"{folder}/{name}", f"second {name}")
        self.mkfile(f"{folder}/new [x]/in [y]", "I")
        self.ok("sync")
        base = folder.replace("Music", "/my-files/Music", 1)
        for name in self.NAMES:
            self.assertEqual(self.drive_read(f"{base}/{name}"), f"second {name}", name)
        self.assertEqual(self.drive_read(f"{base}/new [x]/in [y]"), "I")

    def test_names_and_folders_with_special_characters_are_uploaded(self):
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/[ABC-123] it's {a,b}/first", "F")
        self.ok("sync")
        self.check("Music/[ABC-123] it's {a,b}")

    def test_editing_one_file_never_uploads_another(self):
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/q?", "1")
        self.mkfile("Music/qq", "1")
        self.ok("sync")
        self.mkfile("Music/q?", "22")
        self.ok("sync")
        self.assertEqual(self.drive_revisions("/my-files/Music/qq"), 1)
        self.assertEqual(self.drive_read("/my-files/Music/q?"), "22")

    def test_such_names_on_drive_arrive_unchanged(self):
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/first", "F")
        self.ok("sync")
        files = {f"{folder}{name}": f"{folder}{name}" for folder in ("", "new/", "new/w: x?/", "new/w: x?/plain/")
                 for name in ("a:b.txt", "a?b.txt", "a_b.txt", "back\\s", "tab\tbed", 'say "hi" <*|>')}
        for rel, content in files.items():
            self.drive_put(f"/my-files/Music/{rel}", content)
        self.ok("sync")
        here = {str(p.relative_to(self.home / "Music")): p.read_text()
                for p in (self.home / "Music").rglob("*") if p.is_file()}
        self.assertEqual(here, {"first": "F", **files})
        self.assertIn("nothing to do", self.ok("preview").stdout)

    def test_a_pair_with_brackets_in_its_name(self):
        self.sync("~/Docs [2026] : /my-files/Docs [2026]")
        self.mkfile("Docs [2026]/a[1]", "A")
        self.ok("sync")
        self.mkfile("Docs [2026]/a[1]", "BB")
        self.ok("sync")
        self.assertEqual(self.drive_read("/my-files/Docs [2026]/a[1]"), "BB")


class UploadCheckTests(EzTestCase):
    def test_an_edit_whose_upload_failed_is_uploaded_next_time(self):
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a.txt", "v1")
        self.ok("sync")
        self.mkfile("Music/a.txt", "version two")
        self.assertEqual(self.run_ez("sync", env={"FAKE_FAIL": "a.txt"}).returncode, 2)
        self.ok("sync")
        self.assertEqual(self.drive_read("/my-files/Music/a.txt"), "version two")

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
        self.sync("~/Documents : /my-files/Documents")
        for n in range(20):
            self.mkfile(f"Documents/f{n:02}.bad", "x")
        self.mkfile("Documents/good.txt", "g")
        result = self.run_ez("sync", env={"FAKE_FAIL": "*.bad"})
        self.assertEqual(result.returncode, 2)
        self.assertLess(len(result.stdout.splitlines()), 12, result.stdout)
        self.assertRegex(result.stdout, r"20 files .*upload failed")
        self.assertIn("ezproton last", result.stdout)
        out = self.ok("last").stdout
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
        self.settings("delete-limit = 2\n")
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

    def test_moved_and_renamed_with_both_names_taken_in_between(self):
        """The old name is taken in the new folder, and the new name in the old folder."""
        for name in ("a/one", "a/two", "b/one"):
            self.mkfile(f"Music/{name}", name)
        self.ok("sync")
        self.clear_calls()
        os.rename(self.home / "Music/a/one", self.home / "Music/b/two")
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual((self.drive_names("/my-files/Music/a"), self.drive_names("/my-files/Music/b")),
                         (["two"], ["one", "two"]))
        self.assertEqual(self.drive_read("/my-files/Music/b/two"), "a/one")

    def test_failed_move_is_left_for_the_next_run(self):
        self.mkfile("Music/old/1.mp3", "1")
        self.mkfile("Music/old/2.mp3", "2")
        self.ok("sync")
        os.rename(self.home / "Music/old", self.home / "Music/new")
        self.mkfile("Music/new/3.mp3", "3")
        self.clear_calls()
        result = self.run_ez("sync", env={"FAKE_MOVE_FAIL": "1"})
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
        result = self.run_ez("sync", env={"FAKE_HOOK": signal_on("rename", "TERM")})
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
        out = self.ok("preview").stdout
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
        self.ok("undo", "--yes")
        # The run's own moves are reversed; the ones made by hand stay.
        self.assertEqual(self.local_names("Music"), ["a2.mp3", "dir"])
        self.assertEqual(self.drive_names(self.remote), ["a.mp3", "dir2"])
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.local_names("Music"), ["a2.mp3", "dir2"])
        self.assertEqual(self.drive_names(self.remote), ["a2.mp3", "dir2"])


# --------------------------------------------------------------------------------------------
# Rules, offloading and the service
# --------------------------------------------------------------------------------------------


DAY = 86400


class UndoLaterTests(MoveTestCase):
    """Undo when things changed since the sync: those are left alone and reported."""

    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        self.remote = "/my-files/Music"
        self.mkfile("Music/keep", "K")
        self.ok("sync")

    def undo(self, left="", **env):
        """Undo. `left`: what it must say it left to you ("": nothing)."""
        result = self.run_ez("undo", "--yes", env=env)
        self.assertEqual(result.returncode, 2 if left else 0, result.stdout + result.stderr)
        self.assertIn(left, result.stdout)
        self.assertEqual(self.read("Music/keep"), "K")
        return result.stdout

    def test_an_upload_that_changed_on_drive(self):
        self.mkfile("Music/a", "A")
        self.ok("sync")
        self.drive_put(f"{self.remote}/a", "newer")
        self.undo("/my-files/Music/a on Drive changed since the run")
        self.assertEqual(self.drive_read(f"{self.remote}/a"), "newer")

    def test_an_upload_that_is_gone_from_drive(self):
        self.mkfile("Music/a", "A")
        self.ok("sync")
        self.drive_trash(f"{self.remote}/a")
        self.undo()

    def test_an_upload_that_drive_wont_trash(self):
        self.mkfile("Music/a", "A")
        self.ok("sync")
        self.undo("/my-files/Music/a on Drive couldn't be moved to the trash", FAKE_REFUSES="a")

    def test_folders_made_by_the_sync(self):
        """They go again if they're empty by then."""
        for name in ("here", "used"):
            (self.home / "Music" / name).mkdir()
            os.symlink("nowhere", self.home / "Music" / name / "link")   # so it's made on its own, not uploaded whole
        self.ok("sync")
        self.drive_put(f"{self.remote}/used/new", "N")
        self.undo()
        self.assertEqual(self.drive_names(self.remote), ["keep", "used"])

    def test_something_trashed_that_is_no_longer_in_drives_trash(self):
        for restored in (True, False):
            with self.subTest(restored=restored):
                self.mkfile("Music/a", "A")
                self.ok("sync")
                (self.home / "Music/a").unlink()
                self.ok("sync")
                with self.drive() as d:
                    node = next(n for n in d.trashed_top() if n["name"] == "a")
                    if restored:
                        node.update(trashed=None, trash_seq=None)
                    else:
                        del d.db["nodes"][node["uid"]]
                self.undo("" if restored else "/my-files/Music/a: no longer in Drive's trash")

    def test_a_downloaded_folder(self):
        for change, left in ((lambda: None, ""), (lambda: shutil.rmtree(self.home / "Music/new"), ""),
                             (lambda: self.mkfile("Music/new/b", "edited", time.time() + 5), "~/Music/new has files changed")):
            with self.subTest(left=left):
                self.drive_put(f"{self.remote}/new/b", "B")
                self.ok("sync")
                change()
                self.undo(left)
                self.assertEqual(self.read("Music/new/b"), "edited" if left else None)

    def test_a_downloaded_file_that_is_gone(self):
        self.drive_put(f"{self.remote}/new", "N")
        self.ok("sync")
        (self.home / "Music/new").unlink()
        self.undo()

    def replaced(self):
        self.mkfile("Music/a", "old")
        self.ok("sync")
        self.drive_put(f"{self.remote}/a", "new")
        self.ok("sync")

    def test_a_replaced_file_that_changed(self):
        self.replaced()
        self.mkfile("Music/a", "edited", time.time() + 5)
        self.undo("~/Music/a changed since the run")
        self.assertEqual(self.read("Music/a"), "edited")

    def test_a_replaced_file_whose_old_copy_is_gone(self):
        self.replaced()
        shutil.rmtree(self.trash)
        self.undo("~/Music/a: the old copy is no longer in the desktop trash")
        self.assertEqual(self.read("Music/a"), "new")

    def test_a_replaced_file_that_was_deleted(self):
        self.replaced()
        (self.home / "Music/a").unlink()
        self.undo()
        self.assertEqual(self.read("Music/a"), "old")

    def trashed_here(self):
        self.mkfile("Music/a", "A")
        self.ok("sync")
        self.drive_trash(f"{self.remote}/a")
        self.ok("sync")
        self.assertIsNone(self.read("Music/a"))

    def test_a_trashed_file_that_is_gone_from_the_trash(self):
        self.trashed_here()
        shutil.rmtree(self.trash)
        self.undo("~/Music/a is no longer in the desktop trash")

    def test_a_trashed_file_that_exists_again(self):
        self.trashed_here()
        self.mkfile("Music/a", "again")
        self.undo("~/Music/a exists again")
        self.assertEqual((self.read("Music/a"), list(self.desktop_trash())), ("again", ["a"]))

    def moved_here(self):
        """Moved on Drive, so the sync moved it here, into a new folder."""
        self.mkfile("Music/a/song", "S")
        self.ok("sync")
        self.drive_move(f"{self.remote}/a/song", f"{self.remote}/b")
        self.ok("sync")
        self.assertEqual(self.read("Music/b/song"), "S")

    def test_a_move_here(self):
        self.moved_here()
        (self.home / "Music/a").rmdir()
        self.undo()
        self.assertEqual((self.read("Music/a/song"), self.local_names("Music")), ("S", ["a", "keep"]))

    def test_a_move_here_to_a_place_that_is_taken_again(self):
        self.moved_here()
        self.mkfile("Music/a/song", "another")
        self.undo("~/Music/a/song exists again, so ~/Music/b/song stays where it is")
        self.assertEqual((self.read("Music/a/song"), self.read("Music/b/song")), ("another", "S"))

    def test_a_move_here_of_something_that_is_gone(self):
        self.moved_here()
        (self.home / "Music/b/song").unlink()
        self.undo("~/Music/b/song is no longer there, so it wasn't moved back")

    def moved_on_drive(self):
        self.mkfile("Music/a/song", "S")
        self.mkfile("Music/b/other", "O")
        self.ok("sync")
        os.rename(self.home / "Music/a/song", self.home / "Music/b/tune")
        self.ok("sync")
        self.assertEqual(self.drive_names(f"{self.remote}/b"), ["other", "tune"])

    def test_a_move_on_drive_that_cant_be_reversed(self):
        for fails, left in (("move", "on Drive couldn't be moved back: "), ("rename", "couldn't get its old name song back: ")):
            with self.subTest(fails=fails):
                self.moved_on_drive()
                self.undo(left, FAKE_MOVE_FAIL=fails)
                self.assertEqual(self.read("Music/b/tune"), "S")
            self.tearDown()
            self.setUp()

    def test_a_move_on_drive_of_something_that_is_gone(self):
        self.moved_on_drive()
        self.drive_trash(f"{self.remote}/b/tune")
        self.undo("on Drive is gone, so it wasn't moved back")

    def test_a_conflict_whose_name_is_taken(self):
        self.mkfile("Music/a", "v1")
        self.ok("sync")
        self.mkfile("Music/a", "mine", time.time() + 5)
        self.drive_put(f"{self.remote}/a", "theirs")
        self.ok("sync")
        self.mkfile("Music/a", "edited", time.time() + 10)
        self.assertIn("keeps its conflict name", self.undo("~/Music/a exists, so "))
        copy = next(p for p in (self.home / "Music").iterdir() if "conflict" in p.name)
        self.assertEqual((self.read("Music/a"), copy.read_text()), ("edited", "mine"))

    def test_an_error_doesnt_keep_the_rest_from_being_undone(self):
        self.mkfile("Music/b", "B")
        self.drive_put(f"{self.remote}/a", "A")
        self.ok("sync")
        self.trash.parent.mkdir(parents=True, exist_ok=True)
        self.trash.write_text("not a folder")
        self.undo("Music/a: ")
        self.assertEqual(self.read("Music/a"), "A")
        self.assertFalse(self.drive_exists(f"{self.remote}/b"))


class MeanwhileTestCase(MoveTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        self.remote = "/my-files/Music"
        for name in ("a", "b/c"):
            self.mkfile(f"Music/{name}", name)
        self.ok("sync")

    def here(self):
        root = self.home / "Music"
        return {str(p.relative_to(root)): p.read_text() for p in root.rglob("*") if p.is_file()}

    def there(self):
        with self.drive() as d:
            return {d.path_of(n)[len(self.remote) + 1:]: d.content(n).decode()
                    for n in d.descendants(d.resolve_live(self.remote)) if d.is_live(n) and n["type"] == "file"}


class MeanwhileTests(MeanwhileTestCase):
    """Things that change here after a sync looked at them, and before it gets to them."""

    CHANGED = "changed during the run; left for next time"

    def sync_while(self, change, *said, when="create"):
        """Sync, with a shell command run as soon as Drive is asked for `when`. Returns the files here
        afterwards. Then it syncs again, which has to settle everything."""
        if when == "create":   # this folder is made first
            (self.home / "Music/first").mkdir()
            os.symlink("nowhere", self.home / "Music/first/link")
        result = self.run_ez("sync", env={
            "FAKE_HOOK": f'cd "{self.home}/Music"; case " $* " in *" {when} "*) {change};; esac'})
        self.assertEqual(result.returncode, 2 if said else 0, result.stdout + result.stderr)
        for text in said:
            self.assertIn(text, result.stdout)
        between = self.here()
        self.ok("sync")
        self.assertIn("nothing to do", self.ok("preview").stdout)
        self.assertEqual(self.here(), self.there())
        return between

    def test_an_edited_file(self):
        self.mkfile("Music/a", "edited", time.time() + 5)
        self.sync_while("echo again > a", self.CHANGED)
        self.assertEqual(self.there()["a"], "again\n")

    def test_a_new_file_that_goes_again(self):
        self.mkfile("Music/new", "N")
        self.sync_while("rm new", self.CHANGED)
        self.assertNotIn("new", self.there())

    def test_a_file_in_a_new_folder_that_goes_again(self):
        self.mkfile("Music/new/stays", "S")
        self.mkfile("Music/new/goes", "G")
        self.mkfile("Music/other", "O")
        self.sync_while("rm new/goes", self.CHANGED)
        self.assertEqual(self.there(), {"a": "a", "b/c": "b/c", "new/stays": "S", "other": "O"})

    def test_a_conflict(self):
        self.mkfile("Music/a", "mine", time.time() + 5)
        self.drive_put(f"{self.remote}/a", "theirs")
        self.assertEqual(self.sync_while("echo again > a", self.CHANGED)["a"], "again\n")
        self.assertEqual(sorted(self.here().values()), ["again\n", "b/c", "theirs"])

    def test_a_file_that_would_be_replaced(self):
        self.drive_put(f"{self.remote}/a", "theirs")
        self.assertEqual(self.sync_while("echo mine > a", self.CHANGED)["a"], "mine\n")
        self.assertEqual(sorted(self.here().values()), ["b/c", "mine\n", "theirs"])

    def test_a_file_that_would_be_trashed(self):
        self.drive_trash(f"{self.remote}/a")
        self.assertEqual(self.sync_while("echo mine > a", self.CHANGED)["a"], "mine\n")
        self.assertEqual(self.there()["a"], "mine\n")

    def test_a_folder_that_would_be_downloaded(self):
        self.drive_put(f"{self.remote}/new/x", "X")
        self.sync_while("mkdir new; echo mine > new/y", "~/Music/new", "appeared during the run")
        self.assertEqual(self.here(), {"a": "a", "b/c": "b/c", "new/x": "X", "new/y": "mine\n"})

    def test_a_desktop_trash_that_cant_be_used(self):
        self.trash.parent.mkdir(parents=True, exist_ok=True)
        self.trash.write_text("not a folder")
        self.drive_trash(f"{self.remote}/a")
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("couldn't be moved to the trash", result.stdout)
        self.assertEqual(self.read("Music/a"), "a")

    def move_while(self, change, why):
        """`a` was moved on Drive, and something happens just before it's moved here: while Drive
        makes another move, which comes first."""
        self.drive_move(f"{self.remote}/a", f"{self.remote}/b/d")
        os.rename(self.home / "Music/b/c", self.home / "Music/b/renamed")
        self.sync_while(change, f"not moved on this computer: {why}", when="rename")
        self.assertEqual(self.there()["b/renamed"], "b/c")

    def test_a_move_of_something_that_is_gone(self):
        self.move_while("rm a", "~/Music/a is no longer there")

    def test_a_move_to_a_place_that_is_taken(self):
        self.move_while("mkdir -p b/d; echo mine > b/d/a", "something is already there")
        self.assertEqual(sorted(self.here().values()), ["a", "b/c", "mine\n"])

    def test_a_move_that_gets_halfway_on_drive(self):
        for taken in (False, True):   # the old name, in the new folder: see drive_one
            with self.subTest(taken=taken):
                self.mkfile(f"Music/b/{'a' if taken else 'x'}", "another")
                self.ok("sync")
                os.rename(self.home / "Music/a", self.home / "Music/b/new name")
                for fails in ("move", "rename"):
                    result = self.run_ez("sync", env={"FAKE_MOVE_FAIL": fails})
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("not moved on Drive: simulated", result.stdout)
                    self.assertEqual(self.there()["a"], "a")
                self.ok("sync")
                self.assertEqual(self.there(), self.here())
                self.assertEqual(self.there()["b/new name"], "a")
            self.tearDown()
            self.setUp()

    def test_a_move_inside_one_that_failed(self):
        self.mkfile("Music/b/sub/x", "X")
        self.ok("sync")
        os.rename(self.home / "Music/b", self.home / "Music/B")
        os.rename(self.home / "Music/B/sub/x", self.home / "Music/B/sub/y")
        self.assertIn("a move it depends on failed", self.run_ez("sync", env={"FAKE_MOVE_FAIL": "1"}).stdout)
        self.ok("sync")
        self.assertEqual(self.there(), {"a": "a", "B/c": "b/c", "B/sub/y": "X"})


class ConfusingTests(MeanwhileTestCase):
    """Moves that look like something else, files that can't be read, and Drive names Linux can't have."""

    def settled(self, *contents):
        self.ok("sync")
        self.assertIn("nothing to do", self.ok("preview").stdout)
        self.assertEqual(self.here(), self.there())
        self.assertEqual(sorted(self.here().values()), sorted(contents))

    def test_a_file_moved_over_another(self):
        os.replace(self.home / "Music/a", self.home / "Music/b/c")
        self.settled("a")

    def test_a_file_moved_and_touched(self):
        os.rename(self.home / "Music/a", self.home / "Music/b/a")
        os.utime(self.home / "Music/b/a", (1, 1))
        self.clear_calls()
        self.settled("a", "b/c")
        self.assertEqual(self.transfers(), [])

    def test_folders_moved_into_each_other(self):
        """`x` into `y` here, and `y` into `x` on Drive: both can't be done."""
        for name in ("x", "y"):
            self.mkfile(f"Music/{name}/f", name)
        self.ok("sync")
        os.rename(self.home / "Music/x", self.home / "Music/y/x")
        self.drive_move(f"{self.remote}/y", f"{self.remote}/x")
        self.run_ez("sync")
        self.ok("sync")
        self.assertEqual(self.here(), self.there())
        self.assertLessEqual({"x", "y"}, set(self.here().values()))

    def test_touched_here_and_changed_on_drive(self):
        self.drive_put(f"{self.remote}/a", "theirs")
        os.utime(self.home / "Music/a", (1, 1))
        self.settled("theirs", "b/c")

    def test_edited_here_and_uploaded_again_unchanged_on_drive(self):
        self.drive_put(f"{self.remote}/a", "other")
        self.drive_put(f"{self.remote}/a", "a")
        self.mkfile("Music/a", "mine", time.time() + 5)
        self.settled("mine", "b/c")

    def test_names_that_linux_cant_have(self):
        self.drive_put(f"{self.remote}/slash", "S")
        self.drive_put(f"{self.remote}/b/fine", "F")
        with self.drive() as d:
            d.resolve_live(f"{self.remote}/slash")["name"] = "one/two"
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 2)
        self.assertIn("its name contains a / or NUL character", result.stdout)
        self.assertEqual(self.here(), {"a": "a", "b/c": "b/c", "b/fine": "F"})
        self.assertEqual(self.there()["one\\/two"], "S")

    def test_folders_that_cant_be_read_are_never_taken_for_empty(self):
        (self.home / "Music/b").chmod(0)
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("~/Music/b", result.stdout)
        self.assertIn("Permission denied", self.run_ez("preview", "--excluded").stdout)
        self.assertEqual(self.there(), {"a": "a", "b/c": "b/c"})
        (self.home / "Music/b").chmod(0o755)
        self.settled("a", "b/c")

    def test_special_files_are_skipped(self):
        os.mkfifo(self.home / "Music/pipe")
        self.ok("sync")
        self.assertIn("(special file)", self.ok("preview", "--excluded").stdout)
        self.assertEqual(self.there(), {"a": "a", "b/c": "b/c"})

    def test_a_name_thats_used_in_the_desktop_trash_without_an_info_file(self):
        (self.trash / "files").mkdir(parents=True)
        (self.trash / "files/a").write_text("older")
        self.drive_trash(f"{self.remote}/a")
        self.ok("sync")
        self.assertEqual(((self.trash / "files/a").read_text(), (self.trash / "files/a.2").read_text()), ("older", "a"))
        self.assertEqual(list(self.desktop_trash()), ["a.2"])

    def test_a_file_that_cant_be_put_in_the_desktop_trash_stays(self):
        self.drive_trash(f"{self.remote}/b/c")
        (self.home / "Music/b").chmod(0o555)
        result = self.run_ez("sync")
        self.assertIn("couldn't be moved to the trash: the folder is read-only", result.stdout)
        self.assertEqual((self.read("Music/b/c"), self.desktop_trash()), ("b/c", {}))


class PowerCutTests(EzTestCase):
    """What's on the disk first. A power cut can undo everything that came after the last flush."""

    def watch(self, *args, broken=""):
        """Run ezproton, and return what it did to files, in order: (what, path). broken: flushing a
        folder that matches this fails."""
        log, script = self.tmp / "order.log", self.tmp / "watched.py"
        log.write_text("")
        script.write_text(f"""
import errno, os, sys
source = open({str(EZPROTON)!r}).read()
head, rest = source.rsplit("if __name__", 1)
def note(what, path):
    with open({str(log)!r}, "a") as handle:
        handle.write(what + "\\t" + os.fspath(path) + "\\n")
def watched(what, do, path_of):
    def wrapper(*args, **kwargs):
        result = do(*args, **kwargs)
        note(what, path_of(*args))
        return result
    return wrapper
os.fsync = watched("fsync", os.fsync, lambda fd: os.readlink(f"/proc/self/fd/{{fd}}"))
os.replace = watched("name", os.replace, lambda source, target: target)
os.rename = watched("name", os.rename, lambda source, target: target)
os.unlink = watched("remove", os.unlink, lambda path, **_: path)
sys.argv = ["ezproton", *{list(args)!r}]
__file__ = {str(EZPROTON)!r}
exec(head, globals())
really_flush = flush
def flush(folder):
    if {broken!r} and re.search({broken!r}, folder):
        raise OSError(errno.EIO, os.strerror(errno.EIO))
    really_flush(folder)
    note("flush", folder)
exec("if __name__" + rest, globals())
""")
        result = subprocess.run([sys.executable, str(script)], env=self.env, capture_output=True, text=True, timeout=60)
        steps = [tuple(line.split("\t")) for line in log.read_text().splitlines()]
        return result, [(what, path.replace(str(self.home) + "/", "")) for what, path in steps]

    def assertOrder(self, steps, *wanted):
        """These steps are there, in this order. Each is (what, part of the path)."""
        rest = iter(steps)
        for what, part in wanted:
            self.assertTrue(any(did == what and part in path for did, path in rest), f"{what} {part}\n{steps}")

    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a", "A")
        self.ok("sync")
        self.record = next((self.state / "sync").glob("*.json"))
        self.recorded = f"ezproton/sync/{self.record.name}"

    def test_a_download(self):
        self.drive_put("/my-files/Music/a", "changed")
        self.drive_put("/my-files/Music/new/b", "B")
        result, steps = self.watch("sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        for path in ("Music/a", "Music/new"):
            self.assertOrder(steps, ("flush", "Music/.ezproton-tmp/"), ("name", path), ("flush", "Music"),
                             ("fsync", self.recorded), ("name", self.recorded), ("flush", "ezproton/sync"))
        named = max(i for i, step in enumerate(steps) if step in (("name", "Music/a"), ("name", "Music/new")))
        recorded = next(i for i, (what, path) in enumerate(steps) if what == "name" and path.endswith(self.recorded))
        self.assertIn(("flush", "Music"), steps[named:recorded])

    def test_an_upload(self):
        """What was saved just before may not be on the disk yet either."""
        self.mkfile("Music/a", "edited")
        _, steps = self.watch("sync")
        self.assertOrder(steps, ("flush", "Music"), ("name", self.recorded))

    def test_offloading(self):
        self.write_config("rules", "~/Music/a : offload : 0m\n")
        result, steps = self.watch("sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / "Music/a").exists())
        self.assertOrder(steps, ("fsync", "Music/a.offloaded"), ("name", "Music/a.offloaded"), ("flush", "Music"),
                         ("name", self.recorded), ("flush", "ezproton/sync"), ("remove", "Music/a"))
        self.assertEqual([step for step in steps if step == ("remove", "Music/a")], [("remove", "Music/a")])

    def test_rules(self):
        _, steps = self.watch("mode", "~/Music/a", "upload")
        self.assertOrder(steps, ("fsync", "ezproton/rules.tmp"), ("name", "ezproton/rules"))
        self.assertOrder(steps, ("fsync", "ezproton/rules.json"), ("name", "ezproton/rules.json"))

    def test_nothing_to_do_flushes_nothing(self):
        self.ok("sync")
        result, steps = self.watch("sync")
        self.assertIn("nothing to do", result.stdout)
        self.assertEqual([path for what, path in steps if what == "flush"], [])

    def test_a_download_that_cant_be_written_to_the_disk(self):
        self.drive_put("/my-files/Music/a", "changed")
        self.drive_put("/my-files/Music/new/b", "B")
        result, _ = self.watch("sync", broken="/.ezproton-tmp/")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("download failed", result.stdout)
        self.assertEqual((self.read("Music/a"), self.read("Music/new/b")), ("A", None))
        self.ok("sync")
        self.assertEqual((self.read("Music/a"), self.read("Music/new/b")), ("changed", "B"))

    def test_nothing_is_on_record_that_isnt_on_the_disk(self):
        before = self.record.read_text()
        self.drive_put("/my-files/Music/b", "B")
        self.write_config("rules", "~/Music/a : offload : 0m\n")
        result, _ = self.watch("sync", broken="/Music$")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.record.read_text(), before)
        self.assertEqual(self.read("Music/a"), "A")   # not offloaded
        self.assertIn("couldn't be written to the disk", result.stderr)
        self.ok("sync")
        self.assertEqual((self.read("Music/a"), self.read("Music/b")), (None, "B"))
        self.assertEqual((self.drive_read("/my-files/Music/a"), self.desktop_trash(), self.drive_trash_names()), ("A", {}, []))


class CrashTests(EzTestCase):
    """What ezproton says about its own mistakes."""

    def crash(self, name, error):
        """Run a sync with one of ezproton's functions broken."""
        script = self.tmp / "broken.py"
        script.write_text(f"import sys\nsource = open({str(EZPROTON)!r}).read()\n"
                          f"sys.argv = ['ezproton', 'sync']\n"
                          f"head, main = source.rsplit('if __name__', 1)\n"
                          f"def broken(*args): raise {error}\n"
                          f"names = {{'__name__': '__main__', '__file__': {str(EZPROTON)!r}}}\n"
                          f"sys.modules['__main__'].__dict__.update(names)\n"
                          f"exec(head + '{name} = broken\\nif __name__' + main, sys.modules['__main__'].__dict__)\n")
        return subprocess.run([sys.executable, str(script)], env=self.env, capture_output=True, text=True, timeout=60)

    def setUp(self):
        super().setUp()
        self.sync("~/Music : /my-files/Music")
        self.mkfile("Music/a", "A")

    def test_during_a_sync(self):
        result = self.crash("run_moves", "RuntimeError('oops')")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("~/Music: stopped on an unexpected error: RuntimeError: oops", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("in broken", (self.state / "sync.log").read_text())
        self.ok("sync")
        self.assertEqual(self.drive_read("/my-files/Music/a"), "A")

    def test_anywhere_else(self):
        result = self.crash("make_plans", "RuntimeError('oops')")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ezproton: unexpected error: RuntimeError: oops\n  Details: ~/.local/state/ezproton/crash.log", result.stderr)
        self.assertIn("in broken", (self.state / "crash.log").read_text())

    def test_ctrl_c_before_the_sync_begins(self):
        result = self.crash("make_plans", "KeyboardInterrupt")
        self.assertEqual((result.returncode, result.stderr.strip()), (130, "ezproton: interrupted."))


class RuleTestCase(MoveTestCase):
    def setUp(self):
        super().setUp()
        self.sync("~/School : /my-files/School")
        (self.home / "School").mkdir()
        self.remote = "/my-files/School"

    def rules(self, *lines):
        self.write_config("rules", "\n".join(lines) + "\n")

    def rule_lines(self):
        path = self.config / "rules"
        text = path.read_text() if path.exists() else ""
        return [line for line in text.splitlines() if line and not line.startswith("#")]

    def later(self, *args, days=0, **kwargs):
        """Run ezproton as if this many days had passed."""
        return self.ok(*args, env={"EZPROTON_CLOCK": str(days * DAY)}, **kwargs)

    def placeholder(self, relative):
        path = self.home / (relative + ".offloaded")
        return json.loads(path.read_text()) if path.exists() else None

    def record(self):
        [path] = (self.state / "sync").glob("*.json")
        return json.loads(path.read_text())["items"]

    def status(self, *paths, env=None):
        return json.loads(self.ok("status", "--json", *paths, env=env).stdout)

    def assertQuiet(self, *args, **kwargs):
        """A sync that has nothing to transfer, move or delete."""
        self.clear_calls()
        self.ok("sync", *args, **kwargs)
        self.assertEqual(self.transfers() + self.move_calls() + self.calls_of("trash"), [])


class RuleConfigTests(RuleTestCase):
    def test_bad_rules_stop_a_run(self):
        for line, words in (("~/School/a : sideways", "unknown mode"), ("School/a : upload", "absolute"),
                            ("~/School/a : offload : soon", "isn't a time"), ("~/School/a : ignore : delete", "apply"),
                            ("~/School/a", "expected")):
            self.rules(line)
            result = self.run_ez("sync")
            self.assertEqual(result.returncode, 1, line)
            self.assertIn(words, result.stdout + result.stderr)

    def test_two_rules_for_one_path_and_rules_inside_an_ignored_folder_are_refused(self):
        self.rules("~/School/a : upload", "~/School/a : download")
        self.assertIn("two rules", self.run_ez("sync").stderr)
        self.rules("~/School/a : ignore", "~/School/a/b : upload")
        self.assertIn("which is ignored", self.run_ez("sync").stderr)

    def test_mode_shows_sets_and_removes_rules_and_keeps_comments(self):
        self.mkfile("School/a: b/f", "F")
        self.rules("# mine", "~/School/other : upload")
        self.assertIn("two-way", self.ok("mode", "School/a: b").stdout)
        self.ok("mode", "School/a: b", "upload", "delete")
        self.assertEqual(self.rule_lines(), ["~/School/other : upload", "~/School/a\\: b : upload : delete"])
        self.assertIn("# mine", (self.config / "rules").read_text())
        shown = self.ok("mode", "School/a: b/f").stdout
        self.assertIn("upload, deletions too", shown)
        self.assertIn("from ~/School/a: b", shown)
        self.ok("mode", "School/a: b", "default")
        self.assertEqual(self.rule_lines(), ["~/School/other : upload"])

    def test_paths_that_do_not_exist_or_are_not_synced_are_refused(self):
        self.mkfile("Other/f")
        self.assertIn("doesn't exist", self.run_ez("offload", "School/nope").stderr)
        self.assertIn("isn't inside a sync pair", self.run_ez("offload", "Other/f").stderr)
        self.mkfile("School/f")
        self.assertIn("isn't offloaded", self.run_ez("restore", "School/f").stderr)
        self.assertEqual(self.rule_lines(), [])


class ModeTests(RuleTestCase):
    def test_upload_never_brings_anything_back(self):
        self.rules("~/School/up : upload")
        self.mkfile("School/up/mine", "1")
        self.drive_put(f"{self.remote}/up/theirs", "T")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/up/mine"), "1")
        self.assertIsNone(self.read("School/up/theirs"))
        self.drive_put(f"{self.remote}/up/mine", "changed on Drive")
        self.ok("sync")
        self.assertEqual(self.read("School/up/mine"), "1")
        self.mkfile("School/up/mine", "22")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/up/mine"), "22")
        os.unlink(self.home / "School/up/mine")
        self.assertQuiet()
        self.assertEqual(self.drive_read(f"{self.remote}/up/mine"), "22")
        self.assertIsNone(self.read("School/up/mine"))

    def test_upload_with_delete_copies_deletions_but_only_of_what_was_here(self):
        self.rules("~/School/up : upload : delete")
        self.mkfile("School/up/mine", "1")
        self.mkfile("School/up/stays", "1")
        self.drive_put(f"{self.remote}/up/theirs", "T")
        self.ok("sync")
        os.unlink(self.home / "School/up/mine")
        self.ok("sync")
        self.assertEqual(self.drive_names(f"{self.remote}/up"), ["stays", "theirs"])

    def test_download_never_sends_anything(self):
        self.rules("~/School/down : download")
        self.drive_put(f"{self.remote}/down/theirs", "T1")
        self.mkfile("School/down/mine", "M")
        self.ok("sync")
        self.assertEqual(self.read("School/down/theirs"), "T1")
        self.assertEqual(self.drive_names(f"{self.remote}/down"), ["theirs"])
        os.unlink(self.home / "School/down/theirs")
        self.ok("sync")
        self.assertEqual(self.read("School/down/theirs"), "T1")
        self.drive_trash(f"{self.remote}/down/theirs")
        self.assertQuiet()
        self.assertEqual(self.read("School/down/theirs"), "T1")

    def test_download_keeps_a_copy_edited_here_when_drive_has_a_newer_one(self):
        self.rules("~/School/down : download")
        self.drive_put(f"{self.remote}/down/f", "v1")
        self.ok("sync")
        self.mkfile("School/down/f", "edited here")
        self.assertQuiet()
        self.drive_put(f"{self.remote}/down/f", "v2")
        self.ok("sync")
        self.assertEqual(self.read("School/down/f"), "v2")
        [copy] = [n for n in self.local_names("School/down") if "conflict" in n]
        self.assertEqual(self.read(f"School/down/{copy}"), "edited here")
        self.assertEqual(self.drive_names(f"{self.remote}/down"), ["f"])

    def test_download_with_delete_trashes_here_what_is_gone_from_drive(self):
        self.rules("~/School/down : download : delete")
        self.drive_put(f"{self.remote}/down/f", "1")
        self.drive_put(f"{self.remote}/down/edited", "1")
        self.mkfile("School/down/mine", "M")
        self.ok("sync")
        self.mkfile("School/down/edited", "new words")
        self.drive_trash(f"{self.remote}/down/f")
        self.drive_trash(f"{self.remote}/down/edited")
        self.ok("sync")
        self.assertEqual(self.local_names("School/down"), ["edited", "mine"])
        self.assertIn("f", self.desktop_trash())

    def test_one_way_folders_do_not_pass_on_moves_in_the_wrong_direction(self):
        self.rules("~/School/up : upload", "~/School/down : download")
        self.mkfile("School/up/a", "A")
        self.drive_put(f"{self.remote}/down/b", "B")
        self.ok("sync")
        self.drive_move(f"{self.remote}/up/a", f"{self.remote}/up", "a2")
        os.rename(self.home / "School/down/b", self.home / "School/down/b2")
        self.ok("sync")
        self.assertIn("a", self.local_names("School/up"))
        self.assertEqual(self.drive_names(f"{self.remote}/down"), ["b"])
        self.assertIn("b2", self.local_names("School/down"))

    def test_ignored_folders_are_left_alone_on_both_sides(self):
        self.mkfile("School/keep/vm/disk", "D")
        self.mkfile("School/keep/f", "F")
        self.ok("sync")
        self.ok("mode", "School/keep/vm", "ignore")
        self.mkfile("School/keep/vm/disk", "changed")
        self.drive_put(f"{self.remote}/keep/vm/extra", "E")
        self.clear_calls()
        self.assertQuiet()
        self.assertNotIn("vm", self.listed_folders())
        # Deleting the folder around it on Drive doesn't take it along, nor the other way around.
        self.drive_trash(f"{self.remote}/keep/f")
        self.ok("sync")
        self.assertEqual(self.read("School/keep/vm/disk"), "changed")
        shutil.rmtree(self.home / "School/keep")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/keep/vm/disk"), "D")

    def test_no_longer_ignoring_merges_without_deleting(self):
        self.mkfile("School/vm/disk", "D")
        self.ok("sync")
        self.ok("mode", "School/vm", "ignore")
        self.ok("sync")
        os.unlink(self.home / "School/vm/disk")
        self.mkfile("School/vm/new", "N")
        self.ok("mode", "School/vm", "default")
        self.ok("sync")
        self.assertEqual(self.local_names("School/vm"), ["disk", "new"])
        self.assertEqual(self.drive_names(f"{self.remote}/vm"), ["disk", "new"])

    def test_changing_a_mode_never_turns_a_missing_file_into_a_deletion(self):
        self.rules("~/School/up : upload")
        self.mkfile("School/up/f", "F")
        self.ok("sync")
        os.unlink(self.home / "School/up/f")
        self.ok("mode", "School/up", "default")
        self.ok("sync")
        self.assertEqual(self.read("School/up/f"), "F")
        self.assertEqual(self.drive_trash_names(), [])


class OneWayCopyTests(RuleTestCase):
    """A whole pair in upload mode is a backup: the README says so."""

    def test_the_computer_decides(self):
        for name in ("edited", "deleted", "sub/changed on Drive"):
            self.mkfile(f"School/{name}", "1")
        self.ok("mode", "School", "upload", "delete")
        self.ok("sync")
        self.mkfile("School/edited", "two")
        (self.home / "School/deleted").unlink()
        self.drive_put(f"{self.remote}/added on Drive", "theirs")
        self.drive_put(f"{self.remote}/sub/changed on Drive", "theirs")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/edited"), "two")
        self.assertEqual(self.drive_trash_names(), ["deleted"])
        self.assertEqual(self.drive_read(f"{self.remote}/added on Drive"), "theirs")
        self.assertFalse((self.home / "School/added on Drive").exists())
        self.assertEqual(self.read("School/sub/changed on Drive"), "1")


class NestedModeTests(RuleTestCase):
    def test_a_file_here_and_a_folder_on_drive_do_not_stop_the_rest(self):
        self.mkfile("School/x/inside", "I")
        self.mkfile("School/other", "O")
        self.drive_put(f"{self.remote}/x", "a file")
        result = self.run_ez("sync")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("rename one of them", result.stdout)
        self.assertEqual(self.drive_read(f"{self.remote}/other"), "O")
        self.assertEqual(self.read("School/x/inside"), "I")
        self.assertEqual(self.drive_read(f"{self.remote}/x"), "a file")

    def test_an_upload_folder_inside_a_download_one_that_is_not_on_drive(self):
        self.mkfile("School/down/mine", "M")
        self.mkfile("School/down/up/f", "F")
        self.rules("~/School/down : download", "~/School/down/up : upload")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/down/up/f"), "F")
        self.assertEqual(self.drive_names(f"{self.remote}/down"), ["up"])
        self.assertQuiet()


class NestedPairTests(RuleTestCase):
    """A pair whose Drive folder is inside another pair's: ~/CEGEP is School/Year/CEGEP on Drive."""

    INNER = "/my-files/School/Year/CEGEP"

    def nest(self, inner=INNER, local="~/CEGEP"):
        self.sync("~/School : /my-files/School", f"{local} : {inner}")

    def setUp(self):
        super().setUp()
        self.link = self.home / "School/Year/CEGEP"

    def begin(self):
        """Both pairs, synced for the first time."""
        for name in ("top", "Year/notes", "Year/CEGEP/a", "Year/CEGEP/sub/b"):
            self.drive_put(f"{self.remote}/{name}", name)
        (self.home / "CEGEP").mkdir()
        self.nest()
        self.ok("sync")
        self.assertEqual(self.here(), {"School/top": "top", "School/Year/notes": "Year/notes",
                                       "CEGEP/a": "Year/CEGEP/a", "CEGEP/sub/b": "Year/CEGEP/sub/b"})

    def here(self):
        return {str(p.relative_to(self.home)): p.read_text() for top in ("School", "CEGEP")
                for p in (self.home / top).rglob("*") if p.is_file()}

    def there(self):
        with self.drive() as d:
            return {d.path_of(n)[len("/my-files/"):]: d.content(n).decode()
                    for n in d.nodes() if d.is_live(n) and n["type"] == "file"}

    def line(self):
        return (self.config / "sync").read_text().splitlines()[1]

    def test_each_pair_syncs_its_own_part(self):
        self.begin()
        self.mkfile("CEGEP/mine", "M")
        self.mkfile("School/Year/mine", "S")
        self.drive_put(f"{self.INNER}/sub/theirs", "T")
        (self.home / "CEGEP/a").unlink()
        self.ok("sync")
        self.assertEqual(self.there(), {
            "School/top": "top", "School/Year/notes": "Year/notes", "School/Year/mine": "S", "School/Year/CEGEP/mine": "M",
            "School/Year/CEGEP/sub/b": "Year/CEGEP/sub/b", "School/Year/CEGEP/sub/theirs": "T"})
        self.assertEqual(self.read("CEGEP/sub/theirs"), "T")
        self.assertQuiet()

    def test_all_of_drive(self):
        self.drive_put("/my-files/loose", "L")
        self.mkfile("School/mine", "M")
        (self.home / "CEGEP").mkdir()
        self.sync("~/School : /my-files", "~/CEGEP : /my-files/CEGEP")
        self.ok("sync")
        self.assertEqual((self.read("School/loose"), self.there()), ("L", {"loose": "L", "mine": "M"}))
        (self.home / "School/loose").unlink()
        self.mkfile("CEGEP/a", "A")
        self.ok("sync")
        self.assertEqual(self.there(), {"mine": "M", "CEGEP/a": "A"})
        self.assertQuiet()

    def test_three_levels(self):
        (self.home / "CEGEP").mkdir()
        self.mkfile("Thesis/t", "T")
        self.sync("~/Thesis : /my-files/School/CEGEP/Work/Thesis", "~/School : /my-files/School", "~/CEGEP : /my-files/School/CEGEP")
        self.mkfile("CEGEP/Work/w", "W")
        self.ok("sync")
        self.assertEqual(self.there(), {"School/CEGEP/Work/w": "W", "School/CEGEP/Work/Thesis/t": "T"})
        self.assertEqual(os.readlink(self.home / "School/CEGEP"), str(self.home / "CEGEP"))
        self.assertEqual(os.readlink(self.home / "CEGEP/Work/Thesis"), str(self.home / "Thesis"))
        self.assertIn("two-way", self.ok("mode", "School/CEGEP/Work/Thesis/t").stdout)
        self.assertQuiet()

    # What happens to the folder around it

    def test_deleting_the_folder_around_it_here(self):
        self.begin()
        shutil.rmtree(self.home / "School/Year")
        self.ok("sync")
        self.assertEqual(self.drive_trash_names(), ["notes"])
        self.assertEqual(set(self.there()), {"School/top", "School/Year/CEGEP/a", "School/Year/CEGEP/sub/b"})
        self.assertEqual(set(self.here()), {"School/top", "CEGEP/a", "CEGEP/sub/b"})
        self.assertTrue(self.link.is_symlink())   # the folder is still on Drive, so it's back with the link
        self.assertQuiet()

    def test_deleting_the_folder_around_it_when_it_cant_be_seen(self):
        """Excluded names aren't looked into on Drive, so nothing shows that the pair is in there."""
        self.drive_put(f"{self.remote}/Year/.hidden/CEGEP/a", "A")
        self.drive_put(f"{self.remote}/Year/notes", "N")
        (self.home / "CEGEP").mkdir()
        self.exclude(".hidden")
        self.nest(f"{self.remote}/Year/.hidden/CEGEP")
        self.ok("sync")
        shutil.rmtree(self.home / "School/Year")
        self.ok("sync")
        self.assertEqual(self.there(), {"School/Year/.hidden/CEGEP/a": "A"})

    def test_trashing_the_folder_around_it_on_drive(self):
        """The pair's own folder is gone then, and that never counts as emptied. The rest goes on."""
        self.begin()
        self.drive_trash(f"{self.remote}/Year")
        self.mkfile("School/new", "N")
        for attempt in range(2):
            result = self.run_ez("sync")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn(f"the Drive folder {self.INNER} for ~/CEGEP is missing", result.stderr)
            self.assertEqual(self.there(), {"School/top": "top", "School/new": "N"})
            self.assertFalse(self.drive_exists(f"{self.remote}/Year"))
            self.assertEqual(set(self.here()), {"School/top", "School/new", "CEGEP/a", "CEGEP/sub/b"})
        self.assertEqual(self.run_ez("sync", "CEGEP").returncode, 1)

    def test_renaming_the_folder_around_it_here(self):
        self.begin()
        os.rename(self.home / "School/Year", self.home / "School/Year: 1")
        self.mkfile("CEGEP/new", "N")
        self.ok("sync")
        self.assertEqual(self.drive_names(self.remote), ["Year: 1", "top"])
        self.assertEqual(self.line(), "~/CEGEP : /my-files/School/Year\\: 1/CEGEP")
        self.assertEqual(self.there()["School/Year: 1/CEGEP/new"], "N")
        self.assertEqual([p.name for p in self.home.glob("School/*/CEGEP")], ["CEGEP"])
        # Its records came along: a deletion is still one.
        (self.home / "CEGEP/a").unlink()
        self.ok("sync")
        self.assertNotIn("School/Year: 1/CEGEP/a", self.there())
        self.assertQuiet()

    def test_renaming_the_folder_around_it_on_drive(self):
        self.begin()
        self.drive_move(f"{self.remote}/Year", self.remote, "Year 1")
        self.assertIn("/my-files/School/Year 1/CEGEP\n  nothing to do", self.ok("preview").stdout)
        self.assertEqual(self.line(), f"~/CEGEP : {self.INNER}")
        self.assertIn("/my-files/School/Year 1/CEGEP", self.ok("check").stdout)
        (self.home / "CEGEP/a").unlink()
        self.ok("sync")
        self.assertEqual(self.line(), "~/CEGEP : /my-files/School/Year 1/CEGEP")
        self.assertEqual(set(self.there()), {"School/top", "School/Year 1/notes", "School/Year 1/CEGEP/sub/b"})
        self.assertEqual(self.local_names("School"), ["Year 1", "top"])
        self.assertEqual(os.readlink(self.home / "School/Year 1/CEGEP"), str(self.home / "CEGEP"))
        self.assertQuiet()

    def test_moving_the_pairs_own_folder_on_drive(self):
        self.begin()
        self.drive_move(self.INNER, "/my-files/Elsewhere", "Renamed")
        self.drive_put(f"{self.INNER}/another", "A")   # a new folder with the old name is something else
        self.ok("sync")
        self.assertEqual(self.line(), "~/CEGEP : /my-files/Elsewhere/Renamed")
        self.assertEqual(set(self.here()), {"School/top", "School/Year/notes", "School/Year/CEGEP/another", "CEGEP/a", "CEGEP/sub/b"})
        self.assertFalse(self.link.is_symlink())

    def test_a_new_name_that_the_config_cant_have(self):
        self.begin()
        self.drive_move(self.INNER, f"{self.remote}/Year", "space ")
        before = (self.config / "sync").read_text()
        result = self.run_ez("sync")
        self.assertIn("is missing", result.stderr)
        self.assertEqual((self.config / "sync").read_text(), before)
        self.assertEqual(set(self.there()), {"School/top", "School/Year/notes", "School/Year/space /a", "School/Year/space /sub/b"})

    def test_undo_after_the_folder_around_it_was_renamed(self):
        self.begin()
        self.mkfile("CEGEP/new", "N")
        self.ok("sync")
        os.rename(self.home / "School/Year", self.home / "School/Year 1")
        self.ok("sync", "School")
        self.ok("undo", "CEGEP", "--yes")
        self.assertEqual(set(self.there()), {"School/top", "School/Year 1/notes", "School/Year 1/CEGEP/a", "School/Year 1/CEGEP/sub/b"})

    def test_undo_leaves_a_folder_that_holds_another_pair(self):
        self.mkfile("School/Year/notes", "N")
        self.ok("sync")
        self.mkfile("CEGEP/a", "A")
        self.nest()
        self.ok("sync", "CEGEP")
        result = self.run_ez("undo", "School", "--yes")
        self.assertIn("/my-files/School/Year on Drive also holds ~/CEGEP; left as it is", result.stdout)
        self.assertEqual(self.there(), {"School/Year/notes": "N", "School/Year/CEGEP/a": "A"})

    # Links

    def test_a_link_shows_it_in_both_places(self):
        self.begin()
        self.assertEqual(os.readlink(self.link), str(self.home / "CEGEP"))
        self.assertEqual((self.link / "a").read_text(), "Year/CEGEP/a")
        self.assertIn("two-way", self.ok("mode", "School/Year/CEGEP/sub").stdout)
        self.assertEqual(self.status("School/Year/CEGEP/sub")["paths"][0]["path"], str(self.home / "CEGEP/sub"))
        with self.subTest("the pair's folder is gone: nothing is deleted"):
            os.rename(self.home / "CEGEP", self.home / "unplugged")
            self.assertEqual(self.run_ez("sync").returncode, 2)
            self.assertEqual(self.drive_trash_names(), [])
            os.rename(self.home / "unplugged", self.home / "CEGEP")
            self.assertQuiet()
        with self.subTest("moved: it isn't made again, and the other is left alone"):
            os.rename(self.link, self.home / "School/mine")
            self.assertQuiet()
            self.assertTrue(not self.link.is_symlink() and (self.home / "School/mine").is_symlink())

    def test_a_deleted_link_isnt_made_again(self):
        """Issue #45: a link put back right away looks like what you deleted, and isn't."""
        self.begin()
        self.link.unlink()
        self.assertQuiet()
        self.assertFalse(os.path.lexists(self.link))
        self.mkfile("CEGEP/new", "N")
        self.ok("sync")
        self.assertFalse(os.path.lexists(self.link))
        with self.subTest("made yourself, it's left alone"):
            os.symlink(self.home / "CEGEP", self.link)
            self.assertQuiet()
            self.assertTrue(self.link.is_symlink())
            self.link.unlink()
        with self.subTest("autolink off and on again: it's made again"):
            self.settings("autolink = off\n")
            self.ok("sync")
            self.settings("autolink = on\n")
            self.ok("sync")
            self.assertTrue(self.link.is_symlink())

    def test_links_follow_the_config(self):
        self.begin()
        self.settings("autolink = off\n")
        self.ok("sync")
        self.assertFalse(self.link.is_symlink())
        self.settings("autolink = on\n")
        self.ok("sync")
        self.assertTrue(self.link.is_symlink())
        os.rename(self.home / "CEGEP", self.home / "College")
        self.nest(local="~/College")
        self.ok("sync")
        self.assertEqual(os.readlink(self.link), str(self.home / "College"))
        self.sync("~/School : /my-files/School")
        self.ok("sync")
        self.assertEqual((self.link.is_symlink(), (self.link / "a").read_text()), (False, "Year/CEGEP/a"))
        self.assertEqual(self.local_names("College"), ["a", "sub"])

    def test_links_that_ezproton_didnt_make_are_left_alone(self):
        self.link.parent.mkdir()
        for target in ("somewhere", str(self.home / "CEGEP")):
            with self.subTest(target=target):
                os.symlink(target, self.link)
                (self.home / "CEGEP").mkdir(exist_ok=True)
                self.nest()
                self.ok("sync")
                self.settings("autolink = off\n")
                self.ok("sync")
                self.assertEqual(os.readlink(self.link), target)
                self.link.unlink()
                self.settings("")

    def test_links_in_a_read_only_folder_are_made_and_removed_later(self):
        self.begin()
        for setting, there in (("off", False), ("on", True)):
            with self.subTest(setting=setting):
                self.settings(f"autolink = {setting}\n")
                self.link.parent.chmod(0o555)
                self.assertQuiet()
                self.assertEqual(self.link.is_symlink(), not there)
                self.link.parent.chmod(0o755)
                self.assertQuiet()
                self.assertEqual(self.link.is_symlink(), there)

    def test_something_real_in_its_place_is_reported(self):
        self.begin()
        self.link.unlink()
        self.mkfile("School/Year/CEGEP/stray", "S")
        said = "~/School/Year/CEGEP isn't synced, because that place on Drive is for ~/CEGEP"
        self.assertIn(said, self.ok("sync").stderr)
        self.assertIn(said, self.ok("status").stderr)
        self.assertIn(said, self.status()["warnings"][0])
        self.assertIn(said, self.run_ez("check").stdout)
        self.assertNotIn("School/Year/CEGEP/stray", self.there())
        self.drive_trash(f"{self.remote}/Year/notes")
        self.ok("sync")
        self.assertEqual(self.read("School/Year/CEGEP/stray"), "S")
        with self.subTest("deleted: no link takes its place"):
            shutil.rmtree(self.home / "School/Year/CEGEP")
            self.assertQuiet()
            self.assertFalse(os.path.lexists(self.link))

    # Switching over

    def edit(self, text, *answers):
        script = self.tmp / "editor.py"
        script.write_text(f"import sys\nopen(sys.argv[1], 'w').write({text!r})\n")
        env = {"EDITOR": f"{sys.executable} {script}"}
        if answers:
            code, out = self.run_tty("edit", "sync", env=env, answers=answers)
        else:
            result = self.run_ez("edit", "sync", env=env)
            code, out = result.returncode, result.stdout + result.stderr
        self.assertEqual(code, 0, out)
        return out

    BOTH = f"~/School : /my-files/School\n~/CEGEP : {INNER}\n"

    def before(self):
        """Only ~/School, with a rule and an offloaded file in what becomes a pair of its own."""
        for name in ("Year/notes", "Year/CEGEP/a", "Year/CEGEP/old/b", "Year/CEGEP/old/c"):
            self.mkfile(f"School/{name}", name)
        self.ok("sync")
        self.ok("offload", "School/Year/CEGEP/old", "--now")
        self.ok("restore", "School/Year/CEGEP/old/c", "--for", "5d")
        self.clear_calls()

    def settled(self):
        """Nothing was copied or deleted on the way, and the offloaded file still is."""
        self.ok("sync")
        self.assertEqual(self.transfers() + self.move_calls() + self.calls_of("trash"), [])
        self.assertEqual(set(self.there()), {"School/Year/notes", "School/Year/CEGEP/a", "School/Year/CEGEP/old/b",
                                             "School/Year/CEGEP/old/c"})

    def test_edit_moves_the_folder_there_and_back(self):
        self.before()
        self.assertIn("Moved ~/School/Year/CEGEP to ~/CEGEP.", self.edit(self.BOTH, "y"))
        self.assertTrue(self.link.is_symlink())
        self.settled()
        self.assertEqual(self.local_names("CEGEP/old"), ["b.offloaded", "c"])
        self.assertEqual(self.rule_lines(), ["~/CEGEP/old : offload"])
        out = self.edit("~/School : /my-files/School\n", "y")
        self.assertIn("~/CEGEP will no longer be synced on its own", out)
        self.assertIn("Moved ~/CEGEP to ~/School/Year/CEGEP.", out)
        self.assertEqual((self.link.is_symlink(), (self.home / "CEGEP").exists()), (False, False))
        self.settled()
        self.assertEqual(self.local_names("School/Year/CEGEP/old"), ["b.offloaded", "c"])
        self.assertEqual(self.rule_lines(), ["~/School/Year/CEGEP/old : offload"])

    def test_moving_the_folder_yourself(self):
        self.before()
        self.assertIn("~/School/Year/CEGEP is still in its old place", self.edit(self.BOTH))
        result = self.run_ez("sync")   # too early: the pair waits
        self.assertEqual(result.returncode, 2)
        self.assertIn(f"mv {self.link} {self.home}/CEGEP", result.stderr)
        os.rename(self.link, self.home / "CEGEP")
        self.settled()
        # The rule for the old path counts for the new one, and can still be changed.
        self.assertEqual(self.local_names("CEGEP/old"), ["b.offloaded", "c"])
        self.ok("mode", "CEGEP/old", "offload", "9d")
        self.assertEqual(self.rule_lines(), ["~/CEGEP/old : offload : 9d"])

    def test_edit_moves_the_folder_into_an_empty_one(self):
        self.before()
        (self.home / "CEGEP").mkdir()
        self.assertIn("Moved ~/School/Year/CEGEP to ~/CEGEP.", self.edit(self.BOTH, "y"))
        self.assertTrue(self.link.is_symlink())
        self.settled()
        self.assertEqual(self.local_names("CEGEP/old"), ["b.offloaded", "c"])

    def test_no_second_copy_while_the_old_one_is_there(self):
        """Issue #45: ~/Pictures was empty, and its first sync downloaded a second copy of
        ~/Personnal/Pictures. Deleting that one then made room for the link, and the rest went
        through it."""
        self.before()
        (self.home / "CEGEP").mkdir()
        self.assertIn("~/School/Year/CEGEP is still in its old place", self.edit(self.BOTH))
        for attempt in range(2):
            result = self.run_ez("sync")
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn("a sync would make a second copy", result.stderr)
            self.assertIn(f"rmdir {self.home}/CEGEP && mv {self.link} {self.home}/CEGEP", result.stderr)
            self.assertEqual(self.local_names("CEGEP"), [])
        self.mkfile("CEGEP/mine", "M")
        result = self.run_ez("sync")
        self.assertIn("move what you want to keep from there to ~/CEGEP, and delete ~/School/Year/CEGEP", result.stderr)
        # Deleted instead of moved: no link in its place, and nothing is lost.
        shutil.rmtree(self.link)
        self.ok("sync")
        self.assertFalse(os.path.lexists(self.link))
        self.assertEqual(self.drive_trash_names(), [])
        self.assertEqual(self.local_names("CEGEP"), ["a", "mine", "old"])

    def test_keeping_the_folder_where_it_is(self):
        self.begin()
        self.edit("~/School : /my-files/School\n", "n")
        self.ok("sync")
        self.assertEqual(self.read("School/Year/CEGEP/a"), self.read("CEGEP/a"))
        self.assertEqual(self.drive_trash_names(), [])

    def test_edit_waits_for_a_sync_thats_running(self):
        self.before()
        with open(self.state / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            threading.Timer(4, lambda: fcntl.flock(lock, fcntl.LOCK_UN)).start()
            out = self.edit(self.BOTH, "y")
        self.assertLess(out.index("Waiting for the sync that's running"), out.index("Saved"))
        self.settled()

    def test_a_folder_that_cant_be_moved(self):
        self.before()
        self.link.parent.chmod(0o555)
        script = self.tmp / "editor.py"
        script.write_text(f"import sys\nopen(sys.argv[1], 'w').write({self.BOTH!r})\n")
        code, out = self.run_tty("edit", "sync", env={"EDITOR": f"{sys.executable} {script}"}, answers=["y"])
        self.assertEqual(code, 1)
        self.assertIn("~/School/Year/CEGEP couldn't be moved to ~/CEGEP (Permission denied). Move it yourself.", out)
        self.assertEqual((self.config / "sync").read_text(), self.BOTH)
        self.run_ez("sync")
        self.assertEqual(self.drive_trash_names(), [])


class FilePairTests(RuleTestCase):
    """A single file as a pair: ~/.rc is /my-files/PC/.rc."""

    REMOTE = "/my-files/PC/.rc"

    def setUp(self):
        super().setUp()
        self.sync(f"~/.rc : {self.REMOTE}")

    def begin(self, text="one"):
        self.mkfile(".rc", text)
        self.mkfile("private", "P")
        self.ok("sync")
        self.assertEqual(self.there(), {"PC/.rc": text})

    def there(self):
        with self.drive() as d:
            return {d.path_of(n)[len("/my-files/"):]: d.content(n).decode()
                    for n in d.nodes() if d.is_live(n) and n["type"] == "file"}

    def here(self):
        return {p.name: p.read_text() for p in self.home.iterdir() if p.is_file()}

    def test_both_ways(self):
        self.begin()
        self.drive_put("/my-files/PC/other", "O")
        self.assertQuiet()
        self.mkfile(".rc", "here")
        self.ok("sync", ".rc")
        self.assertEqual(self.there(), {"PC/.rc": "here", "PC/other": "O"})
        self.drive_put(self.REMOTE, "there")
        self.assertIn("download (replace)       1 file, 5 B              ~/.rc\n", self.ok("preview").stdout)
        self.ok("sync")
        self.assertEqual(self.here(), {".rc": "there", "private": "P"})
        self.assertQuiet()
        self.assertFalse((self.home / ".ezproton-tmp").exists())

    def test_it_begins_on_drive(self):
        self.drive_put(self.REMOTE, "D")
        self.assertIn("on this computer: on Drive only", self.ok("check").stdout)
        self.ok("sync")
        self.assertEqual(self.here(), {".rc": "D"})
        self.assertQuiet()

    def test_a_first_sync_with_different_files(self):
        self.mkfile(".rc", "here")
        self.drive_put(self.REMOTE, "there")
        self.ok("sync")
        self.assertEqual(self.here()[".rc"], "there")
        self.assertEqual(sorted(self.here().values()), ["here", "there"])
        self.assertEqual(sorted(self.there().values()), ["here", "there"])
        self.assertQuiet()

    def test_deleted_on_one_side_it_comes_back(self):
        self.begin()
        (self.home / ".rc").unlink()
        self.ok("sync")
        self.assertEqual(self.here()[".rc"], "one")
        self.drive_trash(self.REMOTE)
        self.ok("sync")
        self.assertEqual((self.here()[".rc"], self.there()), ("one", {"PC/.rc": "one"}))
        self.drive_trash("/my-files/PC")
        self.ok("sync")
        self.assertEqual(self.there(), {"PC/.rc": "one"})
        with self.subTest("on both"):
            (self.home / ".rc").unlink()
            self.drive_trash(self.REMOTE)
            result = self.run_ez("sync")
            self.assertEqual(result.returncode, 1)
            self.assertIn("~/.rc doesn't exist", result.stderr)

    def test_a_file_that_cant_be_read_isnt_gone(self):
        self.begin()
        (self.home / ".rc").chmod(0)
        self.drive_put(self.REMOTE, "new")
        self.assertEqual(self.run_ez("sync").returncode, 2)
        (self.home / ".rc").chmod(0o600)
        self.ok("sync")
        self.assertEqual(self.here(), {".rc": "new", "private": "P"})

    def test_moved_on_drive(self):
        self.begin()
        with self.subTest("to another folder: its line follows"):
            self.drive_move(self.REMOTE, "/my-files/Laptop", ".rc")
            self.mkfile(".rc", "two")
            self.ok("sync")
            self.assertEqual((self.config / "sync").read_text(), "~/.rc : /my-files/Laptop/.rc\n")
            self.assertEqual(self.there(), {"Laptop/.rc": "two"})
        with self.subTest("renamed: it's uploaded again, since the names must be the same"):
            self.drive_move("/my-files/Laptop/.rc", "/my-files/Laptop", "old")
            self.ok("sync")
            self.assertEqual(self.there(), {"Laptop/.rc": "two", "Laptop/old": "two"})

    def test_inside_another_pair(self):
        self.mkfile("PC/list", "L")
        self.mkfile(".rc", "one")
        self.sync("~/PC : /my-files/PC", f"~/.rc : {self.REMOTE}")
        self.ok("sync")
        self.assertEqual(self.there(), {"PC/.rc": "one", "PC/list": "L"})
        self.assertEqual(os.readlink(self.home / "PC/.rc"), str(self.home / ".rc"))
        self.assertEqual(self.status("PC/.rc")["paths"][0]["path"], str(self.home / ".rc"))
        self.drive_move("/my-files/PC", "/my-files", "Laptop")
        self.run_ez("sync")
        self.mkfile(".rc", "two")
        self.ok("sync", ".rc")
        self.assertEqual(self.there()["Laptop/.rc"], "two")

    def test_edit_moves_it(self):
        self.mkfile("PC/.rc", "one")
        self.sync("~/PC : /my-files/PC")
        self.ok("sync")
        self.clear_calls()
        script = self.tmp / "editor.py"
        text = f"~/PC : /my-files/PC\n~/.rc : {self.REMOTE}\n"
        script.write_text(f"import sys\nopen(sys.argv[1], 'w').write({text!r})\n")
        code, out = self.run_tty("edit", "sync", env={"EDITOR": f"{sys.executable} {script}"}, answers=["y"])
        self.assertEqual(code, 0, out)
        self.assertEqual(self.here(), {".rc": "one"})
        self.assertTrue((self.home / "PC/.rc").is_symlink())
        self.assertQuiet()

    def test_modes(self):
        self.begin()
        with self.subTest("upload"):
            self.ok("mode", ".rc", "upload")
            self.assertIn("~/.rc  upload", self.ok("status").stdout)
            self.drive_put(self.REMOTE, "there")
            self.assertQuiet()
            self.mkfile(".rc", "two")
            self.ok("sync")
            self.assertEqual(self.there(), {"PC/.rc": "two"})
        with self.subTest("offload"):
            self.ok("offload", ".rc", "--now")
            self.assertEqual(set(self.here()), {".rc.offloaded", "private"})
            self.assertEqual(self.status()["paths"][0]["status"], "offloaded")
            self.assertQuiet()
            self.ok("check")
            self.ok("restore", ".rc.offloaded")
            self.assertEqual(self.here(), {".rc": "two", "private": "P"})
        with self.subTest("offloaded before it was uploaded"):
            self.mkfile(".rc", "three")
            self.ok("offload", ".rc", "--now")
            self.assertEqual((set(self.here()), self.there()), ({".rc.offloaded", "private"}, {"PC/.rc": "three"}))
            self.ok("restore", ".rc")
            self.assertEqual(self.here()[".rc"], "three")
        with self.subTest("ignore"):
            self.ok("mode", ".rc", "ignore")
            self.mkfile(".rc", "four")
            self.assertQuiet()
            self.assertEqual(self.there(), {"PC/.rc": "three"})

    def test_its_own_line_goes_before_the_exclude_file(self):
        self.exclude(".*")
        self.begin()
        self.mkfile(".rc", "two")
        self.assertEqual(self.status(".rc")["paths"][0]["status"], "waiting")
        self.ok("sync")
        self.assertEqual(self.there(), {"PC/.rc": "two"})

    def test_undo(self):
        self.begin()
        self.drive_put(self.REMOTE, "two")
        self.ok("sync")
        self.ok("undo", ".rc", "--yes")
        self.assertEqual(self.here()[".rc"], "one")

    def test_what_cant_be_a_file_pair(self):
        self.mkfile("real", "R")
        self.mkfile("dir/f")
        (self.home / "link").symlink_to("real")
        self.drive_put("/my-files/dir", "a file there")
        self.drive_put("/my-files/real/f", "a folder there")
        for line, said in (
                ("~/real : /my-files/other", "~/real is a file, so it needs the same name on Drive: /my-files/real"),
                ("~/real : /my-files/real\n~/dir : /my-files/real/x", "/my-files/real/x can't be inside /my-files/real, which is a file"),
                ("~/link : /my-files/link", "~/link is a symlink, so it wasn't synced. Sync the file it leads to: ~/real"),
                ("~/dir : /my-files/dir", "~/dir is a file on one side and a folder on the other"),
                ("~/real : /my-files/real", "~/real is a file on one side and a folder on the other"),
                ("~/no/real : /my-files/new/real", "~/no/real doesn't exist"),
                ("~/gone : /my-files/dir", "~/gone doesn't exist")):
            with self.subTest(line):
                self.sync(line)
                result = self.run_ez("sync")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(said, result.stderr)
        self.drive_put("/my-files/new/real", "R")
        self.sync("~/no/real : /my-files/new/real")
        self.assertIn("~/no doesn't exist, so ~/no/real wasn't synced.", self.run_ez("sync").stderr)
        self.assertEqual(self.calls_of("upload") + self.calls_of("trash"), [])


class OffloadTests(RuleTestCase):
    def setUp(self):
        super().setUp()
        self.mkfile("School/Old/a.txt", "AAA", mtime=1_600_000_000)
        self.mkfile("School/Old/deep/b.txt", "BBBB")
        self.mkfile("School/Now/c.txt", "C")
        self.ok("sync")

    def test_files_stay_for_a_while_then_leave_a_placeholder(self):
        self.ok("offload", "School/Old")
        self.assertEqual(self.rule_lines(), ["~/School/Old : offload"])
        self.later("sync", days=1)
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")
        result = self.later("sync", days=4)
        self.assertIn("2 offloaded", result.stdout)
        self.assertEqual(self.local_names("School/Old"), ["a.txt.offloaded", "deep"])
        self.assertEqual(self.local_names("School/Old/deep"), ["b.txt.offloaded"])
        self.assertEqual(self.placeholder("School/Old/a.txt")["size"], 3)
        self.assertEqual(int((self.home / "School/Old/a.txt.offloaded").stat().st_mtime), 1_600_000_000)
        self.assertEqual(self.drive_read(f"{self.remote}/Old/a.txt"), "AAA")
        self.assertEqual(self.drive_names(f"{self.remote}/Old"), ["a.txt", "deep"])
        self.assertEqual(self.desktop_trash(), {})
        self.assertQuiet(env={"EZPROTON_CLOCK": str(5 * DAY)})
        self.assertQuiet("--full", env={"EZPROTON_CLOCK": str(5 * DAY)})
        self.assertEqual(self.drive_trash_names(), [])

    def test_now_frees_the_space_right_away(self):
        self.ok("offload", "School/Old", "--now")
        self.assertIsNone(self.read("School/Old/a.txt"))
        self.assertIsNotNone(self.placeholder("School/Old/deep/b.txt"))
        self.assertEqual(self.read("School/Now/c.txt"), "C")

    def test_now_uploads_what_drive_does_not_have_yet_first(self):
        self.mkfile("School/Old/new.txt", "NEW")
        self.mkfile("School/Old/a.txt", "edited")
        self.ok("offload", "School/Old", "--now")
        self.assertEqual(self.drive_read(f"{self.remote}/Old/new.txt"), "NEW")
        self.assertEqual(self.drive_read(f"{self.remote}/Old/a.txt"), "edited")
        self.assertEqual(self.local_names("School/Old"), ["a.txt.offloaded", "deep", "new.txt.offloaded"])

    def test_a_file_whose_upload_fails_stays(self):
        self.mkfile("School/Old/new.txt", "NEW")
        result = self.run_ez("offload", "School/Old", "--now", env={"FAKE_FAIL": "new.txt"})
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.read("School/Old/new.txt"), "NEW")

    def test_after_sets_how_long_files_stay(self):
        self.ok("offload", "School/Old", "--after", "10d")
        self.assertEqual(self.rule_lines(), ["~/School/Old : offload : 10d"])
        self.later("sync", days=9)
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")
        self.later("sync", days=11)
        self.assertIsNone(self.read("School/Old/a.txt"))

    def test_offload_after_setting(self):
        self.settings("offload-after = 1d\n")
        self.ok("offload", "School/Old")
        self.later("sync", days=1.5)
        self.assertIsNone(self.read("School/Old/a.txt"))

    def test_a_single_file_can_be_offloaded(self):
        self.ok("offload", "School/Now/c.txt", "--now")
        self.assertEqual(self.local_names("School/Now"), ["c.txt.offloaded"])
        self.assertQuiet()
        self.ok("restore", "School/Now/c.txt.offloaded")
        self.assertEqual(self.local_names("School/Now"), ["c.txt"])
        self.assertEqual(self.rule_lines(), [])

    def test_a_file_added_to_an_offloaded_folder_is_uploaded_and_leaves_later(self):
        self.ok("offload", "School/Old", "--now")
        self.ok("sync")
        self.mkfile("School/Old/notes.txt", "N")
        self.mkfile("School/Old/more/x.txt", "X")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/Old/notes.txt"), "N")
        self.assertEqual(self.drive_read(f"{self.remote}/Old/more/x.txt"), "X")
        self.assertEqual(self.read("School/Old/notes.txt"), "N")
        self.later("sync", days=4)
        self.assertIsNone(self.read("School/Old/notes.txt"))
        self.assertIsNotNone(self.placeholder("School/Old/more/x.txt"))

    def test_a_different_file_with_the_name_of_an_offloaded_one_keeps_both(self):
        self.ok("offload", "School/Old", "--now")
        self.mkfile("School/Old/a.txt", "something else")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.calls_of("download"), [])
        self.assertEqual(self.drive_read(f"{self.remote}/Old/a.txt"), "AAA")
        [copy] = [n for n in self.drive_names(f"{self.remote}/Old") if "conflict" in n]
        self.assertEqual(self.drive_read(f"{self.remote}/Old/{copy}"), "something else")
        self.assertIsNotNone(self.placeholder("School/Old/a.txt"))

    def test_deleting_here_never_deletes_an_offloaded_file_from_drive(self):
        self.ok("offload", "School/Old")
        self.ok("sync")
        os.unlink(self.home / "School/Old/a.txt")            # not offloaded yet
        self.ok("sync")
        self.assertIsNotNone(self.placeholder("School/Old/a.txt"))
        shutil.rmtree(self.home / "School/Old")
        self.ok("sync")
        self.ok("sync", "--full")
        self.assertEqual(self.drive_read(f"{self.remote}/Old/a.txt"), "AAA")
        self.assertEqual(self.drive_read(f"{self.remote}/Old/deep/b.txt"), "BBBB")
        self.assertEqual(self.drive_trash_names(), [])
        self.assertIsNotNone(self.placeholder("School/Old/deep/b.txt"))

    def test_deleting_the_folder_around_an_offloaded_one_keeps_it(self):
        self.ok("offload", "School/Old/deep", "--now")
        shutil.rmtree(self.home / "School/Old")
        self.ok("sync")
        self.assertEqual(self.drive_names(f"{self.remote}/Old"), ["deep"])
        self.assertEqual(self.drive_read(f"{self.remote}/Old/deep/b.txt"), "BBBB")

    def test_offloaded_folders_are_not_listed_every_time(self):
        self.ok("offload", "School/Old", "--now")
        self.ok("sync")
        self.clear_calls()
        self.ok("sync")
        self.assertNotIn("Old", self.listed_folders())
        self.assertNotIn("deep", self.listed_folders())
        self.drive_put(f"{self.remote}/Old/fresh.txt", "from my phone")
        self.ok("sync", "--full")
        self.assertIsNotNone(self.placeholder("School/Old/fresh.txt"))
        self.assertIsNone(self.read("School/Old/fresh.txt"))
        self.drive_trash(f"{self.remote}/Old/fresh.txt")
        self.later("sync", days=8)
        self.assertIsNone(self.placeholder("School/Old/fresh.txt"))

    def test_an_offloaded_folder_deleted_on_drive_goes_to_the_desktop_trash(self):
        self.ok("offload", "School/Old", "--now")
        self.ok("sync")
        self.drive_trash(f"{self.remote}/Old")
        self.ok("sync")
        self.assertEqual(self.local_names("School"), ["Now"])
        self.assertFalse(self.drive_exists(f"{self.remote}/Old"))

    def test_renaming_an_offloaded_folder_renames_it_on_drive_and_its_rule(self):
        self.ok("offload", "School/Old", "--now")
        self.ok("sync")
        os.rename(self.home / "School/Old", self.home / "School/Ancient")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.rule_lines(), ["~/School/Ancient : offload"])
        self.assertEqual(self.drive_read(f"{self.remote}/Ancient/deep/b.txt"), "BBBB")
        self.assertEqual(self.local_names("School/Ancient"), ["a.txt.offloaded", "deep"])
        self.assertQuiet("--full")

    def test_an_offloaded_folder_renamed_on_drive_is_renamed_here(self):
        self.ok("offload", "School/Old", "--now")
        self.ok("sync")
        self.drive_move(f"{self.remote}/Old", self.remote, "Ancient")
        self.clear_calls()
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.local_names("School/Ancient"), ["a.txt.offloaded", "deep"])
        self.assertQuiet("--full")
        self.assertEqual(self.rule_lines(), ["~/School/Ancient : offload"])

    def test_a_moved_or_deleted_placeholder_does_no_harm(self):
        self.ok("offload", "School/Old", "--now")
        os.rename(self.home / "School/Old/a.txt.offloaded", self.home / "School/Now/a.txt.offloaded")
        os.unlink(self.home / "School/Old/deep/b.txt.offloaded")
        self.ok("sync", "--full")
        self.assertEqual(self.local_names("School/Now"), ["c.txt"])
        self.assertIsNotNone(self.placeholder("School/Old/a.txt"))
        self.assertIsNotNone(self.placeholder("School/Old/deep/b.txt"))
        self.assertEqual(self.drive_names(f"{self.remote}/Now"), ["c.txt"])

    def test_a_real_file_called_offloaded_is_synced_like_any_other(self):
        self.mkfile("School/Now/list.offloaded", "my own file")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/Now/list.offloaded"), "my own file")

    def test_a_placeholder_never_replaces_a_file_in_its_way(self):
        self.mkfile("School/Old/a.txt.offloaded", "my own file")
        result = self.run_ez("offload", "School/Old/a.txt", "--now")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.read("School/Old/a.txt.offloaded"), "my own file")
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")

    def test_a_file_open_in_a_program_stays(self):
        with open(self.home / "School/Old/a.txt"):
            result = self.ok("offload", "School/Old", "--now")
        self.assertIn("1 open in a program", result.stdout)
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")
        self.assertIsNone(self.read("School/Old/deep/b.txt"))
        self.ok("sync")
        self.assertIsNone(self.read("School/Old/a.txt"))

    def test_a_file_that_differs_from_drive_stays_even_with_the_same_size_and_date(self):
        info = (self.home / "School/Old/a.txt").stat()
        (self.home / "School/Old/a.txt").write_text("XXX")
        os.utime(self.home / "School/Old/a.txt", ns=(info.st_atime_ns, info.st_mtime_ns))
        result = self.run_ez("offload", "School/Old", "--now")
        self.assertEqual(result.returncode, 2)
        self.assertIn("doesn't match the copy on Drive", result.stdout)
        self.assertEqual(self.read("School/Old/a.txt"), "XXX")

    def test_a_file_deleted_on_drive_just_before_stays(self):
        # The Drive copy goes away after planning: the hook trashes it on the second listing of Old.
        hook = (f'[ "$1" = list ] || exit 0; n=$(cat "{self.tmp}/n" 2>/dev/null || echo 0); n=$((n+1)); echo $n >"{self.tmp}/n"; '
                f'[ $n = 4 ] && {sys.executable} - <<"END"\nimport sys; sys.path.insert(0, "{HERE}")\n'
                f'from test_ezproton import FakeDrive\nwith FakeDrive("{self.drive_root}") as d:\n'
                f'    d.trash(d.resolve_live("{self.remote}/Old/a.txt"))\nEND\ntrue')
        result = self.run_ez("offload", "School/Old/a.txt", "--now", env={"FAKE_HOOK": hook.replace("= 4", "= 3")})
        self.assertEqual(self.read("School/Old/a.txt"), "AAA", result.stdout + result.stderr)
        self.assertEqual(result.returncode, 2)

    def test_losing_every_record_never_deletes(self):
        self.ok("offload", "School/Old", "--now")
        shutil.rmtree(self.state)
        self.ok("sync")
        self.assertEqual(self.drive_trash_names(), [])
        self.assertIsNone(self.read("School/Old/a.txt"))
        (self.config / "rules").unlink()
        self.ok("sync")
        self.assertEqual(self.drive_trash_names(), [])
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")
        self.assertEqual(self.local_names("School/Old"), ["a.txt", "deep"])

    def test_removing_the_rule_by_hand_brings_files_back(self):
        self.ok("offload", "School/Old", "--now")
        self.ok("sync")
        self.rules("")
        self.ok("sync")
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")
        self.assertEqual(self.local_names("School/Old/deep"), ["b.txt"])
        self.assertQuiet()

    def test_undo_after_offloading_says_how_to_get_files_back_and_stays_safe(self):
        self.ok("offload", "School/Old", "--now")
        result = self.run_ez("undo", "--yes")
        self.assertEqual(result.returncode, 2)
        self.assertIn("ezproton restore", result.stdout)
        self.assertNotIn("Old/a.txt", self.record())
        self.rules("")
        self.ok("sync")
        self.assertEqual(self.drive_trash_names(), [])
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")

    def test_preview_changes_nothing(self):
        self.ok("offload", "School/Old")
        result = self.later("preview", "--list", days=4)
        self.assertIn("free on this computer", result.stdout)
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")


class RestoreTests(RuleTestCase):
    def setUp(self):
        super().setUp()
        self.mkfile("School/Old/a.txt", "AAA")
        self.mkfile("School/Old/deep/b.txt", "BBBB")
        self.ok("sync")
        self.ok("offload", "School/Old", "--now")
        self.ok("sync")

    def test_restore_for_good(self):
        self.ok("restore", "School/Old")
        self.assertEqual(self.rule_lines(), [])
        self.assertEqual(self.local_names("School/Old"), ["a.txt", "deep"])
        self.assertEqual(self.read("School/Old/deep/b.txt"), "BBBB")
        self.assertQuiet(env={"EZPROTON_CLOCK": str(60 * DAY)})
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")

    def test_restoring_one_file_leaves_the_rest_offloaded(self):
        self.ok("restore", "School/Old/a.txt")
        self.assertEqual(sorted(self.rule_lines()), ["~/School/Old : offload", "~/School/Old/a.txt : two-way"])
        self.assertEqual(self.local_names("School/Old"), ["a.txt", "deep"])
        self.assertIsNotNone(self.placeholder("School/Old/deep/b.txt"))
        self.later("sync", days=30)
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")
        self.ok("offload", "School/Old/a.txt", "--now")
        self.assertEqual(self.rule_lines(), ["~/School/Old : offload"])
        self.assertIsNone(self.read("School/Old/a.txt"))

    def test_restoring_a_folder_includes_offloaded_folders_inside(self):
        self.ok("restore", "School/Old")
        self.ok("offload", "School/Old/deep", "--now")
        self.ok("restore", "School")
        self.assertEqual(self.rule_lines(), [])
        self.assertEqual(self.read("School/Old/deep/b.txt"), "BBBB")

    def test_restore_for_a_while(self):
        self.ok("restore", "School/Old/a.txt.offloaded", "--for", "7d")
        self.assertEqual(self.rule_lines(), ["~/School/Old : offload"])
        self.assertEqual(self.local_names("School/Old"), ["a.txt", "deep"])
        self.later("sync", days=6)
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")
        self.later("sync", days=8)
        self.assertEqual(self.local_names("School/Old"), ["a.txt.offloaded", "deep"])

    def test_edits_made_meanwhile_are_uploaded_before_it_leaves_again(self):
        self.ok("restore", "School/Old", "--for", "24h")
        self.mkfile("School/Old/a.txt", "edited while here")
        self.later("sync", days=5)
        self.assertEqual(self.drive_read(f"{self.remote}/Old/a.txt"), "edited while here")
        self.later("sync", days=5)
        self.assertIsNone(self.read("School/Old/a.txt"))
        self.assertEqual(self.drive_read(f"{self.remote}/Old/a.txt"), "edited while here")

    def test_a_file_deleted_while_it_was_here_is_not_fetched_again(self):
        self.ok("restore", "School/Old/a.txt", "--for", "7d")
        os.unlink(self.home / "School/Old/a.txt")
        self.ok("sync")
        self.assertIsNone(self.read("School/Old/a.txt"))
        self.assertIsNotNone(self.placeholder("School/Old/a.txt"))
        self.assertEqual(self.drive_read(f"{self.remote}/Old/a.txt"), "AAA")

    def test_offload_now_ends_a_temporary_download(self):
        self.ok("restore", "School/Old/a.txt", "--for", "30d")
        self.ok("offload", "School/Old", "--now")
        self.assertIsNone(self.read("School/Old/a.txt"))

    def test_a_download_that_does_not_fit_is_not_started(self):
        result = self.run_ez("restore", "School/Old", "--for", "7d", env={"EZPROTON_KEEP_FREE": str(10 ** 18)})
        self.assertEqual(result.returncode, 2)
        self.assertIn("not enough disk space", result.stdout)
        self.assertEqual(self.local_names("School/Old"), ["a.txt.offloaded", "deep"])
        self.ok("sync")   # there's room now
        self.assertEqual(self.read("School/Old/a.txt"), "AAA")

    def test_bad_times_are_refused(self):
        for args in (("restore", "School/Old", "--for", "soon"), ("offload", "School/Old", "--after"),
                     ("offload", "School/Old", "--now", "--after", "3d"), ("sync", "--for", "3d")):
            self.assertEqual(self.run_ez(*args).returncode, 1, args)


class PartialSyncTests(RuleTestCase):
    def setUp(self):
        super().setUp()
        for name in ("a", "b"):
            self.mkfile(f"School/{name}/f", name)
        self.ok("sync")
        self.clear_calls()

    def test_a_path_inside_a_pair_syncs_only_that_part(self):
        self.mkfile("School/a/new", "N")
        self.mkfile("School/b/new", "N")
        self.ok("sync", "School/a")
        self.assertEqual(self.drive_names(f"{self.remote}/a"), ["f", "new"])
        self.assertEqual(self.drive_names(f"{self.remote}/b"), ["f"])
        self.assertNotIn("b", self.listed_folders())
        self.ok("sync")
        self.assertEqual(self.drive_names(f"{self.remote}/b"), ["f", "new"])

    def test_it_deletes_and_moves_nothing(self):
        os.unlink(self.home / "School/a/f")
        self.drive_trash(f"{self.remote}/b/f")
        self.ok("sync", "School/a", "School/b")
        self.assertEqual(self.drive_read(f"{self.remote}/a/f"), "a")
        self.assertEqual(self.read("School/b/f"), "b")
        self.ok("sync")
        self.assertFalse(self.drive_exists(f"{self.remote}/a/f"))
        self.assertIsNone(self.read("School/b/f"))

    def test_a_file_moved_into_that_part_waits_for_the_full_sync(self):
        os.rename(self.home / "School/b/f", self.home / "School/a/moved")
        self.ok("sync", "School/a")
        self.assertEqual(self.transfers(), [])
        self.ok("sync")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.drive_names(f"{self.remote}/a"), ["f", "moved"])
        self.assertEqual(self.drive_names(f"{self.remote}/b"), [])

    def changed(self, *rels, code=0):
        path = self.tmp / "changed.json"
        path.write_text(json.dumps({str(self.home / "School"): dict.fromkeys(rels, False)}))
        result = self.run_ez("sync", env={"EZPROTON_CHANGED": str(path), "EZPROTON_SERVICE": "1"})
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def test_changed_folders_copy_edits_moves_and_deletions_made_here(self):
        self.mkfile("School/a/new/x/y", "Y")
        os.unlink(self.home / "School/b/f")
        self.changed("a", "a/new", "b")
        self.assertEqual(self.drive_read(f"{self.remote}/a/new/x/y"), "Y")
        self.assertEqual(self.drive_names(f"{self.remote}/b"), [])
        os.rename(self.home / "School/a", self.home / "School/z")
        self.clear_calls()
        self.changed("")
        self.assertEqual(self.transfers(), [])
        self.assertEqual(self.drive_names(self.remote), ["b", "z"])
        self.assertQuiet()

    def test_changed_folders_never_delete_here(self):
        self.drive_move(f"{self.remote}/a/f", f"{self.remote}/b", "from-a")
        self.drive_put(f"{self.remote}/a/big/one", "1")
        self.changed("a")
        self.assertEqual(self.local_names("School/a"), ["f"])
        self.ok("sync")
        self.assertEqual(self.local_names("School/a"), ["big"])
        self.assertEqual(self.local_names("School/b"), ["f", "from-a"])

    def test_an_edit_in_a_folder_that_is_gone_from_drive_is_kept(self):
        self.drive_trash(f"{self.remote}/a")
        self.mkfile("School/a/f", "edited")
        self.changed("a")
        self.assertEqual(self.drive_read(f"{self.remote}/a/f"), "edited")

    def test_runs_with_nothing_to_do_leave_the_last_record_alone(self):
        self.mkfile("School/a/new", "N")
        self.changed("a")
        self.changed("a")
        self.assertIn("1 file uploaded", self.ok("last").stdout)
        self.ok("undo", "--yes")
        self.assertEqual(self.drive_names(f"{self.remote}/a"), ["f"])


class AbsentRuleTests(RuleTestCase):
    """Rules for something that's not on this computer, when the folder around it is moved."""

    def setUp(self):
        super().setUp()
        self.mkfile("School/b/in/p", "P")
        self.mkfile("School/b/f", "F")
        self.ok("sync")

    def assertFollowed(self, *expected):
        self.assertEqual([line.split(" : ")[:2] for line in self.rule_lines()], [list(pair) for pair in expected])
        self.assertEqual(self.drive_trash_names(), [])
        self.assertIn("nothing to do", self.ok("sync", "--full").stdout)

    def test_an_offloaded_file_stays_offloaded(self):
        self.ok("offload", "~/School/b/in/p", "--now")
        os.rename(self.home / "School/b", self.home / "School/here")
        self.ok("sync")
        self.assertFollowed(("~/School/here/in/p", "offload"))
        self.assertEqual(self.local_names("School/here/in"), ["p.offloaded"])
        self.drive_move(f"{self.remote}/here", self.remote, "there")
        self.ok("sync")
        self.ok("sync")
        self.assertFollowed(("~/School/there/in/p", "offload"))
        self.assertEqual(self.local_names("School/there/in"), ["p.offloaded"])
        self.assertEqual(self.drive_read(f"{self.remote}/there/in/p"), "P")

    def test_deleted_here_before_the_folder_around_it_is_moved(self):
        for nested in (False, True):
            with self.subTest(nested=nested):
                self.ok("mode", "~/School/b/in", "upload")
                if nested:
                    self.ok("offload", "~/School/b/in/p")
                self.ok("sync")
                shutil.rmtree(self.home / "School/b/in")
                os.rename(self.home / "School/b", self.home / "School/c")
                self.ok("sync", "--full")
                self.assertEqual(self.drive_read(f"{self.remote}/c/in/p"), "P")
                self.assertFollowed(("~/School/c/in", "upload"), *[("~/School/c/in/p", "offload")] * nested)
            self.tearDown()
            self.setUp()

    def test_a_rule_that_cant_follow_doesnt_delete_anything(self):
        self.ok("mode", "~/School/b/in", "upload")
        self.ok("sync")
        shutil.rmtree(self.home / "School/b/in")
        os.rename(self.home / "School/b", self.home / "School/c")
        self.rules("~/School/b/in : upload", "~/School/c/in : two-way")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/c/in/p"), "P")
        self.assertEqual(self.drive_trash_names(), [])

    def test_a_file_that_leaves_a_folder_inside_an_offloaded_one(self):
        self.ok("offload", "~/School/b", "--now")
        self.ok("restore", "~/School/b/in")
        self.ok("sync", "--full")
        self.assertEqual(self.local_names("School/b/in"), ["p"])
        os.rename(self.home / "School/b/in/p", self.home / "School/p")
        self.ok("sync")
        self.assertEqual(self.drive_read(f"{self.remote}/p"), "P")
        self.assertEqual(self.drive_names(f"{self.remote}/b/in"), [])
        self.ok("undo", "--yes")
        self.assertEqual(self.drive_read(f"{self.remote}/b/in/p"), "P")


class RandomTests(RuleTestCase):
    """Random changes on both sides, random rules, random kinds of sync: whatever happens, no
    content may disappear. EZPROTON_RANDOM=50 tries more seeds."""

    FOLDERS = ("", "a", "a/in", "b", "b/in", "c")

    def contents(self):
        """(contents here, in the desktop trash, live on Drive, anywhere on Drive)"""
        here = {p.read_text() for folder in ("School", "Inner") for p in (self.home / folder).rglob("*")
                if p.is_file() and not (p.name.endswith(".offloaded") and "ezproton" in p.read_text())}
        trash = {p.read_text() for p in (self.trash / "files").rglob("*") if p.is_file()}
        with self.drive() as d:
            files = [n for n in d.nodes() if n["type"] == "file"]
            live = {d.content(n).decode() for n in files if d.is_live(n)}
            ever = {(d.root / "blobs" / r["sha1"]).read_text() for n in files for r in n["revisions"]}
        return here, trash, live, ever

    def offloaded(self):
        """Contents on Drive in places that are offloaded."""
        modes = {}
        for line in self.rule_lines():
            path, mode = line.split(" : ")[:2]
            modes[path.replace("~/School", self.remote)] = mode
        for line in (self.config / "sync").read_text().splitlines()[1:]:
            modes[line.split(" : ")[1]] = "a pair of its own"
        found = set()
        with self.drive() as d:
            for node in d.nodes():
                if node["type"] == "file" and d.is_live(node):
                    path = d.path_of(node)
                    while path not in modes and path != "/":
                        path = os.path.dirname(path)
                    if modes.get(path) == "offload":
                        found.add(d.content(node).decode())
        return found

    def reported(self, since):
        """(the folders the service would sync because of Drive's events, the last event)"""
        with self.drive() as d, mock.patch.dict(os.environ, self.env):
            ez, events = load_ezproton(), d.db["events"]
            nodes = [d.to_json(d.db["nodes"][uid]) for uid in dict.fromkeys(events[since:])]
            root = d.resolve_live(self.remote)
            drive = types.SimpleNamespace(info=lambda path: root and d.to_json(root))
            return ez.changed_folders(drive, ez.load_config().pairs, nodes), len(events)

    def play(self, seed):
        pick = random.Random(seed)
        event = 0
        school, day, log = self.home / "School", 0, []
        serial = iter(range(10 ** 6))
        tops = [school]
        if seed % 3 == 2:
            tops.append(self.home / "Inner")
            tops[1].mkdir()
            self.sync(f"~/School : {self.remote}", f"~/Inner : {self.remote}/{pick.choice(('a/in', 'b/in/deep', 'c'))}")
            self.settings(f"autolink = {pick.choice(('on', 'off'))}\n")

        def content():
            return f"{seed}-{next(serial)}" + "." * pick.randint(0, 9)

        def local(kind):
            found = [p for top in tops for p in top.rglob("*") if p.is_dir() == (kind == "dir") and not p.is_symlink()]
            return pick.choice(sorted(found)) if found else None

        def on_drive(kind):
            with self.drive() as d:
                root = d.resolve_live(self.remote)
                found = [d.path_of(n) for n in (d.descendants(root) if root else []) if n["type"] == kind and d.is_live(n)]
            return pick.choice(sorted(found)) if found else None

        def change():
            what = pick.choice(("write", "write", "edit", "delete", "rename", "rmdir", "mvdir", "put", "put", "revise",
                                "trash", "trashdir", "dmove", "dmovedir", "rule", "rule", "offload", "restore"))
            name = f"{pick.choice('mnopq')}{pick.randint(1, 3)}"
            folder, top = pick.choice(self.FOLDERS), pick.choice(tops)
            path = None
            if what == "write":
                path = top / folder / name
                if not path.exists() and not any(p.is_file() for p in path.parents if p != top and top in p.parents):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(content())
            elif what in ("edit", "delete", "rename"):
                path = local("file")
                if path and what == "edit" and not path.name.endswith(".offloaded"):
                    path.write_text(content())
                elif path and what == "delete":
                    path.unlink()
                elif path and what == "rename" and (top / folder).is_dir() and not (top / folder / path.name).exists():
                    os.rename(path, top / folder / path.name)
            elif what in ("rmdir", "mvdir"):
                path = local("dir")
                if path and what == "rmdir":
                    shutil.rmtree(path)
                elif path and not (top / name).exists():
                    os.rename(path, top / name)
            elif what == "put":
                path = f"{self.remote}/{folder}/{name}".replace("//", "/")
                with self.drive() as d:
                    node = d.resolve_live(path)
                if node is None:
                    self.drive_put(path, content())
            elif what in ("revise", "trash", "dmove"):
                path = on_drive("file")
                if path and what == "revise":
                    self.drive_put(path, content())
                elif path and what == "trash":
                    self.drive_trash(path)
                elif path and not self.drive_exists(f"{self.remote}/{name}"):
                    self.drive_move(path, self.remote, name)
            elif what in ("trashdir", "dmovedir"):
                path = on_drive("folder")
                if path and what == "trashdir":
                    self.drive_trash(path)
                elif path and not self.drive_exists(f"{self.remote}/{name}"):
                    self.drive_move(path, self.remote, name)
            else:
                path = local(pick.choice(("dir", "dir", "file")))
                if path and what == "rule":
                    what = pick.choice((("upload",), ("upload", "delete"), ("download",), ("download", "delete"),
                                        ("ignore",), ("two-way",), ("default",)))
                    self.run_ez("mode", str(path), *what)
                elif path and what == "offload":
                    self.run_ez("offload", str(path))
                elif path:
                    run("restore", str(path), *pick.choice(((), ("--for", "2d"))))
            log.append(f"{what} {path} {folder}/{name}")

        def run(*args, **env):
            before_here, before_trash, before_live, _ = self.contents()
            offloaded = self.offloaded() - before_here
            result = self.run_ez(*args, env=dict(env, EZPROTON_CLOCK=str(day * DAY)))
            log.append(f"{args} -> {result.returncode} {result.stdout.strip()} {result.stderr.strip()[-300:]}")
            story = f"seed {seed}:\n" + "\n".join(log[-25:])
            self.assertIn(result.returncode, (0, 1, 2), story)
            self.assertNotIn("unexpected", result.stderr, story)
            here, trash, live, ever = self.contents()
            self.assertEqual((before_here | before_trash) - here - trash - live, set(), "lost from here; " + story)
            self.assertEqual(before_live - ever, set(), "lost from Drive; " + story)
            with self.drive() as d:   # in a live file, if only as an older version
                kept = {(d.root / "blobs" / r["sha1"]).read_text() for n in d.nodes() if d.is_live(n) for r in n["revisions"]}
            self.assertEqual(offloaded - kept, set(), "offloaded, but trashed on Drive; " + story)
            with self.drive() as d:
                self.assertFalse([n for n in d.nodes() if n["name"].endswith(".offloaded")], "a placeholder on Drive; " + story)
            return result

        for _ in range(14):
            for _ in range(pick.randint(1, 4)):
                change()
            day += pick.choice((0, 0, 1, 4, 9))
            how = pick.choice(("sync", "sync", "full", "part", "changed", "reported", "reported", "now"))
            part = local("dir")
            if how == "part" and part:
                run("sync", str(part))
            elif how == "now" and part:
                run("offload", str(part), "--now")
            elif how in ("changed", "reported"):
                folders = [str(p.relative_to(school)) for p in school.rglob("*") if p.is_dir() and not p.is_symlink()] + [""]
                changed = dict.fromkeys(pick.sample(folders, len(folders) // 2 + 1), False)
                if how == "reported":
                    folders, event = self.reported(event)
                    changed.update(dict.fromkeys(folders.get(str(school), ()), True))
                log.append(f"{how} {changed}")
                (self.tmp / "changed.json").write_text(json.dumps({str(school): changed}))
                run("sync", "--yes", EZPROTON_CHANGED=str(self.tmp / "changed.json"), EZPROTON_SERVICE="1")
            else:
                run("sync", "--yes", *(["--full"] if how == "full" else []))
        # Left alone, it comes to rest.
        for _ in range(3):
            run("sync", "--yes", "--full")
        self.clear_calls()
        run("sync", "--yes", "--full")
        self.assertEqual(self.transfers() + self.move_calls() + self.calls_of("trash"), [], f"seed {seed}:\n" + "\n".join(log))

    def test_nothing_is_ever_lost(self):
        seeds = os.environ.get("EZPROTON_RANDOM") or "2"
        for seed in range(int(seeds)) if ":" not in seeds else range(*map(int, seeds.split(":"))):
            with self.subTest(seed=seed):
                self.play(seed)
            self.tearDown()
            self.setUp()

    def change_here(self, pick, text):
        """One random change on this computer. Returns what it was."""
        school = self.home / "School"
        items = sorted(school.rglob("*"))
        path, folder = pick.choice(items or [school]), pick.choice([school] + [p for p in items if p.is_dir()])
        target = folder / f"{'folder' if path.is_dir() else 'file'}{pick.randint(1, 3)}"
        what = pick.choice(("write", "write", "delete", "move", "move"))
        if what == "write":
            target = folder / pick.choice(("", "folder1", "folder2")) / f"file{pick.randint(1, 3)}"
            target.parent.mkdir(exist_ok=True)
            target.write_text(text)
        elif what == "delete" and len(items) > 4:
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        elif what == "move" and not target.exists() and path != folder and path not in folder.parents:
            os.rename(path, target)
        return f"{what} {path} {target}"

    def test_a_full_sync_finds_nothing_that_catching_up_didnt(self):
        """What changed on Drive is reported, and what changed here is found in the records."""
        for seed in range(int(os.environ.get("EZPROTON_RANDOM_REPORTS") or 1)):
            pick, log, event = random.Random(seed), [f"seed {seed}"], 0
            for folder in self.FOLDERS:
                self.drive_put(f"{self.remote}/{folder}/file1", folder)
            self.ok("sync")
            for step in range(12):
                here = pick.random() < 0.5
                for change in range(pick.randint(1, 4)):
                    if here:
                        log.append(self.change_here(pick, f"{seed} {step} {change}"))
                        continue
                    with self.drive() as d:
                        nodes = [(d.path_of(n), n["type"]) for n in d.descendants(d.resolve_live(self.remote)) if d.is_live(n)]
                    path, kind = pick.choice(nodes or [(self.remote, "folder")])
                    folder = pick.choice([self.remote] + [path for path, kind in nodes if kind == "folder"])
                    target = f"{folder}/{kind}{pick.randint(1, 3)}"
                    what = pick.choice(("put", "put", "trash", "move", "move"))
                    if what == "put":
                        target = f"{folder}/{pick.choice(('', 'folder1/', 'folder2/'))}file{pick.randint(1, 3)}"
                        self.drive_put(target, f"{seed} {step} {change}")
                    elif what == "trash" and len(nodes) > 4:
                        self.drive_trash(path)
                    elif what == "move" and not self.drive_exists(target) and not f"{folder}/".startswith(f"{path}/"):
                        self.drive_move(path, folder, os.path.basename(target))
                    log.append(f"{what} {path} {target}")
                folders, event = self.reported(event)
                log.append(str(folders))
                (self.tmp / "changed.json").write_text(
                    json.dumps({str(self.home / "School"): {
                        "/": False, **dict.fromkeys(folders.get(str(self.home / "School"), ()), True)}}))
                log.append(self.ok("sync", env={"EZPROTON_CHANGED": str(self.tmp / "changed.json")}).stdout)
                left = self.ok("preview").stdout
                self.assertIn("nothing to do", left, "\n".join(log) + left)
            self.tearDown()
            self.setUp()


class StatusTests(RuleTestCase):
    def test_status_of_everything_and_of_one_path(self):
        self.mkfile("School/Old/a.txt", "AAA")
        self.mkfile("School/Soon/b.txt", "BB")
        self.mkfile("School/vm/disk", "D")
        self.ok("sync")
        self.ok("offload", "School/Old", "--now")
        self.ok("offload", "School/Soon")
        self.ok("mode", "School/vm", "ignore")
        self.mkfile("School/new.txt", "N")
        self.clear_calls()
        status = self.status()
        self.assertEqual(self.calls(), [])
        [pair] = status["paths"]
        self.assertEqual((pair["status"], pair["waiting_files"], pair["offloaded_files"], pair["files"]),
                         ("waiting", 1, 1, 2))
        self.assertEqual({os.path.basename(r["path"]): r["status"] for r in pair["rules"]},
                         {"Old": "offloaded", "Soon": "leaving", "vm": "ignored"})
        self.assertFalse(status["service"]["running"])
        [one] = self.status("School/Old/a.txt.offloaded")["paths"]
        self.assertEqual((one["path"], one["status"], one["offloaded_bytes"], one["mode"]),
                         (str(self.home / "School/Old/a.txt"), "offloaded", 3, "offload"))
        text = self.ok("status").stdout
        self.assertIn("1 on Drive only, 3 B", text)
        self.assertIn("the first in 3 days", text)


class ServiceTestCase(RuleTestCase):
    service = None

    def tearDown(self):
        self.stop()
        try:
            os.kill(int((self.home / "service-pid").read_text()), 15)   # see fake_systemd
        except (OSError, ValueError):
            pass
        super().tearDown()

    def start(self, **env):
        self.service = subprocess.Popen([sys.executable, str(EZPROTON), "service"], env=dict(self.env, **env),
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait(lambda: (self.service_state() or {}).get("last_ok"), "the first full sync")
        self.wait(lambda: self.service_state()["state"] != "syncing", "the service to be idle")

    def stop(self):
        if self.service:
            self.service.terminate()
            out, _ = self.service.communicate(timeout=30)
            code, self.service = self.service.returncode, None
            return code, out

    def service_state(self):
        try:
            return json.loads((self.state / "service.json").read_text())
        except (OSError, ValueError):
            return None

    def wait(self, check, what, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if check():
                return
            time.sleep(0.1)
        log = self.state / "service.log"
        self.fail(f"waited too long for {what}: {self.service_state()}\n{log.read_text() if log.exists() else ''}")


class ServiceTests(ServiceTestCase):
    def setUp(self):
        super().setUp()
        self.env["EZPROTON_SETTLE"] = "0.3"
        self.mkfile("School/a/f", "F")
        self.mkfile("School/Old/o", "O")
        self.ok("sync")

    def fake_systemd(self):
        """systemctl that starts and stops the service the way systemd would."""
        fake = self.tmp / "bin" / "systemctl"
        fake.write_text(f"""#!/bin/sh
echo "$*" >>"$HOME/systemctl-calls"
[ -e "$HOME/no-unit" ] && {{ echo "Failed to enable unit: Unit ezproton.service does not exist" >&2; exit 1; }}
if [ "$2" = enable ]; then
    setsid "{sys.executable}" "{EZPROTON}" service >/dev/null 2>&1 </dev/null & echo $! >"$HOME/service-pid"
else
    kill "$(cat "$HOME/service-pid")"; while [ "$(jq -r .state "$HOME/.local/state/ezproton/service.json")" != off ]; do sleep 0.1; done; sleep 0.3
fi
""".replace('$(jq -r .state "$HOME/.local/state/ezproton/service.json")',
            '$(sed -n \'s/.*"state": "\\([a-z]*\\)".*/\\1/p\' "$HOME/.local/state/ezproton/service.json")'))
        fake.chmod(0o755)

    def test_turning_it_on_and_off(self):
        self.fake_systemd()
        self.assertIn("is on", self.ok("service", "on").stdout)
        self.wait(lambda: (self.service_state() or {}).get("state") == "idle" and self.service_state()["last_ok"], "the first sync")
        self.ok("pause")
        self.wait(lambda: self.service_state()["state"] == "paused", "the pause")
        # Changed here, and not synced yet.
        self.mkfile("School/a/new", "N")
        self.wait(lambda: self.service_state()["pending"], "the change to be noticed")
        result = self.run_ez("service", "off")
        self.assertEqual(result.returncode, 1)
        self.assertIn("waiting to be synced (it's paused)", result.stderr)
        self.assertNotIn("disable", (self.home / "systemctl-calls").read_text())
        self.ok("resume")
        self.wait(lambda: self.drive_exists("/my-files/School/a/new") and not self.service_state()["pending"]
                  and self.service_state()["state"] == "idle", "the change to be synced")
        # While any run is busy, also one started by hand.
        with open(self.state / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = self.run_ez("service", "off")
            self.assertEqual(result.returncode, 1)
            self.assertIn("a sync is running", result.stderr)
        # A pause with nothing to do ends by itself, too.
        self.ok("pause")
        self.wait(lambda: self.service_state()["state"] == "paused", "the pause")
        self.ok("resume")
        self.wait(lambda: self.service_state()["state"] == "idle", "the end of the pause")
        self.assertIn("is off", self.ok("service", "off").stdout)
        self.assertFalse(json.loads(self.ok("status", "--json").stdout)["service"]["running"])

    def pause_during(self, step, **env):
        """Pause while the service's sync is at this step; returns how long stopping it took."""
        def progress():
            return json.loads((self.state / "progress.json").read_text())
        self.service = subprocess.Popen([sys.executable, str(EZPROTON), "service"], env=dict(self.env, **env),
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait(lambda: progress().get("step") == step, step)
        if step == "Uploading":
            self.wait(lambda: (self.drive_root / "upload-started").exists(), "the upload to start")
        started = time.time()
        self.ok("pause")
        self.wait(lambda: self.service_state()["state"] == "paused", "the pause")
        return time.time() - started

    def test_a_pause_stops_a_check(self):
        for n in range(20):
            self.drive_put(f"/my-files/School/many/{n}/f", "x")
        # All of it would take over 20 s.
        self.assertLess(self.pause_during("Listing Drive", FAKE_LIST_DELAY="1", EZPROTON_LIST_WORKERS="1"), 8)
        self.assertFalse((self.home / "School/many").exists())

    def test_a_pause_stops_an_upload(self):
        self.mkfile("School/big", "B" * 1000)
        self.mkfile("School/a/big", "C" * 1000)
        self.assertLess(self.pause_during("Uploading", FAKE_UPLOAD_WAIT="60"), 10)
        self.assertIn("upload", (self.drive_root / "cancelled.log").read_text())
        self.assertFalse(self.drive_exists("/my-files/School/big"))
        self.stop()
        self.ok("resume")
        self.start()
        self.assertEqual(self.drive_read("/my-files/School/big"), "B" * 1000)
        self.assertEqual(self.drive_read("/my-files/School/a/big"), "C" * 1000)

    def test_a_pause_does_not_stop_what_was_asked_for(self):
        self.ok("offload", "~/School/Old", "--now")
        self.ok("pause")
        self.service = subprocess.Popen([sys.executable, str(EZPROTON), "service"], env=self.env,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait(lambda: (self.service_state() or {}).get("state") == "paused", "the pause")
        self.ok("restore", "~/School/Old")
        self.wait(lambda: (self.home / "School/Old/o").exists(), "the file")

    def test_it_waits_for_the_first_folder(self):
        config = (self.config / "sync").read_text()
        (self.config / "sync").unlink()
        self.fake_systemd()
        self.assertRegex(self.ok("service", "on").stdout, "is on.*\nNothing to sync yet")
        self.wait(lambda: (self.service_state() or {}).get("state") == "idle", "the service to start")
        self.mkfile("School/a/new", "N")
        editor = self.tmp / "editor"
        editor.write_text(f"#!/bin/sh\ncat >\"$1\" <<'END'\n{config}\nEND\n")
        editor.chmod(0o755)
        self.env["VISUAL"] = str(editor)
        self.assertIn("starts syncing now", self.ok("edit", "sync").stdout)
        self.wait(lambda: self.drive_exists("/my-files/School/a/new"), "the first sync")
        self.assertNotIn("starts syncing", self.ok("edit", "sync").stdout)
        self.wait(lambda: self.service_state()["state"] == "idle" and not self.service_state()["pending"], "the service to be idle")
        self.ok("service", "off")

    def test_turning_it_on_can_fail(self):
        self.fake_systemd()
        (self.home / "no-unit").touch()
        result = self.run_ez("service", "on")
        self.assertEqual(result.returncode, 1)
        self.assertIn("does not exist", result.stderr)
        self.assertEqual(self.run_ez("service", "maybe").returncode, 1)

    def test_names_this_computer_cannot_hold_are_no_alarm(self):
        self.drive_put(f"/my-files/School/{LONG_NAME}", "x")
        self.assertEqual(self.run_ez("sync").returncode, 2)
        self.start()
        self.assertEqual(self.service_state()["state"], "idle")
        self.stop()
        self.env["FAKE_FAIL"] = "bad"
        self.mkfile("School/bad", "B")
        self.start()
        self.wait(lambda: self.service_state()["state"] == "attention", "the warning")

    def test_status_shows_what_the_service_is_doing(self):
        self.start()
        self.assertRegex(self.ok("status").stdout, r"Service:\S* idle")
        self.ok("pause")
        self.wait(lambda: self.service_state()["state"] == "paused", "the pause")
        self.assertRegex(self.ok("status").stdout, r"Service:\S* paused\n  Until you resume it\.")

    def test_a_broken_config_is_reported_until_its_fixed(self):
        self.start()
        good = (self.config / "sync").read_text()
        self.sync("School : nowhere")
        self.wait(lambda: self.service_state()["state"] == "attention", "the warning")
        self.assertIn("The config has problems", self.service_state()["message"])
        self.write_config("sync", good)
        self.mkfile("School/a/new", "N")
        self.wait(lambda: self.drive_read(f"{self.remote}/a/new") == "N", "a new file")
        self.wait(lambda: self.service_state()["state"] == "idle", "the service to be idle")

    def test_changes_here_are_synced_by_themselves(self):
        self.start()
        self.mkfile("School/a/new", "N")
        self.mkfile("School/b/c/d", "D")
        self.wait(lambda: self.drive_read(f"{self.remote}/a/new") == "N", "a new file")
        self.wait(lambda: self.drive_read(f"{self.remote}/b/c/d") == "D", "a new folder")
        self.mkfile("School/b/c/e", "E")
        self.wait(lambda: self.drive_read(f"{self.remote}/b/c/e") == "E", "a file in the new folder")
        os.rename(self.home / "School/b", self.home / "School/z")
        self.wait(lambda: self.drive_exists(f"{self.remote}/z/c/e"), "a rename")
        self.mkfile("School/z/c/g", "G")
        self.wait(lambda: self.drive_read(f"{self.remote}/z/c/g") == "G", "a file in the renamed folder")
        os.unlink(self.home / "School/a/new")
        self.wait(lambda: not self.drive_exists(f"{self.remote}/a/new"), "a deletion")
        self.assertEqual(self.stop()[0], 0)
        self.assertEqual(self.service_state()["state"], "off")

    def test_offload_and_restore_are_handed_over(self):
        self.start()
        result = self.ok("offload", "School/Old", "--now")
        self.assertIn("The service is on it", result.stdout)
        self.wait(lambda: self.local_names("School/Old") == ["o.offloaded"], "offloading")
        self.ok("restore", "School/Old/o.offloaded", "--for", "24h")
        self.wait(lambda: self.local_names("School/Old") == ["o"], "restoring")
        self.assertTrue(self.status()["service"]["running"])

    def test_paused_it_only_does_what_is_asked(self):
        self.start()
        self.ok("pause")
        self.wait(lambda: self.service_state()["state"] == "paused", "the pause")
        self.mkfile("School/a/new", "N")
        self.ok("offload", "School/Old", "--now")
        self.wait(lambda: self.local_names("School/Old") == ["o.offloaded"], "offloading")
        time.sleep(1)
        self.assertFalse(self.drive_exists(f"{self.remote}/a/new"))
        self.ok("resume")
        self.wait(lambda: self.drive_exists(f"{self.remote}/a/new"), "the waiting file")

    def test_too_many_deletions_wait_for_you(self):
        self.settings("delete-limit = 1\n")
        for name in "xyz":
            self.mkfile(f"School/many/{name}", name)
        self.ok("sync")
        self.start()
        for name in "xyz":
            os.unlink(self.home / f"School/many/{name}")
        self.wait(lambda: "would delete" in self.service_state()["message"], "the warning")
        self.assertEqual(self.drive_names(f"{self.remote}/many"), ["x", "y", "z"])

    def test_a_request_goes_before_a_long_check(self):
        self.ok("offload", "School/Old", "--now")
        self.ok("sync")
        self.service = subprocess.Popen([sys.executable, str(EZPROTON), "service"],
                                        env=dict(self.env, FAKE_LIST_DELAY="2", EZPROTON_LIST_WORKERS="1"),
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait(lambda: json.loads((self.state / "progress.json").read_text()).get("step"), "the check to start")
        self.ok("restore", "School/Old")
        self.wait(lambda: self.read("School/Old/o") == "O", "restoring")
        self.wait(lambda: self.service_state()["last_ok"], "the check, started again")

    def test_one_service_at_a_time_and_errors_are_shown(self):
        self.start()
        self.assertIn("already running", self.run_ez("service").stderr)
        self.stop()
        self.service = subprocess.Popen([sys.executable, str(EZPROTON), "service"], env=dict(self.env, FAKE_OFFLINE="1"),
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait(lambda: self.service_state()["state"] == "attention", "the problem to show")
        self.clear_calls()
        time.sleep(1.5)
        self.assertEqual(self.calls(), [])   # it waits before trying again


class UnitTests(unittest.TestCase):
    def test_the_service_finds_programs_installed_for_one_user(self):
        # ezproton can be installed for everyone, and ezproton-drive with --user.
        unit = (HERE.parent / "ezproton.service").read_text()
        path = re.search(r"^Environment=PATH=(.*)$", unit, re.M)[1].split(":")
        self.assertEqual(path[0], "@BIN@")
        self.assertIn("%h/.local/bin", path)


class DriveReportsTests(ServiceTestCase):
    """ezproton-drive tells the service what changed on Drive (issue #24)."""

    def setUp(self):
        super().setUp()
        self.env.update(EZPROTON_SETTLE="0.2", EZPROTON_ASK_EVERY="0.3", FAKE_FORGETS=str(self.tmp / "forget"))
        for name in ("a/f", "a/g", "b/sub/deep", "c/other"):
            self.mkfile(f"School/{name}", name)
        self.ok("sync")

    def asked(self):
        log = self.drive_root / "asked.log"
        return log.read_text().split() if log.exists() else []

    def settle(self):
        """Wait until the service knows everything and has nothing left to do."""
        quiet = time.time()
        end = quiet + 30
        while time.time() - quiet < 1.5:
            self.assertLess(time.time(), end, "never quiet")
            with self.drive() as d:
                known = self.asked()[-1:] == [str(len(d.db["events"]))]
            if not known or self.service_state()["state"] == "syncing" or self.service_state()["pending"]:
                quiet = time.time()
            time.sleep(0.05)

    def change(self, work):
        with self.drive() as d:
            work(d, lambda rel: d.resolve_live(f"{self.remote}/{rel}" if rel else self.remote))

    def files(self):
        return {str(p.relative_to(self.home / "School")): p.read_text()
                for p in (self.home / "School").rglob("*") if p.is_file()}

    def test_only_the_folders_that_changed_are_looked_at(self):
        self.start()
        self.settle()
        self.clear_calls()
        self.drive_put(f"{self.remote}/a/new", "N")
        self.drive_put(f"{self.remote}/a/f", "changed")
        self.settle()
        self.assertEqual((self.read("School/a/new"), self.read("School/a/f")), ("N", "changed"))
        self.assertEqual(set(self.listed_folders()), {"School", "a"})

    def test_names_that_cant_be_decrypted_are_left_alone(self):
        self.env["FAKE_SECRET"] = "[fs]*"   # a/f, and the folder b/sub
        before = self.files()
        self.start()
        self.settle()
        self.drive_put(f"{self.remote}/a/new", "N")
        self.drive_put(f"{self.remote}/b/new", "N")
        self.change(lambda d, find: d.trash(find("a/g")))
        self.settle()
        del before["a/g"]
        self.assertEqual(self.files(), {**before, "a/new": "N", "b/new": "N"})

    def test_what_ezproton_did_itself_causes_nothing(self):
        self.start()
        self.settle()
        self.mkfile("School/a/mine", "M")
        self.mkfile("School/new/sub/mine", "M")
        (self.home / "School/a/g").unlink()
        self.wait(lambda: self.drive_exists(f"{self.remote}/new/sub/mine")
                  and not self.drive_exists(f"{self.remote}/a/g"), "the changes to be synced")
        self.wait(lambda: self.service_state()["state"] == "idle" and not self.service_state()["pending"], "the end")
        self.clear_calls()
        self.settle()
        self.assertEqual(self.calls_of("list"), [])

    def test_new_moved_replaced_and_deleted_folders(self):
        self.start()
        self.settle()
        inode = (self.home / "School/b/sub/deep").stat().st_ino

        def work(d, at):
            at("b")["name"] = "renamed"
            at("a/f")["parent"] = at("c")["uid"]
            d.trash(at("c/other"))
        self.change(work)
        self.drive_put(f"{self.remote}/x/y/z", "Z")
        self.settle()
        expected = {"renamed/sub/deep": "b/sub/deep", "a/g": "a/g", "c/f": "a/f", "x/y/z": "Z"}
        self.assertEqual(self.files(), expected)
        self.assertEqual((self.home / "School/renamed/sub/deep").stat().st_ino, inode)   # moved, not downloaded

        self.drive_trash(f"{self.remote}/x")
        self.drive_put(f"{self.remote}/x/y/other", "O")
        self.settle()
        self.assertEqual(self.files(), {**{k: v for k, v in expected.items() if k != "x/y/z"}, "x/y/other": "O"})

        self.drive_trash(f"{self.remote}/renamed")
        self.change(lambda d, at: at("x/y").update(parent="ROOT"))   # out of the pair
        self.settle()
        self.assertEqual(self.files(), {"a/g": "a/g", "c/f": "a/f"})
        # And the records are right: a full sync has nothing to do.
        self.stop()
        self.assertIn("nothing to do", self.ok("preview").stdout)

    def test_deleted_for_good(self):
        self.start()
        self.settle()
        with self.drive() as d:
            for node in [d.resolve_live(f"{self.remote}/{rel}") for rel in ("a/f", "b", "b/sub", "b/sub/deep")]:
                del d.db["nodes"][node["uid"]]
        self.settle()
        self.assertEqual(self.files(), {"a/g": "a/g", "c/other": "c/other"})

    def test_a_change_here_never_deletes_what_drive_didnt_report(self):
        """Something missing from a folder that changed here may have been moved."""
        self.start(EZPROTON_ASK_EVERY="1000")
        self.change(lambda d, at: at("a/f").update(parent=at("c")["uid"]))
        self.mkfile("School/a/here", "H")
        self.wait(lambda: self.drive_exists(f"{self.remote}/a/here"), "the change here")
        self.wait(lambda: self.service_state()["state"] == "idle", "the end")
        self.assertEqual(self.read("School/a/f"), "a/f")

    def test_everything_is_looked_at_when_the_events_dont_go_back_far_enough(self):
        self.start()
        self.settle()
        (self.tmp / "forget").touch()
        self.drive_put(f"{self.remote}/b/sub/new", "N")
        self.wait(lambda: (self.home / "School/b/sub/new").exists(), "the change")
        self.assertFalse((self.tmp / "forget").exists())
        self.assertIn("c", self.listed_folders())

    def test_a_pause_also_stops_the_questions(self):
        self.start()
        self.settle()
        self.ok("pause")
        self.wait(lambda: self.service_state()["state"] == "paused", "the pause")
        time.sleep(0.5)
        before = len(self.asked())
        self.drive_put(f"{self.remote}/a/new", "N")
        time.sleep(1.5)
        self.assertEqual(len(self.asked()), before)
        self.ok("resume")
        self.wait(lambda: (self.home / "School/a/new").exists(), "the change", 90)

    def restart(self, meanwhile=lambda: None, **env):
        """Stop the service, do something, and start it again. Returns the folders it listed."""
        self.settle()
        before = len(self.asked())
        self.stop()
        meanwhile()
        self.clear_calls()
        self.start(**env)
        self.wait(lambda: len(self.asked()) > before, "the first question")
        self.settle()
        return set(self.listed_folders())

    def test_after_a_restart_it_goes_on_where_it_was(self):
        self.start()
        self.assertEqual(self.restart(), {"School"})

        def meanwhile():
            self.drive_put(f"{self.remote}/a/there", "T")
            self.change(lambda d, at: at("b/sub/deep").update(name="deeper"))
            self.mkfile("School/a/f", "edited")
            self.mkfile("School/new/here", "H")
            (self.home / "School/a/g").unlink()
        self.assertNotIn("c", self.restart(meanwhile))
        self.assertEqual(self.files(), {"a/f": "edited", "a/there": "T", "new/here": "H", "b/sub/deeper": "b/sub/deep",
                                        "c/other": "c/other"})
        self.assertEqual(self.drive_read(f"{self.remote}/a/f"), "edited")
        self.assertEqual(self.drive_read(f"{self.remote}/new/here"), "H")
        self.assertFalse(self.drive_exists(f"{self.remote}/a/g"))
        self.stop()
        self.assertIn("nothing to do", self.ok("preview").stdout)

    def test_after_a_restart_it_looks_through_everything_if_it_has_to(self):
        self.start()
        everything = {"School", "a", "b", "sub", "c"}
        with self.subTest("the config changed"):
            self.assertEqual(self.restart(lambda: self.write_config("exclude", "*.iso\n")), everything)
        with self.subTest("the record is gone"):
            self.assertEqual(self.restart(lambda: next((self.state / "sync").glob("*.json")).unlink()), everything)
        with self.subTest("the events don't go back far enough"):
            self.assertEqual(self.restart((self.tmp / "forget").touch), everything)

    def test_what_was_waiting_when_it_was_stopped_is_still_done(self):
        """Drive already told the service, but it was stopped before it got to it."""
        self.start(EZPROTON_SETTLE="1000")
        self.settle()
        self.drive_put(f"{self.remote}/a/there", "T")
        self.wait(lambda: self.service_state()["pending"], "the report")
        self.service.kill()
        self.service.communicate()
        self.start()
        self.wait(lambda: (self.home / "School/a/there").exists(), "the change")

    def nest(self):
        """b/sub is a pair of its own, and everything is synced."""
        shutil.rmtree(self.home / "School/b/sub")
        (self.home / "Sub").mkdir()
        self.sync(f"~/School : {self.remote}", f"~/Sub : {self.remote}/b/sub")
        self.start()
        self.settle()
        self.assertEqual(self.read("Sub/deep"), "b/sub/deep")
        self.clear_calls()

    def test_changes_in_a_pair_inside_another(self):
        self.nest()
        self.drive_put(f"{self.remote}/b/sub/new", "N")
        self.mkfile("Sub/mine", "M")
        self.settle()
        self.assertEqual((self.read("Sub/new"), self.drive_read(f"{self.remote}/b/sub/mine")), ("N", "M"))
        self.assertEqual(set(self.listed_folders()), {"sub"})

    def test_renaming_the_folder_around_a_pair(self):
        self.nest()
        self.change(lambda d, at: at("b").update(name="B"))
        self.wait(lambda: (self.config / "sync").read_text().endswith(f"~/Sub : {self.remote}/B/sub\n"), "the new name")
        self.settle()
        self.assertEqual(self.local_names("School"), ["B", "a", "c"])
        self.drive_put(f"{self.remote}/B/sub/new", "N")
        self.wait(lambda: self.read("Sub/new") == "N", "a change after that")

    def test_a_pair_thats_missing_doesnt_stop_the_others(self):
        self.nest()
        self.drive_trash(f"{self.remote}/b")
        self.mkfile("Sub/mine", "M")
        self.wait(lambda: self.service_state()["state"] == "attention", "the warning")
        self.assertIn("for ~/Sub is missing", self.service_state()["message"])
        self.drive_put(f"{self.remote}/a/new", "N")
        self.mkfile("School/c/mine", "M")
        self.wait(lambda: self.read("School/a/new") == "N" and self.drive_exists(f"{self.remote}/c/mine"), "the other pair")

    def test_links_are_kept_up_to_date(self):
        self.nest()
        link = self.home / "School/b/sub"
        self.assertTrue(link.is_symlink())
        self.settings("autolink = off\n")
        self.wait(lambda: not link.is_symlink(), "the link to go")
        self.settings("autolink = on\n")
        self.wait(link.is_symlink, "the link to come back")
        link.unlink()   # issue #45: it stays deleted
        self.mkfile("School/b/new", "N")
        self.wait(lambda: self.drive_exists(f"{self.remote}/b/new"), "the sync")
        self.settle()
        self.assertFalse(os.path.lexists(link))

    def test_no_link_where_a_folder_was_deleted(self):
        """Issue #45: the old folder was deleted, and a link to the new one appeared in its place."""
        (self.home / "Sub").mkdir()
        self.sync(f"~/School : {self.remote}", f"~/Sub : {self.remote}/b/sub")
        self.start()
        self.wait(lambda: "a sync would make a second copy" in (self.service_state()["message"] or ""), "the warning")
        self.assertEqual(self.local_names("Sub"), [])
        shutil.rmtree(self.home / "School/b/sub")
        self.wait(lambda: self.read("Sub/deep") == "b/sub/deep", "the download")
        self.settle()
        self.assertFalse(os.path.lexists(self.home / "School/b/sub"))
        self.assertEqual(self.drive_trash_names(), [])

    def test_a_folder_that_comes_later_is_watched(self):
        self.sync(f"~/School : {self.remote}", "~/Later : /my-files/Later")
        self.start()
        self.wait(lambda: self.service_state()["state"] == "attention", "the warning")
        self.mkfile("Later/a", "A")
        self.wait(lambda: self.drive_exists("/my-files/Later/a"), "the folder")
        self.mkfile("Later/b", "B")
        self.wait(lambda: self.drive_exists("/my-files/Later/b"), "a change there")

    def test_single_files(self):
        self.drive_put("/my-files/PC/.rc", "there")
        self.exclude(".*")
        self.mkfile("notes", "N")
        self.sync("~/.rc : /my-files/PC/.rc", "~/notes : /my-files/notes")
        self.start()
        self.wait(lambda: self.read(".rc") == "there" and self.drive_exists("/my-files/notes"), "the first sync")
        self.settle()
        self.mkfile("unrelated", "U")
        self.mkfile(".rc", "here")
        self.wait(lambda: self.drive_read("/my-files/PC/.rc") == "here", "a change here")
        self.settle()
        self.drive_put("/my-files/notes", "changed")
        self.wait(lambda: self.read("notes") == "changed", "a change there")
        (self.home / ".rc").unlink()
        self.wait(lambda: (self.home / ".rc").exists(), "the file to come back")
        self.settle()
        self.clear_calls()
        self.mkfile("unrelated", "U2")
        self.settle()
        self.assertEqual(self.calls(), [])

    def test_signing_in_later_is_noticed(self):
        self.env["FAKE_LOGGED_OUT"] = str(self.tmp / "signed-out")
        (self.tmp / "signed-out").touch()
        self.drive_put(f"{self.remote}/a/new", "N")
        self.service = subprocess.Popen([sys.executable, str(EZPROTON), "service"], env=dict(self.env, EZPROTON_ASK_EVERY="0.1"),
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.wait(lambda: (self.service_state() or {}).get("state") == "attention", "the warning")
        self.assertIn("ezproton-drive login", self.service_state()["message"])
        time.sleep(2)   # it has asked again by now
        (self.tmp / "signed-out").unlink()
        self.wait(lambda: self.read("School/a/new") == "N", "the sync", timeout=20)   # not after a minute


class LookAnywayTests(unittest.TestCase):
    """When the service looks through all of Drive, although that reports what changes."""

    def setUp(self):
        self.now = 100_000
        self.ez = load_ezproton()
        self.ez.lock_is_held = lambda: False
        self.ez.Reports = lambda pairs, since: None
        self.ez.time = types.SimpleNamespace(time=lambda: self.now)
        self.service = service = object.__new__(self.ez.Service)
        service.config = types.SimpleNamespace(drive_check=1800, pairs=[])
        service.asked = service.reached = True
        service.save_place = lambda: None
        service.child, service.changed, service.looked = None, {}, {"pair": self.now}
        service.event, service.event_since, service.next_full = "1", self.now - 1, {"pair": self.now + 1800}

    def test_a_run_that_left_something_undone_brings_the_next_look_closer(self):
        self.service.say = lambda *args, **more: None
        self.service.warning = ""
        self.service.last_ok, self.service.config.delete_limit = {}, 1
        self.ez.change_memory = lambda change: None
        for code, job, looked in ((self.ez.OK, ("changed", {"pair": {}}), {"pair", "other"}),
                                  (self.ez.PARTIAL, ("changed", {"pair": {}}), {"other"}),
                                  (self.ez.LIMIT, ("changed", {"pair": {}}), {"other"}),
                                  (self.ez.PARTIAL, ("full", "pair"), {"other"}),
                                  (self.ez.PARTIAL, ("todo", ["pair/file"]), set())):
            with self.subTest(code=code, job=job):
                self.service.job, self.service.stopped, self.service.started = job, False, self.now
                self.service.looked, self.service.output = {"pair": self.now, "other": self.now}, io.StringIO()
                self.service.finish(code)
                self.assertEqual(set(self.service.looked), looked)

    def test_drive_is_asked_again_before_the_next_try(self):
        """Without a connection at first, as when the Wi-Fi isn't there yet after signing in. Otherwise
        the next try would look through everything."""
        self.service.say = lambda *args, **more: None
        self.service.job, self.service.stopped, self.service.output = ("full", "pair"), False, io.StringIO()
        self.service.failures, self.service.tried, self.service.ask_at = 0, set(), self.now + 10_000
        self.service.finish(self.ez.ERROR)
        self.assertEqual(self.service.ask_at, self.service.retry_at)

    def test_what_drive_reported_stays_so_when_it_changes_here_too(self):
        self.service.add_changed("pair", {"a": True, "b": False})
        self.service.add_changed("pair", {"a": False, "b": False, "c": True})
        self.assertEqual(self.service.changed, {"pair": {"a": True, "b": False, "c": True}})

    def test_the_first_look_waits_until_the_newest_event_is_known(self):
        self.ez.load_memory = lambda: {"todo": [], "pause": None}
        self.ez.paused_until = lambda memory: None
        self.service.config.problems, self.service.config.pairs = [], [types.SimpleNamespace(local="pair")]
        self.service.state, self.service.retry_at, self.service.tried = "idle", 0, set()
        self.service.next_full, self.service.asked, self.service.reports = {"pair": 0}, False, object()
        self.assertIsNone(self.service.next_job()[0])
        self.service.reports = None
        self.assertEqual(self.service.next_job()[0], ("full", "pair"))

    def test_an_answer_that_comes_during_a_run_is_asked_for_again(self):
        self.ez.lock_is_held = lambda: True
        self.hear(600, folders={"pair": {"a"}})
        self.assertEqual((self.service.event, self.service.changed, self.service.reports), ("1", {}, None))

    def hear(self, after, **answer):
        """How long until the next look, after an answer that comes this much later."""
        self.now += after
        answer = {"last": "2", "all": False, "more": False, "folders": {}, **answer}
        self.service.reports = types.SimpleNamespace(is_alive=lambda: False, answer=answer)
        self.service.follow_drive()
        return self.service.next_full["pair"] - self.now

    def test_each_answer_puts_it_off_but_not_for_more_than_a_day(self):
        self.assertEqual(self.hear(600), 1800)
        self.assertEqual(self.hear(1700), 1800)
        self.assertEqual(self.hear(24 * 3600 - 2300 - 60), 60)

    def test_it_isnt_put_off_in_the_middle_of_an_answer(self):
        self.assertEqual(self.hear(600, more=True), 1200)

    def test_it_isnt_put_off_if_the_last_look_began_before_the_first_event(self):
        self.service.looked["pair"] = self.service.event_since - 1
        self.assertEqual(self.hear(600), 1200)

    def test_it_isnt_put_off_if_something_was_left_undone(self):
        self.service.looked = {}
        self.assertEqual(self.hear(600), 1200)

    def test_it_comes_at_once_if_reports_were_missed(self):
        self.hear(0, all=True)
        self.hear(1)
        self.assertEqual(self.service.next_full, {"pair": 0})


class OmarchyTests(EzTestCase):
    """Installing the optional bar widget, with a stand-in for Omarchy."""

    def test_an_update_says_to_restart_the_shell(self):
        for name in ("omarchy", "omarchy-shell"):
            program = self.tmp / "bin" / name
            program.write_text("#!/bin/sh\necho 'rubydevil.proton  enabled'\n")
            program.chmod(0o755)
        widget = self.home / ".config/omarchy/plugins/rubydevil.proton/BarWidget.qml"
        for before, said in ((None, False), ("same", False), ("old", True)):
            with self.subTest(before=before):
                if before == "old":
                    widget.write_text("old")
                out = subprocess.run([str(HERE.parent / "integrations/install.sh"), "omarchy"], env=self.env, check=True,
                                     capture_output=True, text=True).stdout
                self.assertEqual("omarchy restart shell" in out, said)
                self.assertEqual(widget.read_text(), (HERE.parent / "integrations/omarchy/rubydevil.proton/BarWidget.qml").read_text())


class IntegrationsTests(EzTestCase):
    """ezproton integrations, with stand-ins for Folio and Omarchy."""

    def setUp(self):
        super().setUp()
        # Only what's needed: the real Folio or Omarchy may be installed.
        for name in ("bash", "cat", "chmod", "cmp", "diff", "dirname", "env", "grep", "install", "python3", "rm", "sed", "sleep"):
            (self.tmp / "bin" / name).symlink_to(shutil.which(name))
        self.env["PATH"] = str(self.tmp / "bin")
        self.sync("~/School : /my-files/School")
        self.folio = self.home / ".local/share/folio/plugins/proton-drive"
        self.omarchy = self.home / ".config/omarchy/plugins/rubydevil.proton"

    def have(self, *names):
        for name in names:
            program = self.tmp / "bin" / name
            program.write_text(f'#!/bin/sh\necho "{name} $*" >>"$HOME/ran"\necho "rubydevil.proton  enabled"\n'
                               f'[ "$1 $2" != "plugin remove" ] || rm -r "{self.omarchy}"\n')
            program.chmod(0o755)

    def states(self):
        return {line.split()[0]: line for line in self.ok("integrations").stdout.splitlines()}

    def test_whats_here(self):
        self.assertIn("Folio isn't installed here", self.states()["folio"])
        self.assertIn("Omarchy isn't installed here", self.states()["omarchy"])
        result = self.run_ez("integrations", "install", "folio")
        self.assertEqual((result.returncode, self.folio.exists()), (1, False))
        self.assertIn("Folio isn't installed here", result.stderr)
        self.have("folio", "omarchy", "omarchy-shell")
        self.assertIn("not installed", self.states()["folio"])
        self.assertIn("isn't installed", self.run_ez("integrations", "uninstall", "folio").stderr)
        self.assertIn("Nothing to update", self.ok("integrations", "update").stdout)

    def test_installing_updating_and_uninstalling(self):
        self.have("folio", "omarchy", "omarchy-shell")
        self.ok("integrations", "install", "folio", "omarchy")
        self.assertTrue(self.folio.exists() and self.omarchy.exists())
        self.assertTrue(all(line.endswith(" installed") for line in self.states().values()), self.states())
        (self.omarchy / "BarWidget.qml").write_text("old")
        (self.home / "ran").unlink()
        self.assertIn("outdated", self.states()["omarchy"])
        out = self.ok("integrations", "update").stdout
        self.assertIn("omarchy restart shell", out)
        self.assertNotIn("Folio", out)
        self.assertNotIn("bar put", self.read("ran"))   # it stays where it is on the bar
        self.assertEqual(self.ok("integrations", "update", "--quiet").stdout, "")
        self.ok("integrations", "uninstall", "folio", "omarchy")
        self.assertFalse(self.folio.exists() or self.omarchy.exists())

    def test_the_folio_menu_follows_the_pairs(self):
        self.have("folio")
        self.ok("integrations", "install", "folio")
        (self.home / "Music").mkdir()
        self.env["EDITOR"] = "sh -c 'echo \"~/Music : /my-files/Music\" >>\"$1\"' edit"
        (self.tmp / "bin/sh").symlink_to(shutil.which("sh"))
        self.ok("edit", "sync")
        manifest = json.loads((self.folio / "manifest.json").read_text())
        self.assertEqual(manifest["actions"][0]["under"], [f"{self.home}/School/", f"{self.home}/Music/"])
        # Without any folder there's nothing to change it to.
        self.sync()
        self.assertTrue(self.states()["folio"].endswith(" installed"))

    def test_without_any_folder(self):
        self.have("folio")
        self.sync()
        result = self.run_ez("integrations", "install", "folio")
        self.assertEqual(result.returncode, 1)
        self.assertIn("No folders to sync yet", result.stderr)

    def test_what_it_doesnt_know(self):
        for words in (["remove"], ["install"], ["uninstall"], ["install", "nautilus"], ["list"]):
            self.assertEqual(self.run_ez("integrations", *words).returncode, 1, words)


class FolioTests(RuleTestCase):
    """The optional Folio menu, installed the way a person would and run the way Folio does."""

    def setUp(self):
        super().setUp()
        (self.tmp / "bin" / "ezproton").symlink_to(EZPROTON)
        self.mkfile("School/Old/it's a file.txt", "AAA")
        self.ok("sync")
        self.extras("folio")
        self.plugin = self.home / ".local/share/folio/plugins/proton-drive"

    def extras(self, *args):
        return subprocess.run([str(HERE.parent / "integrations/install.sh"), *args], env=self.env, check=True,
                              capture_output=True, text=True)

    def folio(self, what, *paths, target=None):
        env = dict(self.env, **({"FOLIO_TARGET": target} if target else {}))
        result = subprocess.run(["./proton-drive", what, *map(str, paths)], cwd=self.plugin, env=env, check=True,
                                capture_output=True, text=True)
        return json.loads(result.stdout)

    def test_the_menu_is_limited_to_the_folders_and_can_be_removed(self):
        self.mkfile(".rc")
        self.sync("~/School : /my-files/School", "~/.rc : /my-files/.rc")
        self.extras("folio")
        manifest = json.loads((self.plugin / "manifest.json").read_text())
        self.assertEqual(manifest["actions"][0]["under"], [f"{self.home}/School/"])
        self.assertEqual(manifest["details"]["under"], [f"{self.home}/School/"])
        self.assertEqual(self.plugin.stat().st_mode & 0o022, 0)   # or Folio refuses it
        self.extras("--uninstall", "folio")
        self.assertFalse(self.plugin.exists())

    def test_every_entry_works(self):
        path = self.home / "School/Old/it's a file.txt"
        placeholder = Path(f"{path}.offloaded")
        self.assertIn("notice", self.folio("act", path, target="offload-now"))
        self.assertTrue(placeholder.exists() and not path.exists())
        self.assertEqual(self.folio("details", placeholder)[0], ["ezproton", "on Drive only"])
        for item in self.folio("poll")["items"]:
            # Each on an offloaded file, as right-clicking its placeholder would.
            self.folio("act", path, target="offload-now")
            with self.subTest(item=item["id"]):
                result = self.folio("act", placeholder, target=item["id"])
                self.assertIn("notice", result, result)
                self.assertEqual(path.exists(), item["id"].startswith("restore"))

    def test_problems_are_said(self):
        path = self.home / "School/Old"
        self.assertIn("isn't offloaded", self.folio("act", path, target="restore")["error"][1])
        self.mkfile("School/Old/new", "N")
        self.env["FAKE_FAIL"] = "new"
        self.assertIn("upload failed", self.folio("act", path, target="offload-now")["error"][1])


# --------------------------------------------------------------------------------------------
# The weekly look at Proton's SDK
# --------------------------------------------------------------------------------------------


class WatchSdkTests(unittest.TestCase):
    CHANGELOG = "# Changelog\n\n## js/v0.10.0 (2026-12-01)\n\n### Features\n- Ask @someone\n\n\n## js/v0.9.0 (2026-11-19)\n\n* No changes\n"
    README = "# SDK\n\n## Current Status\n\nNew encryption: **early 2027**.\n\n## Usage\n\nOther things.\n"

    def setUp(self):
        self.watch = {"__name__": "watch", "__file__": str(HERE.parent / ".github/watch-sdk.py")}
        exec((HERE.parent / ".github/watch-sdk.py").read_text(), self.watch)

    def issue(self, body, *comments):
        return {"body": body, "comments": [{"author": {"login": who}, "body": text} for who, text in comments]}

    def test_each_thing_is_told_once(self):
        news, last_seen = self.watch["news"], self.watch["last_seen"]
        first = news(self.CHANGELOG, self.README, "0.9.0", None)
        self.assertIn("New versions of the SDK: 0.10.0. ezproton uses 0.9.0.", first)
        self.assertIn("early 2027", first)
        self.assertIn("Nothing in there seems to be about the new encryption", first)
        seen = last_seen(self.issue(first))
        self.assertIsNone(news(self.CHANGELOG, self.README, "0.9.0", seen))
        self.assertIsNone(news(self.CHANGELOG, self.README.replace("Other", "More"), "0.9.0", seen))
        # Another date.
        text = news(self.CHANGELOG, self.README.replace("early", "late"), "0.9.0", seen)
        self.assertIn("Proton changed what it says", text)
        self.assertNotIn("New versions", text)
        # A new version, and a comment by someone else that looks like one of these.
        text = news("## js/v1.0.0 (2027-01-01)\n- Support the new cryptographic model\n" + self.CHANGELOG, self.README, "0.9.0", seen)
        self.assertIn("New versions of the SDK: 1.0.0.", text)
        self.assertIn("**These lines may be about the new encryption:**\n\n```text\n- Support the new", text)
        fake = ("someone", "<!-- seen: 99.0.0 0123 -->")
        self.assertEqual(last_seen(self.issue(first, ("app/github-actions", text), fake))[0], "1.0.0")

    def test_a_changed_layout_is_an_error(self):
        for changelog, readme in (("", self.README), (self.CHANGELOG, "# SDK")):
            with self.assertRaises(SystemExit):
                self.watch["news"](changelog, readme, "0.9.0", None)

    def test_quotes_cant_be_ended(self):
        self.assertTrue(self.watch["quote"]("a\n````\n@someone").endswith("\n`````"))


# --------------------------------------------------------------------------------------------
# Documentation
# --------------------------------------------------------------------------------------------


class DocumentationTests(EzTestCase):
    ROOT = HERE.parent
    PAGES = [*sorted(ROOT.glob("*.md")), *sorted((ROOT / "docs").glob("*.md"))]

    def test_the_readme_covers_every_command_and_option(self):
        readme = (self.ROOT / "README.md").read_text()
        for name, command in load_ezproton().COMMANDS.items():
            line = next((line for line in readme.splitlines() if line.startswith("| ") and f"`ezproton {name}" in line), "")
            self.assertTrue(line, name)
            for option in command.options:
                self.assertIn(option, line, name)

    def test_every_setting_and_mode_is_documented(self):
        module = load_ezproton()
        text = (self.ROOT / "docs/configuration.md").read_text()
        for name in module.CONFIG_FILES:
            self.assertIn(f"## `{name}`", text)
        for setting in re.findall(r"^# ([a-z-]+) +=", module.TEMPLATES["settings"], re.M):
            self.assertIn(f"| `{setting}` |", text)
        for mode in module.MODES:
            self.assertIn(f"| `{mode}` |", (self.ROOT / "docs/how-it-works.md").read_text())

    def test_links_lead_somewhere(self):
        def anchors(page):
            headings = re.findall(r"^#+ (.*)", page.read_text(), re.M)
            return {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-") for h in headings}

        for page in self.PAGES:
            for link in re.findall(r"\]\((?!https?:)([^)]+)\)", page.read_text()):
                with self.subTest(page=page.name, link=link):
                    path, _, anchor = link.partition("#")
                    target = (page.parent / path).resolve() if path else page
                    self.assertTrue(target.exists())
                    if anchor:
                        self.assertIn(anchor, anchors(target))

    def test_it_says_that_it_is_not_from_proton(self):
        said = "This is a third-party application not officially supported by Proton."
        for page in ("README.md", "docs/ezproton-drive.md", "sdk/ezproton-drive.ts"):
            self.assertIn(said, (self.ROOT / page).read_text(), page)
        self.assertIn("not made by or affiliated with Proton", self.ok("--help").stdout)

    def test_the_changelog_has_this_version(self):
        self.assertIn(f"\n## [{load_ezproton().VERSION}] - ", (self.ROOT / "CHANGELOG.md").read_text())

# --------------------------------------------------------------------------------------------
# The fake Drive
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
            self.db = {"seq": 0, "events": ["ROOT"], "nodes": {"ROOT": self.node("ROOT", None, ROOT_NAME, "folder")}}
        self.before = self.snapshot()
        return self

    def snapshot(self):
        return {uid: json.dumps(node) for uid, node in self.db["nodes"].items()}

    def __exit__(self, *exc):
        if exc[0] is None:
            after = self.snapshot()
            self.db["events"] += [uid for uid in {**self.before, **after} if self.before.get(uid) != after.get(uid)]
            if after != self.before or not self.db_path.exists():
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
        """The names in a path. A backslash only means something before a slash."""
        return [part.replace("\\/", "/") for part in re.split(r"(?<!\\)/", path) if part]

    def resolve_live(self, path, allow_trashed=False):
        """Resolve /my-files/... by names. Like in Proton's CLI, a node UID works as a path
        segment at any depth (it finds that node wherever it is, even in the trash)."""
        parts = self.split(path)
        if not parts or parts[0] != ROOT_NAME:
            return None
        node = self.db["nodes"]["ROOT"]
        for part in parts[1:]:
            if part in self.db["nodes"] and part != "ROOT":
                node = self.db["nodes"][part]
                continue
            # Like Proton's, it goes by the names it can decrypt.
            match = next((k for k in self.children(node) if k["name"] == part and not is_undecryptable(part)), None)
            if match is None:
                return None
            node = match
        if not allow_trashed and not self.is_live(node):
            return None
        return node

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

    # JSON output, shaped like the SDK's ----------------------------------------------------

    @staticmethod
    def name_to_json(name):
        if is_undecryptable(name):
            return {"ok": False, "error": {"name": "DecryptionError"}}
        if len(name) > 255:
            return {"ok": False, "error": {"name": name, "error": "Name must be 255 characters long at most"}}
        return {"ok": True, "value": name}

    def to_json(self, node):
        out = {
            "uid": node["uid"],
            "parentUid": node["parent"],
            "name": self.name_to_json(node["name"]),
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


# --------------------------------------------------------------------------------------------
# The fake ezproton-drive
# --------------------------------------------------------------------------------------------


def is_undecryptable(name):
    """FAKE_SECRET: names that can't be decrypted. Those items are still listed."""
    return fnmatch.fnmatch(name, os.environ.get("FAKE_SECRET", ""))


def fake_counter(name, change=1):
    """A counter that all fakes of a test share. Returns its new value, and keeps the highest one."""
    root = Path(os.environ["FAKE_ROOT"])
    with open(root / "counter.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        count, peak = root / f"{name}.count", root / f"{name}.peak"
        value = (int(count.read_text()) if count.exists() else 0) + change
        count.write_text(str(value))
        if value > (int(peak.read_text()) if peak.exists() else 0):
            peak.write_text(str(value))
        return value


def fake_times(name):
    """Whether this is one of the first times, as many as the variable FAKE_(name) says."""
    most = int(os.environ.get(f"FAKE_{name}") or 0)
    return most > 0 and fake_counter(name.lower()) <= most


def fake_seconds(name):
    return float(os.environ.get(f"FAKE_{name}") or 0)


class FakeHelper:
    """Speaks the language of sdk/serve.ts. FAKE_ variables make things go wrong."""

    def __init__(self):
        self.root = Path(os.environ["FAKE_ROOT"])
        self.log("helpers", os.getpid())
        # Like the real one, it only looks for a login when it starts.
        self.signed_out = os.path.exists(os.environ.get("FAKE_LOGGED_OUT", ""))
        self.cancelled = {}
        self.writing = threading.Lock()

    def log(self, name, what):
        with open(self.root / f"{name}.log", "a") as log:
            log.write(f"{what}\n")

    def serve(self):
        for line in sys.stdin:
            request = json.loads(line)
            # FAKE_BREAKS is "what=how": how the first request of that kind ends the program.
            what, _, how = os.environ.get("FAKE_BREAKS", "").partition("=")
            if what and request.get("do") == what and fake_counter("breaks") == 1:
                if how == "dies":
                    print("TypeError: undefined is not a function", file=sys.stderr, flush=True)
                    os._exit(1)
                if how == "vanishes":
                    os._exit(7)
                if how == "babbles":
                    print("this is not JSON", flush=True)
                continue   # "hangs": never answers, whatever it's told
            if "cancel" in request:
                if request["cancel"] in self.cancelled:
                    self.cancelled[request["cancel"]].set()
                continue
            self.cancelled[request["id"]] = threading.Event()
            threading.Thread(target=self.answer, args=(request,), daemon=True).start()
        with FakeDrive(self.root):   # not while something is being written
            os._exit(0)

    def send(self, request, **what):
        with self.writing, contextlib.suppress(BrokenPipeError):
            print(json.dumps({"id": request["id"], **what}), flush=True)

    def wait(self, request, seconds):
        if self.cancelled[request["id"]].wait(seconds):
            self.log("cancelled", request["do"])
            raise ValueError("This operation was aborted")

    def answer(self, request):
        try:
            self.send(request, result=self.work(request))
        except ValueError as error:
            self.send(request, error=str(error))

    def work(self, request):
        what = request["do"]
        if self.signed_out:
            raise ValueError("You need to login first")
        if what == "changes":
            return self.do_changes(request)
        words = [what]
        for key, value in request.items():
            if key not in ("id", "do"):
                words += value if isinstance(value, list) else [value]
        self.log("calls", json.dumps(words))
        if os.environ.get("FAKE_HOOK"):
            # A shell command to run before every request. FAKE_PARENT is ezproton's process ID.
            subprocess.run(["sh", "-c", os.environ["FAKE_HOOK"], "hook", *words], stdin=subprocess.DEVNULL,
                           stdout=sys.stderr, env=dict(os.environ, FAKE_PARENT=str(os.getppid())))
        slow, _, seconds = os.environ.get("FAKE_SLOW", "").partition("=")
        self.wait(request, float(seconds) if slow == what else 0)
        if os.environ.get("FAKE_OFFLINE"):
            raise ValueError("fetch failed (network unreachable)")
        return getattr(self, f"do_{what}")(request)

    @staticmethod
    def find(d, path, trashed=False):
        node = d.resolve_live(path, trashed)
        if node is None:
            raise ValueError(f"Node not found: {path}")
        return node

    def do_info(self, request):
        with FakeDrive(self.root) as d:
            return d.to_json(self.find(d, request["path"], trashed=True))

    def do_list(self, request):
        if fake_times("THROTTLE"):
            raise ValueError("Too many requests (429). Please slow down.")
        if fake_times("FLAKY"):
            raise ValueError("The socket connection was closed unexpectedly (ECONNRESET)")
        if "FAKE_LIST_FAIL_AFTER" in os.environ and fake_counter("listed") > int(os.environ["FAKE_LIST_FAIL_AFTER"]):
            raise ValueError("Internal server error")
        self.log("concurrency", fake_counter("listing"))
        try:
            self.wait(request, fake_seconds("LIST_DELAY"))
            with FakeDrive(self.root) as d:
                items = [d.to_json(n) for n in d.children(self.find(d, request["path"]))
                         if n["name"] != os.environ.get("FAKE_LIST_OMITS")]
        finally:
            fake_counter("listing", -1)
        if "FAKE_MALFORMED_AFTER" in os.environ and fake_counter("good") > int(os.environ["FAKE_MALFORMED_AFTER"]):
            return [{"name": 5}]
        return items

    def do_create(self, request):
        with FakeDrive(self.root) as d:
            parent = self.find(d, request["parent"])
            if os.environ.get("FAKE_BEATEN"):   # someone else creates it at the same moment
                d.new_node(parent, request["name"], "folder")
        with FakeDrive(self.root) as d:
            self.check_free(d, parent, request["name"])
            return d.new_node(parent, request["name"], "folder")["uid"]

    @staticmethod
    def check_free(d, parent, name, node=None):
        if any(k["name"] == name and (node is None or k["uid"] != node["uid"]) for k in d.children(parent)):
            raise ValueError("A file or folder with that name already exists")

    def do_rename(self, request):
        with FakeDrive(self.root) as d:
            node = self.find(d, request["path"])
            if os.environ.get("FAKE_MOVE_FAIL") in ("1", "rename"):
                raise ValueError("simulated rename failure")
            self.check_free(d, d.db["nodes"][node["parent"]], request["name"], node)
            node["name"] = request["name"]

    def each(self, request, change, trashed=False):
        """Why each item failed: None if it didn't."""
        reasons = {}
        with FakeDrive(self.root) as d:
            for path in request["paths"]:
                try:
                    reasons[path] = change(d, self.find(d, path, trashed))
                except ValueError as error:
                    reasons[path] = str(error)
        return reasons

    def do_move(self, request):
        def move(d, node):
            parent = self.find(d, request["parent"])
            if os.environ.get("FAKE_MOVE_FAIL") in ("1", "move"):
                raise ValueError("simulated move failure")
            self.check_free(d, parent, node["name"], node)
            node["parent"] = parent["uid"]
        return self.each(request, move)

    def do_trash(self, request):
        def trash(d, node):
            if fnmatch.fnmatch(node["name"], os.environ.get("FAKE_REFUSES", "")):
                raise ValueError("simulated refusal")
            d.trash(node)
        return self.each(request, trash)

    def do_restore(self, request):
        def restore(d, node):
            parent = d.db["nodes"].get(node["parent"])
            if parent is None or not d.is_live(parent):
                raise ValueError("Parent folder not found")
            self.check_free(d, parent, node["name"], node)
            node.update(trashed=None, trash_seq=None)
        return self.each(request, restore, trashed=True)

    def do_upload(self, request):
        for _ in range(int(fake_seconds("UPLOAD_WAIT") * 10)):
            (self.root / "upload-started").touch()
            self.send(request, progress=500)
            self.wait(request, 0.1)
        failed = {}

        def put(d, folder, path):
            name = os.path.basename(path)
            existing = next((k for k in d.children(folder) if k["name"] == name), None)
            if os.path.isdir(path) and not os.path.islink(path):
                existing = existing or d.new_node(folder, name, "folder")
                for entry in sorted(os.listdir(path)):
                    put(d, existing, os.path.join(path, entry))
                return
            try:
                if os.path.islink(path):
                    raise ValueError("not a file or folder")
                if fnmatch.fnmatch(name, os.environ.get("FAKE_FAIL", "")):
                    raise ValueError("simulated upload failure")
                data = Path(path).read_bytes()
            except (OSError, ValueError) as error:
                failed[path] = str(error)
                return
            if not existing or existing["revisions"][-1]["sha1"] != hashlib.sha1(data).hexdigest():
                d.add_revision(existing or d.new_node(folder, name, "file"), data, os.stat(path).st_mtime)

        with FakeDrive(self.root) as d:
            parent = self.find(d, request["parent"])
            for path in request["files"]:
                put(d, parent, path)
        return failed

    def do_download(self, request):
        """Several can run at once: the fake Drive isn't locked while files are written."""
        files, failed = [], {}

        def collect(d, node, folder):
            path = os.path.join(folder, node["name"])
            files.append((path, d.content(node) if node["type"] == "file" else None))
            for kid in d.children(node):
                collect(d, kid, path)

        with FakeDrive(self.root) as d:
            for path in request["paths"]:
                try:
                    collect(d, self.find(d, path), request["folder"])
                except ValueError as error:
                    failed[path] = str(error)
        if fake_times("DOWNLOAD_HANG"):
            self.wait(request, 3600)
        fake_counter("downloading")
        try:
            self.wait(request, fake_seconds("DOWNLOAD_DELAY"))
            for path, data in files:
                if data is None:
                    os.mkdir(path)
                    continue
                with open(path, "wb") as handle:
                    step = max(1, len(data) // 4)
                    for start in range(0, len(data), step):
                        handle.write(data[start:start + step])
                        self.send(request, progress=len(data[start:start + step]))
                        self.wait(request, fake_seconds("CHUNK_DELAY"))
        finally:
            fake_counter("downloading", -1)
        return failed

    def do_changes(self, request):
        """Three at a time, and event numbers for IDs. FAKE_FORGETS: the events don't go back."""
        self.log("asked", request.get("since"))
        with FakeDrive(self.root) as d:
            events, nodes = d.db["events"], d.db["nodes"]
            since = int(request.get("since", len(events)))
            if os.path.exists(os.environ.get("FAKE_FORGETS", "")):
                os.unlink(os.environ["FAKE_FORGETS"])
                return {"last": str(len(events)), "all": True, "more": False, "nodes": []}
            part = events[since:since + 3]
            return {"last": str(since + len(part)), "all": False, "more": since + len(part) < len(events),
                    "nodes": [d.to_json(nodes[uid]) if uid in nodes else {"missingUid": uid} for uid in dict.fromkeys(part)]}


if __name__ == "__main__":
    if sys.argv[1:] == ["--fake-ezproton-drive", "serve"]:
        FakeHelper().serve()
    unittest.main()
