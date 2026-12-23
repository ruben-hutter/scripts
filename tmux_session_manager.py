#!/usr/bin/env python3
"""Pick a pi attention entry, a local tmux session, or a remote SSH host."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SPOOL_DIR = Path.home() / ".local/state/pi/attention"
SSH_CONFIG = Path.home() / ".ssh/config"
TERMINAL = os.environ.get("TMUX_SM_TERMINAL", "alacritty")
HOST_PATTERN = re.compile(r"[A-Za-z0-9._@-]+")
IP_PATTERN = re.compile(r"(?:[0-9]+\.){3}[0-9]+|.*:.*")
CONNECTION_ERRORS = re.compile(
    r"Connection timed out|Connection refused|No route to host|"
    r"Network is unreachable|Could not resolve hostname"
)


@dataclass(frozen=True)
class AttentionEntry:
    timestamp: int
    session_id: str
    session: str
    window: str
    pane: str
    kind: str
    label: str
    path: Path

    @property
    def display(self) -> str:
        icon = "❓" if self.kind == "input" else "🔔"
        return f"{icon} {self.label} ({format_age(self.timestamp)}, {self.kind})"


@dataclass(frozen=True)
class Choice:
    tag: str
    display: str
    session_id: str = ""
    session: str = ""
    window: str = ""
    pane: str = ""
    kind: str = ""
    host: str = ""

    @classmethod
    def from_attention(cls, entry: AttentionEntry) -> "Choice":
        return cls("Q", entry.display, entry.session_id, entry.session,
                   entry.window, entry.pane, entry.kind)

    def to_row(self) -> str:
        fields = [self.tag, self.display]
        if self.tag == "Q":
            fields += [self.session_id, self.session, self.window, self.pane, self.kind]
        elif self.tag == "R":
            fields.append(self.host)
        return "\t".join(fields)


def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, text=True, check=False, **kwargs)


def tmux(*args: str) -> str:
    result = run(["tmux", *args], capture_output=True)
    return result.stdout if result.returncode == 0 else ""


def format_age(timestamp_ms: int, now: int | None = None) -> str:
    seconds = max(0, (time.time() if now is None else now) - timestamp_ms // 1000)
    if seconds < 60:
        return "now"
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def process_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_attention(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def attention_choices(spool_dir: Path = SPOOL_DIR) -> tuple[list[Choice], list[AttentionEntry]]:
    live_panes = set(tmux("list-panes", "-a", "-F", "#{pane_id}").splitlines())
    choices: list[Choice] = []
    entries: list[AttentionEntry] = []
    for path in spool_dir.glob("*.json"):
        data = read_attention(path)
        pid = data.get("pid")
        pane = text(data.get("tmux_pane"))
        if not process_alive(pid) or pane not in live_panes:
            try:
                path.unlink()
            except OSError:
                pass
            continue
        try:
            timestamp = int(data.get("timestamp", ""))
        except (TypeError, ValueError):
            continue
        entry = AttentionEntry(
            timestamp=timestamp,
            session_id=text(data.get("session_id")),
            session=text(data.get("tmux_session")),
            window=text(data.get("tmux_window")),
            pane=pane,
            kind=text(data.get("kind")),
            label=text(data.get("label")),
            path=path,
        )
        if all((entry.session_id, entry.session, entry.window, entry.pane)):
            entries.append(entry)
    entries.sort(key=lambda entry: entry.timestamp)
    return [Choice.from_attention(entry) for entry in entries], entries


def remote_choices(config: Path = SSH_CONFIG) -> list[Choice]:
    try:
        lines = config.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    aliases: list[str] = []
    hostname = ""
    have_hostname = False
    matches: list[str] = []

    def flush() -> None:
        nonlocal aliases, hostname, have_hostname
        if have_hostname and IP_PATTERN.fullmatch(hostname):
            matches.extend(name for name in aliases if not name.startswith(("!", "*")))
        aliases, hostname, have_hostname = [], "", False

    for line in lines:
        fields = line.split()
        if not fields:
            continue
        keyword = fields[0].lower()
        if keyword == "host":
            flush()
            aliases = fields[1:]
        elif keyword == "match":
            flush()
        elif keyword == "hostname":
            hostname = fields[1] if len(fields) > 1 else ""
            have_hostname = True
    flush()
    return [Choice("R", f"📡 {host}", host=host) for host in sorted(set(matches))]


def session_choices(sessions: list[str]) -> list[Choice]:
    return [Choice("S", session) for session in sessions]


def go_to(session: str, window: str = "", pane: str = "") -> None:
    command = ["tmux", "switch-client" if os.environ.get("TMUX") else "attach-session",
               "-t", session]
    if window:
        command += [";", "select-window", "-t", window, ";", "select-pane", "-t", pane]
    run(command)


def current_session_of(window: str, stored_session: str) -> str:
    for row in tmux("list-windows", "-a", "-F", "#{window_id}\t#{session_name}").splitlines():
        window_id, _, session = row.partition("\t")
        if window_id == window:
            return session
    return stored_session


def notify(message: str) -> None:
    if os.environ.get("TMUX"):
        run(["tmux", "display-message", message])
    else:
        print(message, file=sys.stderr)


def host_up(host: str) -> bool:
    # An auth failure from a batch-mode probe still means the host is reachable.
    result = run(
        ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes",
         "-o", "UserKnownHostsFile=/dev/null", "-o", "StrictHostKeyChecking=no", host, "true"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )
    return not CONNECTION_ERRORS.search(result.stderr)


def go_to_remote(host: str) -> None:
    if not HOST_PATTERN.fullmatch(host):
        return
    if not host_up(host):
        notify(f"📡 {host} unreachable (VPN up?)")
        return
    if os.environ.get("TMUX"):
        # The tmux server parents this window, so it survives the popup closing.
        run(["tmux", "run-shell", "-b", f"exec '{TERMINAL}' -e ssh '{host}'"])
    else:
        os.execvp("ssh", ["ssh", host])


def handle_session_selection(name: str, sessions: list[str], current_session: str) -> None:
    if name == current_session:
        print(f"Already in session '{name}'")
        return
    if name not in sessions:
        print(f"Creating new session: {name}")
        run(["tmux", "new-session", "-d", "-s", name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    go_to(name)


def dismiss(entry_path: Path) -> None:
    try:
        entry_path.unlink()
    except OSError:
        pass


def list_sessions() -> None:
    sessions = tmux("list-sessions", "-F", "#S").splitlines()
    if not sessions:
        print("No tmux sessions.")
        return
    current = tmux("display-message", "-p", "#S").strip() if os.environ.get("TMUX") else ""
    rows = tmux("list-sessions", "-F",
                "#{session_name}\t#{session_windows}\t#{session_attached}")
    for row in rows.splitlines():
        name, windows, attached = row.split("\t")
        marker = "*" if name == current else " "
        suffix = " [attached]" if int(attached) > 0 else ""
        print(f"{marker} {name:<30} {windows:>3} window(s){suffix}")


def attention_json(entries: list[AttentionEntry]) -> None:
    for entry in entries:
        data = read_attention(entry.path)
        print(json.dumps({
            "session_id": entry.session_id,
            "kind": entry.kind,
            "timestamp": data.get("timestamp"),
            "label": data.get("label"),
        }, ensure_ascii=False, separators=(",", ":")))


def picker(initial_query: str, sessions: list[str]) -> int:
    if not shutil.which("fzf"):
        print("fzf is not installed")
        return 1
    if not sys.stdin.isatty():
        choices, _ = attention_choices()
        print("tmux_session_manager.py: interactive picker needs a terminal; queue:")
        for choice in choices:
            print(choice.display)
        return 1

    current_session = tmux("display-message", "-p", "#S").strip() if os.environ.get("TMUX") else ""
    while True:
        queue, entries = attention_choices()
        choices = queue + session_choices(sessions) + remote_choices()
        by_row = {choice.to_row(): choice for choice in choices}
        header = "enter: go | ctrl-n: new session from query | esc: cancel"
        if queue:
            header = (f"enter: go | del: dismiss | ctrl-n: new session | "
                      f"esc: cancel — {len(queue)} waiting")
        result = run([
            "fzf", "--height=~95%", "--reverse", f"--query={initial_query}",
            "--delimiter=\t", "--with-nth=2", "--print-query",
            "--expect=enter,del,ctrl-n", f"--header={header}", "--prompt=Jump: ",
        ], input="".join(choice.to_row() + "\n" for choice in choices), stdout=subprocess.PIPE)
        if result.returncode == 130:
            return 0

        lines = result.stdout.splitlines()
        query = lines[0] if lines else ""
        key = lines[1] if len(lines) > 1 else ""
        choice = by_row.get(lines[2]) if len(lines) > 2 else None
        if key == "del":
            if choice and choice.tag == "Q":
                dismiss(SPOOL_DIR / f"{choice.session_id}.json")
                continue
            return 0
        if key == "ctrl-n":
            if query:
                handle_session_selection(query, sessions, current_session)
            return 0
        if choice:
            if choice.tag == "Q":
                entry = next(entry for entry in entries
                             if entry.session_id == choice.session_id)
                session = current_session_of(choice.window, choice.session)
                dismiss(entry.path)
                go_to(session, choice.window, choice.pane)
            elif choice.tag == "R":
                go_to_remote(choice.host)
            else:
                handle_session_selection(choice.display, sessions, current_session)
        elif query:
            handle_session_selection(query, sessions, current_session)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("-l", "--list", action="store_true", help="list tmux sessions")
    modes.add_argument("--queue-list", action="store_true", help="list attention entries")
    modes.add_argument("--queue-json", action="store_true", help="attention entries as JSON lines")
    parser.add_argument("initial_query", nargs="?", default="")
    args = parser.parse_args(argv)

    if not shutil.which("tmux"):
        print("tmux is not installed")
        return 1
    if args.list:
        list_sessions()
    elif args.queue_list:
        choices, _ = attention_choices()
        for choice in choices:
            print(choice.display)
    elif args.queue_json:
        _, entries = attention_choices()
        attention_json(entries)
    else:
        return picker(args.initial_query, tmux("list-sessions", "-F", "#S").splitlines())
    return 0


if __name__ == "__main__":
    sys.exit(main())
