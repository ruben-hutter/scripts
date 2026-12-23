import json
import os
import subprocess
import tempfile
import time
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import tmux_session_manager as manager


class AttentionTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.spool = Path(self.tempdir.name)

    def tearDown(self):
        self.tempdir.cleanup()

    def write_entry(self, name, **overrides):
        data = {
            "pid": os.getpid(),
            "timestamp": 2_000,
            "session_id": name,
            "tmux_session": "work",
            "tmux_window": "@1",
            "tmux_pane": "%2",
            "kind": "finished",
            "label": name,
        }
        data.update(overrides)
        path = self.spool / f"{name}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_entries_are_live_complete_and_oldest_first(self):
        now_ms = int(time.time() * 1000)
        self.write_entry("newer", timestamp=now_ms, kind="input")
        older = self.write_entry("older", timestamp=now_ms - 120_000)
        self.write_entry("dead")
        dead_pid_path = self.spool / "dead.json"
        dead_pid_path.write_text(json.dumps({"tmux_pane": "%2"}), encoding="utf-8")
        self.write_entry("incomplete", tmux_window=None)

        with patch.object(manager, "tmux", return_value="%2\n"):
            choices, entries = manager.attention_choices(self.spool)

        self.assertEqual([entry.session_id for entry in entries], ["older", "newer"])
        self.assertEqual(choices[0].to_row(),
                         "Q\t🔔 older (2m, finished)\tolder\twork\t@1\t%2\tfinished")
        self.assertEqual(choices[1].display, "❓ newer (now, input)")
        self.assertTrue(older.exists())
        self.assertFalse(dead_pid_path.exists())

    def test_ages(self):
        self.assertEqual(manager.format_age(0, now=59), "now")
        self.assertEqual(manager.format_age(0, now=3600), "1h")
        self.assertEqual(manager.format_age(0, now=120), "2m")
        self.assertEqual(manager.format_age(0, now=172_800), "2d")


class ConfigAndCommandTests(unittest.TestCase):
    def test_remote_hosts_require_ip_hostname(self):
        config = """\
Host *
    AddKeysToAgent yes
Host github.com
    HostName github.com
Host buba pi
    HostName 100.64.0.4
Host v6
    HostName fd00::1
Host OTW
    HostName bandit.example.org
Host skipped-hidden
    User ruben
Host !excluded *pattern valid-alias
    HostName 192.168.1.1
Match host something
    HostName 10.0.0.1
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config"
            path.write_text(config, encoding="utf-8")
            choices = manager.remote_choices(path)

        self.assertEqual([choice.host for choice in choices],
                         ["buba", "pi", "v6", "valid-alias"])
        self.assertEqual(choices[0].to_row(), "R\t📡 buba\tbuba")
        self.assertEqual(manager.remote_choices(Path("/definitely/missing")), [])

    def test_batch_probe_does_not_confuse_auth_failure_with_unreachable(self):
        auth_failure = subprocess.CompletedProcess("ssh", 255, stderr="Permission denied")
        timeout = subprocess.CompletedProcess("ssh", 255, stderr="Connection timed out")
        with patch.object(manager, "run", return_value=auth_failure):
            self.assertTrue(manager.host_up("buba"))
        with patch.object(manager, "run", return_value=timeout):
            self.assertFalse(manager.host_up("buba"))

    def test_remote_outside_tmux_execs_ssh(self):
        with (patch.dict(os.environ, {}, clear=True),
              patch.object(manager, "host_up", return_value=True),
              patch.object(manager.os, "execvp") as execvp):
            manager.go_to_remote("proxcode")
        execvp.assert_called_once_with("ssh", ["ssh", "proxcode"])

    def test_remote_inside_tmux_opens_separate_terminal(self):
        with (patch.dict(os.environ, {"TMUX": "socket,1,0"}),
              patch.object(manager, "host_up", return_value=True),
              patch.object(manager, "run") as run):
            manager.go_to_remote("proxcode")
        run.assert_called_once_with([
            "tmux", "run-shell", "-b", "exec 'alacritty' -e ssh 'proxcode'"
        ])


class PickerTests(unittest.TestCase):
    def test_list_sessions_marks_the_current_session(self):
        def fake_tmux(*args):
            if args == ("display-message", "-p", "#S"):
                return "home\n"
            if args == ("list-sessions", "-F", "#S"):
                return "home\n"
            return "home\t2\t1\n"

        output = StringIO()
        with (patch.dict(os.environ, {"TMUX": "socket,1,0"}),
              patch.object(manager, "tmux", side_effect=fake_tmux),
              patch.object(manager.sys, "stdout", output)):
            manager.list_sessions()
        self.assertEqual(output.getvalue(), "* home                             2 window(s) [attached]\n")

    def test_fzf_receives_queue_sessions_then_remote_hosts(self):
        entry = manager.AttentionEntry(1_000, "id", "work", "@1", "%2",
                                       "finished", "old", Path("id.json"))
        queue = [manager.Choice.from_attention(entry)]
        with (patch.object(manager, "attention_choices", return_value=(queue, [entry])),
              patch.object(manager, "remote_choices",
                           return_value=[manager.Choice("R", "📡 host", host="host")]),
              patch.object(manager.sys.stdin, "isatty", return_value=True),
              patch.object(manager.shutil, "which", return_value="/usr/bin/fzf"),
              patch.object(manager, "run",
                           return_value=subprocess.CompletedProcess("fzf", 130, stdout="")) as run):
            self.assertEqual(manager.picker("", ["local"]), 0)
        rows = run.call_args.kwargs["input"].splitlines()
        self.assertEqual([row.split("\t", 1)[0] for row in rows], ["Q", "S", "R"])


if __name__ == "__main__":
    unittest.main()
