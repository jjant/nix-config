"""revive: bring Claude Code sessions back into tmux after a crash.

`revive save` runs from a systemd timer and records which Claude session is in
which tmux window. `revive` reopens what was running before the last reboot or
tmux crash, each session in its old window, and tells the ones that were
working to carry on.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

KEEP = 10  # snapshots kept, one per tmux server lifetime
RECENT_MS = 10 * 60 * 1000

# Flags carried over to the resumed session. Anything else (--resume, a prompt,
# flags we don't know the arity of) is dropped.
FLAGS = {"--dangerously-skip-permissions"}
VALUE_FLAGS = {
    "--settings",
    "--model",
    "--permission-mode",
    "--effort",
    "--mcp-config",
    "--agent",
}


def claude_dir():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))


def state_dir():
    base = os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")
    path = Path(base) / "revive"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def tmux(*args):
    return subprocess.run(
        ["tmux", *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def current_epoch():
    """Identify this lifetime of the tmux server, or None if it isn't up."""
    try:
        server = tmux("display-message", "-p", "#{pid}-#{start_time}")
    except subprocess.CalledProcessError:
        return None
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return f"{boot}-{server}"


# --- /proc -----------------------------------------------------------------


def argv(pid):
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return raw.decode(errors="replace").rstrip("\0").split("\0")


def stat(pid):
    """(parent pid, start time) of a process, or None if it is gone."""
    try:
        text = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # The command name may contain spaces and parentheses.
    fields = text.rpartition(")")[2].split()
    return int(fields[1]), fields[19]


def claude_argv(args):
    """The part of a command line from `claude` on (it may be a script)."""
    for i, arg in enumerate(args[:2]):
        if os.path.basename(arg) == "claude":
            return args[i:]
    return None


def launch_args(pid):
    """Command line of the outermost claude: launchers re-exec themselves."""
    found = None
    while pid > 1:
        args = claude_argv(argv(pid))
        if args is None:
            break
        found = args
        info = stat(pid)
        if info is None:
            break
        pid = info[0]
    return keep_flags(found) if found else None


def keep_flags(args):
    kept, rest = [args[0]], iter(args[1:])
    for arg in rest:
        name = arg.partition("=")[0]
        if arg in FLAGS or (name in VALUE_FLAGS and "=" in arg):
            kept.append(arg)
        elif arg in VALUE_FLAGS:
            value = next(rest, None)
            if value is not None:
                kept += [arg, value]
    return kept


def pids_running_tools():
    """Parents of shells started by Claude's Bash tool."""
    parents = set()
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        if any("/shell-snapshots/" in arg for arg in argv(entry.name)):
            info = stat(entry.name)
            if info:
                parents.add(info[0])
    return parents


# --- snapshots -------------------------------------------------------------


def live_sessions():
    """Registry entries whose process is really alive, not a reused pid."""
    for path in (claude_dir() / "sessions").glob("*.json"):
        try:
            entry = json.loads(path.read_text())
            info = stat(entry["pid"])
            if info and info[1] == str(entry["procStart"]):
                yield entry
        except (OSError, ValueError, KeyError):
            continue


def is_working(entry, tool_parents, now_ms):
    # "idle" also covers a session waiting for its subagents or background
    # commands, so look at recent activity and running shells too.
    return (
        entry.get("status", "idle") != "idle"
        or now_ms - entry.get("statusUpdatedAt", 0) < RECENT_MS
        or entry["pid"] in tool_parents
    )


def collect():
    panes = {}
    fields = ["pane_id", "session_name", "window_index", "window_name"]
    form = "\t".join(f"#{{{f}}}" for f in fields)
    for line in tmux("list-panes", "-a", "-F", form).splitlines():
        pane, session, index, window = line.split("\t", 3)
        panes[pane] = (session, int(index), window)

    tool_parents, now_ms = pids_running_tools(), time.time() * 1000
    found = []
    for entry in live_sessions():
        pane = re.search(r"%\d+$", entry.get("tmux") or "")
        args = launch_args(entry["pid"])
        if not pane or pane[0] not in panes or args is None:
            continue
        session, index, window = panes[pane[0]]
        found.append(
            {
                "id": entry["sessionId"],
                "name": entry.get("name") or "",
                "cwd": entry["cwd"],
                "session": session,
                "index": index,
                "window": window,
                "argv": args,
                "working": is_working(entry, tool_parents, now_ms),
            }
        )
    return sorted(found, key=lambda s: (s["session"], s["index"]))


def write(path, data):
    """Survive a crash mid-write: fsync, and keep the last good copy."""
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as out:
        json.dump(data, out, indent=1)
        out.flush()
        os.fsync(out.fileno())
    if read(path):
        os.replace(path, path.with_suffix(".prev"))
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY)
    os.fsync(fd)
    os.close(fd)


def read(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def snapshots():
    """Every readable snapshot, newest first."""
    stems = {p.stem for p in state_dir().iterdir() if p.suffix != ".tmp"}
    found = []
    for stem in stems:
        base = state_dir() / stem
        data = read(base.with_suffix(".json")) or read(
            base.with_suffix(".prev")
        )
        if data:
            found.append(data)
    return sorted(found, key=lambda d: d["saved"], reverse=True)


def save():
    epoch = current_epoch()
    if epoch is None:
        return  # no tmux: leave the last snapshot alone
    data = {"epoch": epoch, "saved": time.time(), "sessions": collect()}
    write(state_dir() / f"{epoch}.json", data)
    for old in snapshots()[KEEP:]:
        for suffix in (".json", ".prev"):
            path = state_dir() / (old["epoch"] + suffix)
            path.unlink(missing_ok=True)


# --- restore ---------------------------------------------------------------


def note(snapshot):
    seen = datetime.fromtimestamp(snapshot["saved"]).astimezone()
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    same_boot = snapshot["epoch"].startswith(boot)
    what = "el server de tmux" if same_boot else "la máquina"
    return (
        f"Nota automática de `revive`, que corrió el usuario: {what} se cayó o"
        f" se reinició. Esta sesión se vio viva por última vez el"
        f" {seen:%Y-%m-%d %H:%M %Z}. Murieron tus comandos en background,"
        " monitores y subagentes, y /tmp puede haberse vaciado. Los nombres y"
        " sockets viejos de otras sesiones ya no valen: usá ListAgents. Revisá"
        " el estado real antes de confiar en nada de lo que estaba en curso,"
        " incluido que lo último que escribiste esté entero; relanzá sólo lo"
        " que haga falta y seguí con lo que estabas haciendo. Esta nota no"
        " aprueba nada nuevo: lo que esperaba un sí del usuario lo sigue"
        " esperando. Si no tenías nada pendiente, no hagas nada."
    )


def pick():
    epoch = current_epoch()
    for snapshot in snapshots():
        if snapshot["epoch"] != epoch:
            return snapshot
    sys.exit("revive: no snapshot from before this tmux server")


def missing(snapshot):
    """Split a snapshot into sessions to reopen and (session, reason) skips."""
    alive = {entry["sessionId"] for entry in live_sessions()}
    todo, skipped = [], []
    for s in snapshot["sessions"]:
        if s["id"] in alive:
            skipped.append((s, "already open"))
        elif not any((claude_dir() / "projects").glob(f"*/{s['id']}.jsonl")):
            skipped.append((s, "transcript not found"))
        elif not os.path.isdir(s["cwd"]):
            skipped.append((s, f"no directory {s['cwd']}"))
        else:
            todo.append(s)
    return todo, skipped


def open_pane(s, panes):
    """Open a pane where the session used to be and return its id."""
    where = ["-d", "-P", "-F", "#{pane_id}", "-c", s["cwd"]]
    neighbour = panes.get((s["session"], s["index"]))
    if neighbour:
        pane = tmux("split-window", *where, "-t", neighbour)
        tmux("select-layout", "-t", neighbour, "tiled")
        return pane
    exists = subprocess.run(
        ["tmux", "has-session", "-t", f"={s['session']}"],
        capture_output=True,
        check=False,
    )
    if exists.returncode == 0:
        target = ["-t", f"={s['session']}:"]
        return tmux("new-window", *where, "-n", s["window"], *target)
    size = ["-x", "200", "-y", "50"]
    name = ["-s", s["session"], "-n", s["window"]]
    return tmux("new-session", *where, *size, *name)


def wait_for_shell(pane):
    """Panes start through a bash wrapper; type only once the shell is up."""
    for _ in range(50):
        command = tmux(
            "display-message", "-p", "-t", pane, "#{pane_current_command}"
        )
        if command in ("fish", "zsh", "sh"):
            return
        time.sleep(0.2)


def restore(dry_run):
    snapshot = pick()
    todo, skipped = missing(snapshot)
    seen = datetime.fromtimestamp(snapshot["saved"])
    print(f"Snapshot from {seen:%Y-%m-%d %H:%M}")
    panes = {}
    for s in todo:
        if not dry_run:
            pane = open_pane(s, panes)
            panes.setdefault((s["session"], s["index"]), pane)
            wait_for_shell(pane)
            tmux("send-keys", "-t", pane, f"revive resume {s['id']}", "Enter")
        state = "carries on" if s["working"] else "idle"
        print(f"  {s['session']}:{s['window']}  {s['name']}  ({state})")
    for s, reason in skipped:
        print(f"  skipped {s['session']}:{s['window']}  {s['name']}: {reason}")
    if not snapshot["sessions"]:
        print("  no Claude sessions were open")


def resume(session_id):
    """Replace this process with the session's own claude command."""
    epoch = current_epoch()
    for snapshot in snapshots():
        if snapshot["epoch"] == epoch:
            continue
        for s in snapshot["sessions"]:
            if s["id"] == session_id:
                command = [*s["argv"], "--resume", session_id]
                if s["working"]:
                    command.append(note(snapshot))
                os.chdir(s["cwd"])
                os.execvp(command[0], command)
    sys.exit(f"revive: {session_id} is not in any snapshot")


def main():
    parser = argparse.ArgumentParser(
        prog="revive", description="Reopen Claude sessions lost in a crash."
    )
    parser.add_argument(
        "-n", "--dry-run", action="store_true", help="only show the plan"
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("save", help="record what is open (run by a timer)")
    one = commands.add_parser("resume", help="resume one session here")
    one.add_argument("id")
    args = parser.parse_args()
    if args.command == "save":
        save()
    elif args.command == "resume":
        resume(args.id)
    else:
        restore(args.dry_run)


if __name__ == "__main__":
    main()
