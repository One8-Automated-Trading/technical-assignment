#!/usr/bin/env python3
"""Export the AI sessions of one project folder, whole, for the assignment hand-in.

You do not need to read this file: run it once at the end (README.md, "What you hand in").

    python3 export_sessions.py --project <assignment folder>
        [--out <dir>]       default: <project>/submission
        [--also <dir>]      another folder that held the same work (an old
                            location, a git worktree outside the folder); repeatable
        [--since <ISO>] [--until <ISO>]   a date alone means the whole UTC day
        [--home <dir>]      read app data below this directory instead of the
                            real home directory (used by the tests)

Writes into <out>:
    sessions.zip    every session that belongs to the project, as the app stored
                    it (prompts, replies, tool calls and their output), under
                    <app>/files/<its place below the home folder>. Apps that keep
                    all projects in one database get that session's rows as JSON
                    under <app>/extracted/<session>/.
    sessions.md     the readable index: each session, why it is in scope, its
                    files in the zip, and the prompts typed in it
    prompts.jsonl   the typed prompts, one JSON object per prompt, sorted by time:
                    {"ts": "2026-01-05T09:12:33.000Z" or null, "app": "...",
                     "session": "...", "source_file": "~/...", "in_folder": true,
                     "text": "..."}
and merges two optional files the candidate or an agent may put there:
    prompts_manual.md    prompts typed into web chats, filled in by hand
                         (an empty template is created when it is missing)
    prompts_extra.jsonl  records in the prompts.jsonl format, for an app this
                         script has no reader for

A session belongs to the project when it was started inside the project folder,
when its working directory was inside it at any point, or (for apps that store a
session as its own file) when the file names the folder anywhere: a file its
tools read or wrote there, a command run there. Session files are copied, never
changed; the script lists credential-looking strings it finds but removes nothing.
Prompts typed by an agent (sub-agent briefs) are not listed as typed, but their
sessions are in the archive.

Standard library only, Python 3.9+. Exit code 0 also when nothing is found;
non-zero only for a real error (bad arguments, output not writable).
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

VERIFIED = "verified against real files"
BEST_EFFORT = "best effort from documentation"

CASE_INSENSITIVE_FS = sys.platform in ("win32", "cygwin", "darwin")


# --------------------------------------------------------------------------
# Small helpers shared by the readers
# --------------------------------------------------------------------------

_ISO_RE = re.compile(
    r"^(\d{4})-(\d{1,2})-(\d{1,2})"
    r"(?:[T ](\d{1,2}):(\d{2})(?::(\d{2})(?:[.,](\d{1,9}))?)?)?"
    r"\s*(Z|[+-]\d{2}(?::?\d{2})?)?$",
    re.IGNORECASE,
)


def parse_ts(value, naive="utc"):
    """Return an aware UTC datetime for an epoch number or ISO-8601 string.

    Returns None when the value cannot be read as a time. `naive` says how to
    read a string that carries no zone: "utc", or "local" for files written in
    the machine's local time.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if re.match(r"^\d{9,19}(\.\d+)?$", text):
            value = float(text)
        else:
            return _parse_iso(text, naive)
    if isinstance(value, (int, float)):
        number = float(value)
        if number <= 0:
            return None
        for limit, scale in ((1e17, 1e9), (1e14, 1e6), (1e11, 1e3)):
            if number >= limit:
                number /= scale
                break
        try:
            return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=number)
        except (OverflowError, ValueError):
            return None
    return None


def _parse_iso(text, naive):
    match = _ISO_RE.match(text)
    if not match:
        return None
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    micro = int((fraction or "0")[:6].ljust(6, "0"))
    try:
        stamp = datetime(int(year), int(month), int(day), int(hour or 0),
                         int(minute or 0), int(second or 0), micro)
        if zone is None:
            if naive == "local":
                return stamp.astimezone(timezone.utc)
            return stamp.replace(tzinfo=timezone.utc)
        if zone in ("Z", "z"):
            return stamp.replace(tzinfo=timezone.utc)
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:4] or 0))
        return (stamp - sign * offset).replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def format_ts(stamp):
    if stamp is None:
        return None
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (stamp.microsecond // 1000)


def uri_to_path(uri):
    """file:///home/me/x -> /home/me/x, file:///c%3A/x -> c:/x; other schemes -> None."""
    if not isinstance(uri, str):
        return None
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return None
    path = unquote(parsed.path)
    if parsed.netloc and parsed.netloc != "localhost":
        path = "//" + parsed.netloc + path
    if re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return path


def norm_path(path):
    """Normalise a path string for comparison; works for foreign-style paths too."""
    text = str(path).strip().replace("\\", "/")
    text = re.sub(r"/{2,}", "/", text)
    if len(text) > 1:
        text = text.rstrip("/")
    if re.match(r"^[A-Za-z]:", text):
        text = text[0].lower() + text[1:]
    return text.casefold() if CASE_INSENSITIVE_FS else text


def read_json(path):
    with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
        return json.load(handle)


def iter_jsonl(path, wanted=None):
    """Yield (line_number, object) for each JSON object line.

    `wanted(line)` is a cheap text test run before parsing; lines that fail it
    are skipped. Lines that are not valid JSON are skipped as well: session
    logs are appended to live and may end in a half-written line.
    """
    with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            if wanted is not None and not wanted(line):
                continue
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield number, obj


def text_of_blocks(content, kinds=("text",)):
    """Join the text of content blocks of the given kinds ([{type, text}, ...])."""
    if isinstance(content, str):
        return content
    parts = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") in kinds:
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
    return "\n".join(parts)


def open_sqlite(path):
    """Open a SQLite file read-only. Returns (connection, cleanup function).

    The app may be running and hold the database open, so a failed read-only
    open falls back to a private temporary copy (with its -wal/-shm files).
    """
    path = Path(path)
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path.as_posix().replace("?", "%3f").replace("#", "%23"),
                               uri=True, timeout=2)
        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
        return conn, conn.close
    except sqlite3.Error:
        pass
    tmp = tempfile.mkdtemp(prefix="session-log-")
    for suffix in ("", "-wal", "-shm"):
        source = Path(str(path) + suffix)
        if source.exists():
            shutil.copy2(str(source), os.path.join(tmp, "db" + suffix))
    conn = sqlite3.connect(os.path.join(tmp, "db"), timeout=2)

    def cleanup():
        conn.close()
        shutil.rmtree(tmp, ignore_errors=True)

    try:
        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
    except sqlite3.Error:
        cleanup()
        raise
    return conn, cleanup


def sqlite_tables(conn):
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def as_text(value):
    """SQLite values may be TEXT or BLOB; return str."""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


class Context(object):
    """The run's inputs: home directory, project folder and the scope test."""

    def __init__(self, project, home, also=(), use_env=True):
        self.project = Path(project)
        self.home = Path(home)
        self.use_env = use_env
        roots = set()
        for folder in [self.project] + [Path(p) for p in also]:
            folder = Path(os.path.abspath(str(folder)))
            roots.add(norm_path(folder))
            try:
                roots.add(norm_path(os.path.realpath(str(folder))))
            except OSError:
                pass
        self.roots = sorted(roots)
        self.root_paths = [Path(os.path.abspath(str(p))) for p in [self.project] + list(also)]
        self._cache = {}
        self._dirs = None
        self.cursor_sessions = set()    # Cursor chats already exported, by id

    def project_dirs(self, limit=5000):
        """The project folders and their sub-folders, as path strings.

        Some apps name a session's storage by a hash of its working directory,
        so sessions started in a sub-folder are found only by trying each
        candidate. Hidden and dependency folders are skipped.
        """
        if self._dirs is None:
            found = []
            skip = {"node_modules", "__pycache__", "venv", "env", "target", "build", "dist"}
            for root in self.root_paths:
                for variant in (str(root), os.path.realpath(str(root))):
                    if variant not in found:
                        found.append(variant)
                for current, names, _files in os.walk(str(root)):
                    names[:] = sorted(n for n in names if not n.startswith(".") and n not in skip)
                    found.extend(os.path.join(current, name) for name in names)
                    if len(found) >= limit:
                        break
            self._dirs = found[:limit]
        return self._dirs

    def data_home(self, env_name, *default):
        """An app's data folder: its environment override, else home/<default...>."""
        override = self.env(env_name)
        return Path(override) if override else self.home.joinpath(*default)

    def env(self, name):
        """An environment override such as CODEX_HOME; ignored when --home is given."""
        if not self.use_env:
            return None
        return os.environ.get(name) or None

    def _match(self, normalised):
        for root in self.roots:
            if normalised == root or normalised.startswith(root.rstrip("/") + "/"):
                return True
        return False

    def inside(self, path):
        """True when `path` (a directory recorded by an app) is the project or below it."""
        if not path or not isinstance(path, str):
            return False
        hit = self._cache.get(path)
        if hit is None:
            hit = self._match(norm_path(path))
            if not hit and os.path.isabs(path):
                try:
                    hit = self._match(norm_path(os.path.realpath(path)))
                except (OSError, ValueError):
                    hit = False
            self._cache[path] = hit
        return hit

    def mention_patterns(self):
        """Byte patterns for the project folders as they appear inside a session file.

        A path is matched only as a whole folder name: `assignment` does not match
        `assignment-old`. JSON escapes backslashes, so Windows paths are tried in
        both forms, and `~/...` covers prompts that name the folder that way.
        """
        if getattr(self, "_mentions", None) is None:
            variants = set()
            home = str(self.home).rstrip("/\\")
            for root in self.root_paths:
                for text in (str(root), os.path.realpath(str(root))):
                    text = text.rstrip("/\\")
                    if len(text) < 4:
                        continue
                    forms = {text, text.replace("\\", "/")}
                    if "\\" in text:
                        forms.add(text.replace("\\", "\\\\"))
                    if home and text.startswith(home + os.sep):
                        forms.add("~" + text[len(home):].replace("\\", "/"))
                    variants.update(forms)
            flags = re.IGNORECASE if CASE_INSENSITIVE_FS else 0
            self._mentions = [re.compile(re.escape(v.encode("utf-8")) + rb"(?![A-Za-z0-9_-])", flags)
                              for v in sorted(variants)]
        return self._mentions

    def mention_patterns_text(self):
        """The same patterns, for text already read."""
        if getattr(self, "_mentions_text", None) is None:
            self._mentions_text = [re.compile(p.pattern.decode("utf-8"), p.flags & re.IGNORECASE)
                                   for p in self.mention_patterns()]
        return self._mentions_text

    def mentions(self, path):
        """True when the file names one of the project folders anywhere: a tool call that read or
        wrote a file there, a command run there, a prompt that names it."""
        try:
            with open(str(path), "rb") as handle:
                data = handle.read()
        except OSError:
            return False
        return any(p.search(data) for p in self.mention_patterns())

    def show(self, path):
        """Path for output: the home prefix replaced by ~, forward slashes."""
        text = str(path)
        home = str(self.home)
        if norm_path(text) == norm_path(home):
            return "~"
        if norm_path(text).startswith(norm_path(home).rstrip("/") + "/"):
            text = "~" + text[len(home.rstrip("/\\")):]
        return text.replace("\\", "/")

    def vscode_user_dirs(self, products):
        """Existing `User` directories of VS Code family editors, as (product, path)."""
        found = []
        bases = [
            self.home / "Library" / "Application Support",   # macOS
            self.home / ".config",                            # Linux
            self.home / "AppData" / "Roaming",                # Windows
        ]
        for extra in (self.env("APPDATA"), self.env("XDG_CONFIG_HOME")):
            if extra and Path(extra) not in bases:
                bases.append(Path(extra))
        for product in products:
            for base in bases:
                user = base / product / "User"
                if user.is_dir():
                    found.append((product, user))
        return found


class Session(object):
    """One session of one app that belongs to the project, and what goes into the archive for it."""

    def __init__(self, app, sid):
        self.app = app
        self.id = sid
        self.files = []         # files and folders copied whole, stored at their place below the home folder
        self.extracts = []      # (name, object): rows read out of a database the app shares between projects
        self.launcher = None    # how the app says the session was started, as the app records it
        self.reason = None      # why it is in scope: started / worked / mentions the folder
        self.times = []         # datetimes seen in the session, for the time window
        self.archived = []      # names in the zip, filled when it is written


class Result(object):
    """What one reader found; the driver turns these into the output and summary."""

    def __init__(self, app, status, archives=True):
        self.app = app
        self.status = status
        self.archives = archives    # False for the hand-filled files, which have no sessions
        self.prompts = []       # dicts: ts (datetime or None), app, session, source, text, in_folder
        self.sessions = {}      # session id -> Session
        self.unparsed = []      # (path shown, reason)
        self.present = False    # the app's data location exists on this machine
        self.examined = 0       # session files or records looked at
        self.notes = []
        self.crashed = None

    def session(self, sid):
        sid = str(sid) if sid not in (None, "") else "unknown"
        if sid not in self.sessions:
            self.sessions[sid] = Session(self.app, sid)
        return self.sessions[sid]

    def attach(self, sid, path, reason=None):
        """Put a session file or folder into the archive, whole."""
        session = self.session(sid)
        if Path(path) not in session.files:
            session.files.append(Path(path))
        session.reason = session.reason or reason

    def extract(self, sid, name, obj, reason=None):
        """Put rows read out of a shared database into the archive, as JSON."""
        session = self.session(sid)
        session.extracts.append((name, obj))
        session.reason = session.reason or reason

    def add(self, ts, session, source, text, app=None, in_folder=True):
        if not isinstance(text, str) or not text.strip():
            return
        sid = str(session) if session not in (None, "") else "unknown"
        if self.archives:
            entry = self.session(sid)
            if ts is not None:
                entry.times.append(ts)
        self.prompts.append({
            "ts": ts,
            "app": app or self.app,
            "session": sid,
            "source": source,
            "text": text,
            "in_folder": bool(in_folder),
        })

    def fail(self, path, exc):
        reason = exc if isinstance(exc, str) else "%s: %s" % (type(exc).__name__, exc)
        self.unparsed.append((path, reason[:200]))


# --------------------------------------------------------------------------
# Claude Code -- verified against real files
# --------------------------------------------------------------------------
# ~/.claude/projects/<slug>/<session>.jsonl, one JSON object per line. Checked
# against real 2.1.x session files:
#   * a typed prompt is {"type":"user","message":{"content": "<text>"},
#     "timestamp","cwd","sessionId","uuid"}; content may also be a list of
#     blocks (text / image) on other versions;
#   * tool results are type "user" too: content is a list holding tool_result
#     blocks and the line carries "toolUseResult";
#   * injected lines carry isMeta, isCompactSummary or isVisibleInTranscriptOnly,
#     or an "origin" whose kind is not "human", or start with a wrapper tag
#     (<task-notification>, <system-reminder>, <local-command-stdout>, ...);
#   * a prompt typed while the model was busy can be stored only as
#     {"type":"attachment","attachment":{"type":"queued_command",
#     "commandMode":"prompt","prompt": "<text>"}} -- about one prompt in seven
#     in the files checked, so skipping these loses real prompts;
#   * a slash command is "<command-name>/x</command-name>...<command-args>..";
#     it is exported as "/x args" (what was typed). Its expansion is an isMeta
#     line and is dropped. Commands answered locally (followed by
#     <local-command-stdout>) never reach the model and are dropped;
#   * subagent traffic has isSidechain true or lives in <session>/subagents/.

_CLAUDE_INJECTED_TAGS = (
    "task-notification", "system-reminder", "local-command-stdout",
    "local-command-stderr", "local-command-caveat", "bash-input", "bash-stdout",
    "bash-stderr", "user-prompt-submit-hook", "agent-message", "teammate-message",
    "ide_opened_file", "ide_selection", "ide_diagnostics", "command-stdout",
    "command-stderr", "session-start-hook", "tools-used-before-summary",
)
_CLAUDE_INJECTED_RE = re.compile(r"^\s*<(%s)[\s>]" % "|".join(_CLAUDE_INJECTED_TAGS))
_CLAUDE_COMMAND_RE = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_CLAUDE_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_CLAUDE_CWD_RE = re.compile(r'"cwd"\s*:\s*("(?:[^"\\]|\\.)*")')
_CLAUDE_OLD_CAVEAT = "Caveat: The messages below were generated by the user while running local commands"


def _claude_classify(text):
    """Return ("prompt", text), ("command", "/x args"), ("local-output", None) or ("skip", None)."""
    if not isinstance(text, str) or not text.strip():
        return "skip", None
    head = text.lstrip()
    if head.startswith("<local-command-std"):
        return "local-output", None
    if head.startswith("<command-name>") or head.startswith("<command-message>"):
        name = _CLAUDE_COMMAND_RE.search(text)
        if not name or not name.group(1).strip():
            return "skip", None
        args = _CLAUDE_ARGS_RE.search(text)
        typed = name.group(1).strip()
        if not typed.startswith("/"):
            typed = "/" + typed
        if args and args.group(1).strip():
            typed += " " + args.group(1).strip()
        return "command", typed
    if _CLAUDE_INJECTED_RE.match(text):
        return "skip", None
    if head.startswith("[Request interrupted by user") or head.startswith(_CLAUDE_OLD_CAVEAT):
        return "skip", None
    return "prompt", text


def _claude_human_origin(holder):
    origin = holder.get("origin")
    if isinstance(origin, dict):
        return origin.get("kind") in (None, "human")
    return True


def _claude_line(obj):
    """Return (kind, text) for one session line; see _claude_classify for kinds."""
    kind = obj.get("type")
    if obj.get("isSidechain"):
        return "skip", None
    if kind == "user":
        if (obj.get("isMeta") or obj.get("isCompactSummary")
                or obj.get("isVisibleInTranscriptOnly") or "toolUseResult" in obj):
            return "skip", None
        if not _claude_human_origin(obj):
            return "skip", None
        message = obj.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                return "skip", None
            blocks = [b.get("text") for b in content
                      if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
            if len(blocks) == 1:
                return _claude_classify(blocks[0])
            # several blocks: the editor integration adds its own context blocks
            kept = [b for b in blocks if _claude_classify(b)[0] == "prompt"]
            return ("prompt", "\n".join(kept)) if kept else ("skip", None)
        return _claude_classify(content)
    if kind == "attachment":
        attachment = obj.get("attachment")
        if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
            return "skip", None
        if attachment.get("isMeta") or attachment.get("commandMode", "prompt") != "prompt":
            return "skip", None
        if not _claude_human_origin(attachment):
            return "skip", None
        found, text = _claude_classify(text_of_blocks(attachment.get("prompt")))
        return (found, text) if found == "prompt" else ("skip", None)
    return "skip", None


def read_claude_code(ctx, res):
    bases = [ctx.home / ".claude" / "projects", ctx.home / ".config" / "claude" / "projects"]
    for override in (ctx.env("CLAUDE_CONFIG_DIR") or "").split(","):
        if override.strip():
            bases.append(Path(override.strip()) / "projects")
    seen_ids = set()
    wanted = lambda line: '"user"' in line or "queued_command" in line  # noqa: E731
    for base in bases:
        if not base.is_dir():
            continue
        res.present = True
        for path in sorted(base.glob("*/*.jsonl")):
            res.examined += 1
            try:
                _claude_file(ctx, res, path, wanted, seen_ids)
            except Exception as exc:  # one bad file must not stop the rest
                res.fail(ctx.show(path), exc)


_CLAUDE_ENTRY_RE = re.compile(r'"entrypoint"\s*:\s*"([^"]*)"')


def _claude_file(ctx, res, path, wanted, seen_ids):
    """One session file. It is in scope when it started in the project, its working directory was
    in the project at some point, or it names the project folder anywhere (a file its tools read or
    wrote, a command run there). Then the whole file goes into the archive, with the session's
    folder of sub-agent transcripts and stored tool results, and every typed prompt is listed;
    `in_folder` says whether the session's working directory was inside the project when it was typed."""
    started_inside = None   # decided by the first working directory in the file
    ever_inside = named = False
    launcher = None
    pending = None          # a slash command waiting to see whether it was local
    found = []
    shown = ctx.show(path)
    with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            cwd_match = _CLAUDE_CWD_RE.search(line)
            if cwd_match:
                try:
                    cwd_here = ctx.inside(json.loads(cwd_match.group(1)))
                except ValueError:
                    cwd_here = False
                if started_inside is None:
                    started_inside = cwd_here
                ever_inside = ever_inside or cwd_here
            if not named and any(p.search(line) for p in ctx.mention_patterns_text()):
                named = True
            if launcher is None:
                entry = _CLAUDE_ENTRY_RE.search(line)
                if entry:
                    launcher = entry.group(1)
            if not wanted(line):
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("type") not in ("user", "attachment"):
                continue
            kind, text = _claude_line(obj)
            if obj.get("type") == "user" and pending is not None:
                if kind != "local-output":
                    found.append(pending)
                pending = None
            if kind not in ("prompt", "command"):
                continue
            uid = obj.get("uuid")
            if uid:
                if uid in seen_ids:     # resumed sessions repeat earlier lines
                    continue
                seen_ids.add(uid)
            here = bool(started_inside or ctx.inside(obj.get("cwd")))
            record = (parse_ts(obj.get("timestamp")), obj.get("sessionId") or path.stem, here, text)
            if kind == "command":
                pending = record
            else:
                found.append(record)
    if pending is not None:
        found.append(pending)
    if started_inside:
        reason = "started in the folder"
    elif ever_inside:
        reason = "worked in the folder"
    elif named:
        reason = "names the folder"
    else:
        return
    sid = path.stem
    res.attach(sid, path, reason)
    side = path.with_suffix("")     # <session>/subagents/ and <session>/tool-results/
    if side.is_dir():
        res.attach(sid, side)
    res.session(sid).launcher = launcher
    for ts, _session, here, text in found:
        res.add(ts, sid, shown, text, in_folder=here)


# --------------------------------------------------------------------------
# OpenAI Codex CLI -- verified against real files
# --------------------------------------------------------------------------
# From the Codex source (codex-rs: protocol/src/protocol.rs, rollout/src/
# recorder.rs and policy.rs), and checked on 2026-12-02 against real rollouts
# of Codex 0.159 (codex-tui, codex_exec and VS Code clients, sub-agent threads).
#   ~/.codex/sessions/YYYY/MM/DD/rollout-<time>-<id>.jsonl, archived_sessions/
#   each line is {"timestamp", "type", "payload"}:
#     session_meta  payload.id, payload.cwd, payload.source ("cli", "vscode",
#                   "exec", or {"subagent": ...} for threads an agent started)
#     turn_context  payload.cwd of the turn
#     event_msg     payload.type "user_message": payload.message is the typed
#                   text. Newer "paginated" rollouts store it instead as
#                   payload.type "item_completed" with item.type "UserMessage"
#                   and item.content [{"type": "text", "text": ...}].
# Injected context (AGENTS.md, <environment_context>, ...) sits in
# response_item lines, which are not read. Rollouts from before the wrapper
# format record no working directory and are skipped, as are compressed
# .jsonl.zst rollouts. A custom /prompts: command is stored already expanded
# and cannot be told from typed text.

_CODEX_IDE_MARKER = "## My request for Codex:"
_CODEX_AGENT_THREADS = ("subagent", "guardian_review", "memory_consolidation")


def read_codex(ctx, res):
    base = ctx.data_home("CODEX_HOME", ".codex")
    folders = [base / "sessions", base / "archived_sessions"]
    if not any(folder.is_dir() for folder in folders):
        return
    res.present = True
    marks = ("session_meta", "turn_context", "user_message", "UserMessage")
    wanted = lambda line: any(mark in line for mark in marks)  # noqa: E731
    seen = set()
    no_cwd = 0
    for folder in folders:
        compressed = len(list(folder.rglob("rollout-*.jsonl.zst")))
        if compressed:
            res.notes.append("%d compressed rollout(s) (.jsonl.zst) in %s not read; decompress them and re-run"
                             % (compressed, ctx.show(folder)))
        for path in sorted(folder.rglob("rollout-*.jsonl")):
            res.examined += 1
            try:
                if _codex_file(ctx, res, path, wanted, seen) is False:
                    no_cwd += 1
            except Exception as exc:
                res.fail(ctx.show(path), exc)
    if no_cwd:
        res.notes.append("%d rollout file(s) record no working directory (old format) and were skipped" % no_cwd)


def _codex_file(ctx, res, path, wanted, seen):
    """Read one rollout; returns False when it has no session_meta line.

    The rollout goes into the archive whole when it started in the project, a turn ran there, or
    it names the project folder anywhere. Threads an agent started (sub-agents, reviews) go in too,
    since they are part of the work, but their opening brief was written by an agent, so no prompt
    of theirs is listed as typed."""
    session = launcher = None
    has_meta = started_inside = cwd_inside = ever_inside = by_agent = False
    plain, items = [], []
    for _number, obj in iter_jsonl(path, wanted):
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = obj.get("type")
        if kind == "session_meta" and not has_meta:
            has_meta = True
            source = payload.get("source")
            by_agent = ((isinstance(source, dict) and ("subagent" in source or "internal" in source))
                        or payload.get("thread_source") in _CODEX_AGENT_THREADS)
            launcher = "%s (%s)" % (payload.get("originator") or "?",
                                    "agent" if by_agent else source if isinstance(source, str) else "?")
            session = payload.get("id") or payload.get("session_id")
            started_inside = cwd_inside = ever_inside = ctx.inside(payload.get("cwd"))
        elif kind == "turn_context" and isinstance(payload.get("cwd"), str):
            cwd_inside = ctx.inside(payload["cwd"])
            ever_inside = ever_inside or cwd_inside
        elif kind == "event_msg" and has_meta and not by_agent:
            ts = parse_ts(obj.get("timestamp"))
            here = started_inside or cwd_inside
            if payload.get("type") == "user_message":
                if payload.get("kind") not in ("user_instructions", "environment_context"):
                    plain.append((ts, payload.get("message"), here))
            elif payload.get("type") == "item_completed":
                item = payload.get("item")
                if isinstance(item, dict) and item.get("type") == "UserMessage":
                    items.append((ts, text_of_blocks(item.get("content")), here))
    if not has_meta:
        return False
    if started_inside:
        reason = "started in the folder"
    elif ever_inside:
        reason = "worked in the folder"
    elif ctx.mentions(path):
        reason = "names the folder"
    else:
        return True
    sid = session or path.stem
    res.attach(sid, path, reason)
    res.session(sid).launcher = launcher
    for ts, text, here in plain or items:
        if not isinstance(text, str):
            continue
        if _CODEX_IDE_MARKER in text:       # editor clients put their context first
            text = text.split(_CODEX_IDE_MARKER, 1)[1].lstrip()
        key = (format_ts(ts), text)
        if ts is not None and key in seen:  # forked and resumed threads repeat history
            continue
        seen.add(key)
        res.add(ts, sid, ctx.show(path), text, in_folder=here)
    return True


# --------------------------------------------------------------------------
# Gemini CLI -- best effort from documentation
# --------------------------------------------------------------------------
# From the gemini-cli source (core/src/config/storage.ts, projectRegistry.ts,
# services/chatRecordingService.ts, core/logger.ts). Not run against real files.
#   ~/.gemini/tmp/<id>/ per project. <id> is a short name whose folder is
#   given by <id>/.project_root or ~/.gemini/projects.json, or (older) the
#   sha256 of the project folder path.
#     logs.json          [{"sessionId", "type": "user", "message", "timestamp"}]
#                        the raw input line of interactive sessions, slash
#                        commands included -- the preferred source
#     chats/session-*.json   {"sessionId", "messages": [{"id", "timestamp",
#                            "type": "user", "content": str or parts}]}
#     chats/session-*.jsonl  the same as one record per line
#   Chat files are used only for sessions missing from logs.json, because they
#   hold the processed prompt (commands expanded, @files inlined). Tool results
#   are recorded as "user" messages with functionResponse parts and are
#   dropped; sub-agent chats (kind "subagent", stored one folder deeper) too.

_GEMINI_FILES_MARKER = "--- Content from referenced files ---"


def read_gemini(ctx, res):
    override = ctx.env("GEMINI_CLI_HOME")
    bases = [(Path(override) if override else ctx.home) / ".gemini", ctx.home / ".cache" / ".gemini"]
    hashes = None
    for base in bases:
        tmp = base / "tmp"
        if not tmp.is_dir():
            continue
        res.present = True
        registry = {}
        try:
            for path, name in read_json(base / "projects.json").get("projects", {}).items():
                registry[name] = path
        except (OSError, ValueError, AttributeError):
            pass
        for folder in sorted(p for p in tmp.iterdir() if p.is_dir()):
            marker = folder / ".project_root"
            if marker.is_file():
                ours = ctx.inside(marker.read_text(encoding="utf-8", errors="replace").strip())
            elif folder.name in registry:
                ours = ctx.inside(registry[folder.name])
            elif re.match(r"^[0-9a-f]{64}$", folder.name):
                if hashes is None:
                    hashes = {hashlib.sha256(d.encode("utf-8")).hexdigest() for d in ctx.project_dirs()}
                ours = folder.name in hashes
            else:
                ours = False
            if ours:
                _gemini_project(ctx, res, folder)


def _gemini_project(ctx, res, folder):
    """Gemini keeps one folder per project. Each session carries the project's input log and its own
    chat file, sub-agent chats included (their prompts are not listed as typed)."""
    logged = set()
    logs = folder / "logs.json"
    if logs.is_file():
        res.examined += 1
        try:
            for entry in read_json(logs):
                if isinstance(entry, dict) and entry.get("type") == "user":
                    logged.add(entry.get("sessionId"))
                    res.attach(entry.get("sessionId"), logs, "started in the folder")
                    res.add(parse_ts(entry.get("timestamp")), entry.get("sessionId"), ctx.show(logs),
                            entry.get("message"))
        except Exception as exc:
            res.fail(ctx.show(logs), exc)
    chats = folder / "chats"
    seen = set()
    for path in sorted(chats.glob("session-*.json")) + sorted(chats.glob("session-*.jsonl")):
        res.examined += 1
        try:
            records = [read_json(path)] if path.suffix == ".json" else [o for _n, o in iter_jsonl(path)]
            session = kind = None
            messages = []
            for record in records:
                if not isinstance(record, dict):
                    continue
                if session is None and isinstance(record.get("sessionId"), str):
                    session, kind = record["sessionId"], record.get("kind")
                if isinstance(record.get("id"), str) and "type" in record:
                    messages.append(record)
                for holder in (record, record.get("$set")):
                    if isinstance(holder, dict) and isinstance(holder.get("messages"), list):
                        messages.extend(holder["messages"])
            session = session or path.stem
            res.attach(session, path, "started in the folder")
            if kind == "subagent" or session in logged:
                continue
            for message in messages:
                if not isinstance(message, dict) or message.get("type") != "user":
                    continue
                if (session, message.get("id")) in seen:    # a resumed .json is copied to .jsonl
                    continue
                seen.add((session, message.get("id")))
                res.add(parse_ts(message.get("timestamp")), session, ctx.show(path), _gemini_text(message))
        except Exception as exc:
            res.fail(ctx.show(path), exc)


def _gemini_text(message):
    def parts_of(content):
        return content if isinstance(content, list) else [content]

    if any(isinstance(p, dict) and "functionResponse" in p for p in parts_of(message.get("content"))):
        return None
    texts = []
    for part in parts_of(message.get("displayContent") or message.get("content")):
        piece = part if isinstance(part, str) else part.get("text") if isinstance(part, dict) else None
        if not isinstance(piece, str):
            continue
        if piece.strip().startswith(_GEMINI_FILES_MARKER):
            break       # what follows are the contents of @-referenced files
        texts.append(piece)
    text = "".join(texts)
    if text.lstrip().startswith(("<session_context>", "<hook_context>")):
        return None
    return text


# --------------------------------------------------------------------------
# GitHub Copilot CLI -- best effort from documentation
# --------------------------------------------------------------------------
# The CLI is closed source; this follows GitHub's published session-event
# schema (github/copilot-sdk, generated/session-events.ts), the CLI's
# config-directory reference and third-party parsers. Not run against real
# files. VS Code's agent-host sessions use the same store.
#   ~/.copilot/session-state/<sessionId>/events.jsonl  (older: <id>.jsonl)
#   ~/.copilot/session-state/<sessionId>/workspace.yaml   "cwd: <folder>"
#   {"type": "session.start", "data": {"sessionId", "context": {"cwd"}}}
#   {"type": "user.message", "timestamp", "data": {"content": "<as typed>",
#     "source": absent for a person, e.g. "skill-x" / "agent-x" otherwise}}
# Messages with an agentId, agentAuthored or isAutopilotContinuation are not
# the human's. Any other non-empty "source" is skipped and listed in the notes.

def read_copilot_cli(ctx, res):
    base = ctx.data_home("COPILOT_HOME", ".copilot") / "session-state"
    if not base.is_dir():
        return
    res.present = True
    wanted = lambda line: '"session.' in line or "user.message" in line  # noqa: E731
    skipped = {}
    for path in sorted(base.glob("*/events.jsonl")) + sorted(base.glob("*.jsonl")):
        res.examined += 1
        try:
            _copilot_file(ctx, res, path, wanted, skipped)
        except Exception as exc:
            res.fail(ctx.show(path), exc)
    for source in sorted(skipped):
        res.notes.append("%d message(s) with source %r skipped as not typed by a person" % (skipped[source], source))


def _copilot_file(ctx, res, path, wanted, skipped):
    nested = path.name == "events.jsonl"
    session = path.parent.name if nested else path.stem
    fallback = False
    if nested and (path.parent / "workspace.yaml").is_file():
        text = (path.parent / "workspace.yaml").read_text(encoding="utf-8", errors="replace")
        match = re.search(r"^cwd:\s*(.+?)\s*$", text, re.M)
        if match:
            fallback = ctx.inside(match.group(1).strip("'\""))
    started = None
    here = ever = False
    found = []
    for _number, obj in iter_jsonl(path, wanted):
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        kind = obj.get("type")
        cwd = None
        if kind in ("session.start", "session.resume"):
            context = data.get("context") if isinstance(data.get("context"), dict) else {}
            cwd = context.get("cwd")
            if kind == "session.start" and isinstance(data.get("sessionId"), str):
                session = data["sessionId"]
        elif kind == "session.context_changed":
            cwd = data.get("cwd")
        if isinstance(cwd, str):
            here = ctx.inside(cwd)
            ever = ever or here
            if started is None:
                started = here
        if kind != "user.message":
            continue
        if (obj.get("agentId") or obj.get("checkpoint") or data.get("agentAuthored")
                or data.get("isAutopilotContinuation")):
            continue
        source = data.get("source")
        if source not in (None, "", "user"):
            skipped[str(source)] = skipped.get(str(source), 0) + 1
            continue
        text = data.get("content")
        if isinstance(text, str) and re.match(r"^\s*<(system_notification|skill-context)\b", text):
            continue
        inside = (started or here) if started is not None else fallback
        found.append((parse_ts(obj.get("timestamp")), text, inside))
    if started or (started is None and fallback):
        reason = "started in the folder"
    elif ever:
        reason = "worked in the folder"
    elif ctx.mentions(path):
        reason = "names the folder"
    else:
        return
    res.attach(session, path.parent if nested else path, reason)
    for ts, text, inside in found:
        res.add(ts, session, ctx.show(path), text, in_folder=inside)


# --------------------------------------------------------------------------
# VS Code family: which workspaceStorage folders belong to the project
# --------------------------------------------------------------------------

def vscode_workspaces(ctx, user_dir):
    """Yield workspaceStorage/<id> folders whose workspace lies inside the project.

    workspace.json holds {"folder": "file:///..."} or, for a multi-root
    workspace, {"workspace": "file:///.../x.code-workspace"}. A multi-root
    workspace counts only when all its folders are inside the project, so that
    chats about other folders are not exported. Remote workspaces
    (vscode-remote://) keep their chats on the client and never match here.
    """
    storage = Path(user_dir) / "workspaceStorage"
    if not storage.is_dir():
        return
    for ws in sorted(storage.iterdir()):
        meta = ws / "workspace.json"
        if not meta.is_file():
            continue
        try:
            data = read_json(meta)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        folders = []
        if isinstance(data.get("folder"), str):
            folders.append(uri_to_path(data["folder"]))
        elif isinstance(data.get("workspace"), str):
            ws_file = uri_to_path(data["workspace"])
            try:
                listed = read_json(ws_file).get("folders") if ws_file else None
            except (OSError, ValueError, AttributeError):
                listed = None
            for item in listed or []:
                path = item.get("path") if isinstance(item, dict) else None
                if not isinstance(path, str):
                    folders.append(None)
                else:
                    folders.append(os.path.normpath(os.path.join(os.path.dirname(ws_file), path)))
        if folders and all(ctx.inside(f) for f in folders):
            yield ws


def _loads(value):
    """JSON from a SQLite TEXT or BLOB value; None when it is not JSON."""
    value = as_text(value)
    if not isinstance(value, str):
        return None
    try:
        return json.loads(value)
    except ValueError:
        return None


def _kv_range(conn, table, prefix):
    """Rows whose key starts with prefix, in key order (uses the key index)."""
    return conn.execute("SELECT key, value FROM %s WHERE key >= ? AND key < ? ORDER BY key" % table,
                        (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)))


# --------------------------------------------------------------------------
# GitHub Copilot Chat in VS Code -- best effort from documentation
# --------------------------------------------------------------------------
# From the VS Code source (chat/common/model/chatSessionStore.ts, chatModel.ts,
# objectMutationLog.ts). Not run against real files.
#   <User>/workspaceStorage/<id>/chatSessions/<sessionId>.json   (older)
#     {"sessionId", "requests": [{"timestamp": ms,
#       "message": {"text": "<as typed, with @participant and /command>"}}]}
#   <User>/workspaceStorage/<id>/chatSessions/<sessionId>.jsonl  (newer)
#     a mutation log of the same object: {"kind": 0, "v": state},
#     {"kind": 1, "k": path, "v": value} set, {"kind": 2, "k": path, "v": [..],
#     "i": n} truncate to n then append, {"kind": 3, "k": path} delete.
# Chats of a window with no folder open are stored elsewhere and not read.

def _walk(state, path):
    for step in path:
        if isinstance(state, dict) and isinstance(step, str):
            state = state.get(step)
        elif isinstance(state, list) and isinstance(step, int) and 0 <= step < len(state):
            state = state[step]
        else:
            return None
    return state


def _assign(parent, step, value):
    if isinstance(parent, dict) and isinstance(step, str):
        parent[step] = value
    elif isinstance(parent, list) and isinstance(step, int):
        if 0 <= step < len(parent):
            parent[step] = value
        elif step == len(parent):
            parent.append(value)


def replay_mutation_log(path):
    state = None
    for _number, entry in iter_jsonl(path):
        kind = entry.get("kind")
        key = entry.get("k") if isinstance(entry.get("k"), list) else []
        if kind == 0:
            state = entry.get("v")
        elif state is None or not key:
            continue
        elif kind == 1:
            _assign(_walk(state, key[:-1]), key[-1], entry.get("v"))
        elif kind == 2:
            parent = _walk(state, key[:-1])
            items = _walk(parent, key[-1:])
            items = list(items) if isinstance(items, list) else []
            if isinstance(entry.get("i"), int):
                del items[entry["i"]:]
            if isinstance(entry.get("v"), list):
                items.extend(entry["v"])
            _assign(parent, key[-1], items)
        elif kind == 3:
            parent = _walk(state, key[:-1])
            if isinstance(parent, dict):
                parent.pop(key[-1], None)
    return state


_VSCODE_HIDDEN_FLAGS = ("isSystemInitiated", "hiddenFromTranscript", "requestHiddenFromTranscript",
                        "isHidden", "requestSource")


def read_vscode_chat(ctx, res):
    products = ["Code", "Code - Insiders", "VSCodium", "VSCodium - Insiders"]
    for _product, user in ctx.vscode_user_dirs(products):
        res.present = True
        for ws in vscode_workspaces(ctx, user):
            folder = ws / "chatSessions"
            files = {}
            for path in sorted(folder.glob("*.json")) + sorted(folder.glob("*.jsonl")):
                files[path.stem] = path     # the .jsonl log is the newer copy
            for stem in sorted(files):
                path = files[stem]
                res.examined += 1
                try:
                    session = replay_mutation_log(path) if path.suffix == ".jsonl" else read_json(path)
                    if not isinstance(session, dict):
                        raise ValueError("no session object")
                    res.attach(session.get("sessionId") or stem, path, "started in the folder")
                    for request in session.get("requests") or []:
                        if not isinstance(request, dict) or any(request.get(f) for f in _VSCODE_HIDDEN_FLAGS):
                            continue
                        message = request.get("message")
                        text = message.get("text") if isinstance(message, dict) else message
                        res.add(parse_ts(request.get("timestamp")), session.get("sessionId") or stem,
                                ctx.show(path), text)
                except Exception as exc:
                    res.fail(ctx.show(path), exc)


# --------------------------------------------------------------------------
# Cursor IDE -- best effort from documentation
# --------------------------------------------------------------------------
# Cursor publishes no specification; this follows the format notes and parsers
# of third-party exporters (SpecStory CURSORIDE-FORMAT.md, cursor-history,
# codeburn). Not run against a real Cursor database.
#   <User>/globalStorage/state.vscdb, table cursorDiskKV(key, value):
#     composerData:<composerId>          one chat: the ordered message headers
#                                        [{bubbleId, type}], and on newer
#                                        builds workspaceIdentifier
#     composerConvHeaders:<id>:<page>    the headers, paged (newest builds)
#     bubbleId:<composerId>:<bubbleId>   one message: type 1 = user, text,
#                                        createdAt (ISO; absent on old builds)
#   <User>/workspaceStorage/<id>/state.vscdb, table ItemTable:
#     composer.composerData              the chats of that workspace (older builds)
#     workbench.panel.aichat.view.aichat.chatdata   pre-composer chat tabs
# A chat belongs to the project through the workspace that lists it or through
# its own workspaceIdentifier. Sub-agent chats are skipped. Old builds store no
# time per message; ts is then null.

def read_cursor(ctx, res):
    for _product, user in ctx.vscode_user_dirs(["Cursor", "Cursor Nightly"]):
        res.present = True
        workspaces = list(vscode_workspaces(ctx, user))
        composer_ids = set()
        for ws in workspaces:
            db = ws / "state.vscdb"
            if db.is_file():
                try:
                    _cursor_workspace_db(ctx, res, db, composer_ids)
                except Exception as exc:
                    res.fail(ctx.show(db), exc)
        db = user / "globalStorage" / "state.vscdb"
        if db.is_file():
            try:
                _cursor_global_db(ctx, res, db, {ws.name for ws in workspaces}, composer_ids)
            except Exception as exc:
                res.fail(ctx.show(db), exc)


def _cursor_workspace_db(ctx, res, db, composer_ids):
    conn, close = open_sqlite(db)
    try:
        if "ItemTable" not in sqlite_tables(conn):
            return
        keys = ("composer.composerData", "workbench.panel.aichat.view.aichat.chatdata")
        rows = dict(conn.execute("SELECT key, value FROM ItemTable WHERE key IN (?, ?)", keys))
    finally:
        close()
    listed = _loads(rows.get(keys[0]))
    if isinstance(listed, dict):
        for item in listed.get("allComposers") or []:
            if isinstance(item, dict) and isinstance(item.get("composerId"), str):
                composer_ids.add(item["composerId"])
        composer_ids.update(c for c in listed.get("selectedComposerIds") or [] if isinstance(c, str))
    legacy = _loads(rows.get(keys[1]))
    if isinstance(legacy, dict):
        for tab in legacy.get("tabs") or []:
            if not isinstance(tab, dict):
                continue
            res.examined += 1
            res.extract(tab.get("tabId"), "aichat-tab", tab, "started in the folder")
            for bubble in tab.get("bubbles") or []:
                if isinstance(bubble, dict) and bubble.get("type") == "user":
                    ts = parse_ts(bubble.get("createdAt") or bubble.get("timestamp"))
                    res.add(ts, tab.get("tabId"), ctx.show(db), bubble.get("text"))


def _cursor_global_db(ctx, res, db, workspace_ids, composer_ids):
    shown = ctx.show(db)
    conn, close = open_sqlite(db)
    try:
        if "cursorDiskKV" not in sqlite_tables(conn):
            return
        keys = [row[0] for row in conn.execute(
            "SELECT key FROM cursorDiskKV WHERE key >= 'composerData:' AND key < 'composerData;'")]
        for key in keys:    # one value at a time: these rows can be large
            res.examined += 1
            cid = key.split(":", 1)[1]
            row = conn.execute("SELECT value FROM cursorDiskKV WHERE key = ?", (key,)).fetchone()
            data = _loads(row[0]) if row else None
            if not isinstance(data, dict):
                continue
            where = data.get("workspaceIdentifier") if isinstance(data.get("workspaceIdentifier"), dict) else {}
            uri = where.get("uri") if isinstance(where.get("uri"), dict) else {}
            ours = (cid in composer_ids or where.get("id") in workspace_ids
                    or ctx.inside(uri.get("fsPath")) or ctx.inside(uri.get("path")))
            if not ours or data.get("subagentInfo") or cid.startswith("task-"):
                continue
            headers = data.get("fullConversationHeadersOnly")
            if not headers:
                headers = []
                for _key, page in _kv_range(conn, "cursorDiskKV", "composerConvHeaders:%s:" % cid):
                    page = _loads(page)
                    if isinstance(page, list):
                        headers.extend(page)
            whole = {"composerData": data, "bubbles": {}}
            for key, value in _kv_range(conn, "cursorDiskKV", "bubbleId:%s:" % cid):
                whole["bubbles"][key.split(":", 2)[2]] = _loads(value)
            res.extract(cid, "composer", whole, "started in the folder")
            bubbles = []
            if headers:     # follow the ordered headers; stray bubble rows are edits and retries
                for head in headers:
                    if not isinstance(head, dict) or head.get("type") != 1:
                        continue
                    row = conn.execute("SELECT value FROM cursorDiskKV WHERE key = ?",
                                       ("bubbleId:%s:%s" % (cid, head.get("bubbleId")),)).fetchone()
                    bubble = _loads(row[0]) if row else None
                    if isinstance(bubble, dict):
                        bubbles.append(bubble)
            else:           # oldest shape: messages inline
                bubbles = [b for b in data.get("conversation") or [] if isinstance(b, dict) and b.get("type") == 1]
            for bubble in bubbles:
                res.add(parse_ts(bubble.get("createdAt")), cid, shown, bubble.get("text"))
            ctx.cursor_sessions.add(cid)
    finally:
        close()


# --------------------------------------------------------------------------
# Cursor CLI (cursor-agent) and Cursor agent transcripts -- best effort from documentation
# --------------------------------------------------------------------------
# From third-party parsers (SpecStory cursorcli, codeburn, cursor-history).
# Not run against real files.
#   ~/.cursor/chats/<md5 of the working directory>/<agentId>/store.db
#     meta(key, value): value is hex-encoded JSON {agentId, createdAt, ...}
#     blobs(id, data):  JSON messages {"role": "user", "content": ...} mixed
#                       with binary tree nodes. The typed text is the inside of
#                       <user_query>...</user_query>; the rest is injected.
#                       Blobs are keyed by content hash, so a prompt repeated
#                       word for word in one chat is stored once, and rows are
#                       read in insertion order, which includes prompts the
#                       user later rewound.
#   ~/.cursor/projects/<slug>/agent-transcripts/<id>.jsonl or <id>/<id>.jsonl
#     {"role": "user", "message": {"content": [{"type": "text", "text": ...}]}}
#     with the same <user_query> wrapper. The slug is the folder path with
#     punctuation replaced by "-", so only the project folder itself is
#     matched, and only chats not already found in a database are read.
# Neither store has a time per message; an optional <timestamp> tag in the
# prompt wrapper is used when present, otherwise ts is null.

_USER_QUERY_RE = re.compile(r"<user_query>\n?(.*?)\n?</user_query>", re.S)
_CURSOR_STAMP_RE = re.compile(
    r"<timestamp>\s*\w+,\s+(\w{3})\w*\s+(\d{1,2}),\s+(\d{4}),\s+(\d{1,2}):(\d{2})\s*([AP]M)"
    r"\s*\(UTC([+-]\d{1,2})(?::(\d{2}))?\)\s*</timestamp>")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def _cursor_wrapped(text):
    """Return [(ts or None, typed text)] for a wrapped Cursor user message."""
    queries = _USER_QUERY_RE.findall(text or "")
    if not queries:
        return []
    ts = None
    stamp = _CURSOR_STAMP_RE.search(text)
    if stamp and stamp.group(1).lower() in _MONTHS:
        month = _MONTHS.index(stamp.group(1).lower()) + 1
        hour = int(stamp.group(4)) % 12 + (12 if stamp.group(6) == "PM" else 0)
        zone = "%s%02d:%s" % (stamp.group(7)[0], int(stamp.group(7)[1:]), stamp.group(8) or "00")
        ts = parse_ts("%s-%02d-%02d %02d:%s%s" % (stamp.group(3), month, int(stamp.group(2)), hour,
                                                    stamp.group(5), zone))
    return [(ts, query) for query in queries]


def _md5(text):
    try:
        return hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()
    except TypeError:   # builds without the keyword
        return hashlib.md5(text.encode("utf-8")).hexdigest()


def read_cursor_agent(ctx, res):
    chats = ctx.home / ".cursor" / "chats"
    if chats.is_dir():
        res.present = True
        wanted = {_md5(folder) for folder in ctx.project_dirs()}
        for bucket in sorted(p for p in chats.iterdir() if p.is_dir() and p.name in wanted):
            for db in sorted(bucket.glob("*/store.db")):
                res.examined += 1
                try:
                    _cursor_store(ctx, res, db)
                except Exception as exc:
                    res.fail(ctx.show(db), exc)
    projects = ctx.home / ".cursor" / "projects"
    if projects.is_dir():
        res.present = True
        slug = lambda text: re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")  # noqa: E731
        wanted = {slug(folder) for root in ctx.root_paths for folder in (str(root), os.path.realpath(str(root)))}
        for folder in sorted(p for p in projects.iterdir() if slug(p.name) in wanted):
            base = folder / "agent-transcripts"
            for path in sorted(base.glob("*.jsonl")) + sorted(base.glob("*/*.jsonl")):
                if path.parent != base and path.parent.name != path.stem:
                    continue
                if path.stem in ctx.cursor_sessions:
                    continue
                res.examined += 1
                try:
                    res.attach(path.stem, path.parent if path.parent != base else path, "started in the folder")
                    for _number, obj in iter_jsonl(path):
                        if obj.get("role") != "user" or not isinstance(obj.get("message"), dict):
                            continue
                        for ts, text in _cursor_wrapped(text_of_blocks(obj["message"].get("content"))):
                            res.add(ts, path.stem, ctx.show(path), text)
                except Exception as exc:
                    res.fail(ctx.show(path), exc)


def _cursor_store(ctx, res, db):
    conn, close = open_sqlite(db)
    try:
        tables = sqlite_tables(conn)
        if "blobs" not in tables:
            return
        session = db.parent.name
        if "meta" in tables:
            for (value,) in conn.execute("SELECT value FROM meta"):
                try:
                    meta = json.loads(bytes.fromhex(as_text(value)).decode("utf-8"))
                    session = meta.get("agentId") or session
                except (ValueError, TypeError, AttributeError):
                    pass
        res.attach(session, db.parent, "started in the folder")
        for (data,) in conn.execute("SELECT data FROM blobs ORDER BY rowid"):
            if isinstance(data, str):
                data = data.encode("utf-8")
            if not isinstance(data, bytes) or not data.startswith(b"{"):
                continue
            message = _loads(data)
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            for ts, text in _cursor_wrapped(text_of_blocks(message.get("content"))):
                res.add(ts, session, ctx.show(db), text)
        ctx.cursor_sessions.add(session)
    finally:
        close()


# --------------------------------------------------------------------------
# OpenCode -- best effort from documentation
# --------------------------------------------------------------------------
# From the OpenCode source (session/session.sql.ts, session/message-v2.ts,
# core/src/session/sql.ts, storage/storage.ts). Not run against real files.
# Data folder ~/.local/share/opencode on every OS; three generations may sit
# side by side after upgrades, so messages are de-duplicated by id:
#   opencode.db, tables session_v2(id, directory, parent_id) and
#     session_message(id, session_id, type, seq, time_created, data):
#     type "user" rows hold {"text": ...}; injected text has other types.
#   opencode.db, tables session(id, directory, parent_id),
#     message(id, session_id, time_created, data {"role"}) and
#     part(message_id, data {"type": "text", "text", "synthetic", "ignored"}).
#   storage/session/<project>/<sid>.json, storage/message/<sid>/<mid>.json,
#     storage/part/<mid>/<pid>.json: the same objects as files.
# Sessions with a parent are sub-agent runs and are skipped; synthetic and
# ignored parts are injected. A custom slash command is stored as its expanded
# template with no marker and cannot be told from typed text.

def _opencode_text(parts):
    texts = [p["text"] for p in parts
             if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
             and not p.get("synthetic") and not p.get("ignored")]
    return "\n".join(texts)


def _opencode_store(ctx, res, base, db_glob):
    if not base.is_dir():
        return
    res.present = True
    seen = set()
    for db in sorted(base.glob(db_glob)):
        try:
            _opencode_db(ctx, res, db, seen)
        except Exception as exc:
            res.fail(ctx.show(db), exc)
    storage = base / "storage"
    for info in sorted((storage / "session").glob("*/*.json")):
        res.examined += 1
        try:
            _opencode_json_session(ctx, res, storage, info, seen)
        except Exception as exc:
            res.fail(ctx.show(info), exc)


def _opencode_db(ctx, res, db, seen):
    shown = ctx.show(db)
    conn, close = open_sqlite(db)
    try:
        tables = sqlite_tables(conn)
        if {"session_v2", "session_message"} <= tables:
            for sid, directory, parent in conn.execute("SELECT id, directory, parent_id FROM session_v2").fetchall():
                res.examined += 1
                if not ctx.inside(directory):
                    continue
                res.extract(sid, "session_v2", _opencode_rows(conn, [
                    ("session_v2", "id = ?", (sid,)), ("session_message", "session_id = ?", (sid,))]),
                    "started in the folder")
                if parent:
                    continue    # a sub-agent run: in the archive, but its first message is an agent's
                rows = conn.execute("SELECT id, time_created, data FROM session_message "
                                    "WHERE session_id = ? AND type = 'user' ORDER BY seq, time_created", (sid,))
                for mid, created, data in rows.fetchall():
                    data = _loads(data)
                    if mid in seen or not isinstance(data, dict):
                        continue
                    seen.add(mid)
                    res.add(parse_ts(created), sid, shown, data.get("text"))
        if {"session", "message", "part"} <= tables:
            for sid, directory, parent in conn.execute("SELECT id, directory, parent_id FROM session").fetchall():
                res.examined += 1
                if not ctx.inside(directory):
                    continue
                res.extract(sid, "session", _opencode_rows(conn, [
                    ("session", "id = ?", (sid,)), ("message", "session_id = ?", (sid,)),
                    ("part", "message_id IN (SELECT id FROM message WHERE session_id = ?)", (sid,))]),
                    "started in the folder")
                if parent:
                    continue
                rows = conn.execute("SELECT id, time_created, data FROM message "
                                    "WHERE session_id = ? ORDER BY time_created, id", (sid,))
                for mid, created, data in rows.fetchall():
                    data = _loads(data)
                    if mid in seen or not isinstance(data, dict) or data.get("role") != "user":
                        continue
                    seen.add(mid)
                    parts = conn.execute("SELECT data FROM part WHERE message_id = ? ORDER BY id", (mid,))
                    res.add(parse_ts(created), sid, shown, _opencode_text([_loads(row[0]) for row in parts]))
    finally:
        close()


def _opencode_rows(conn, queries):
    """Every column of the rows a session owns, as {table: [{column: value}]}; JSON text is decoded."""
    out = {}
    for table, where, args in queries:
        cursor = conn.execute("SELECT * FROM %s WHERE %s" % (table, where), args)
        names = [d[0] for d in cursor.description]
        rows = []
        for row in cursor.fetchall():
            record = {}
            for name, value in zip(names, row):
                value = as_text(value)
                decoded = _loads(value) if isinstance(value, str) and value[:1] in "[{" else None
                record[name] = decoded if decoded is not None else value
            rows.append(record)
        out[table] = rows
    return out


def _opencode_json_session(ctx, res, storage, info_path, seen):
    info = read_json(info_path)
    if not isinstance(info, dict) or not ctx.inside(info.get("directory")):
        return
    sid = info.get("id") or info_path.stem
    res.attach(sid, info_path, "started in the folder")
    if (storage / "message" / sid).is_dir():
        res.attach(sid, storage / "message" / sid)
        for message in sorted((storage / "message" / sid).glob("*.json")):
            if (storage / "part" / message.stem).is_dir():
                res.attach(sid, storage / "part" / message.stem)
    if info.get("parentID"):
        return
    messages = []
    for path in (storage / "message" / sid).glob("*.json"):
        message = read_json(path)
        if isinstance(message, dict) and message.get("role") == "user":
            created = message.get("time", {}).get("created") if isinstance(message.get("time"), dict) else None
            order = created if isinstance(created, (int, float)) else 0
            messages.append((order, str(message.get("id") or path.stem), created, path))
    for _order, mid, created, path in sorted(messages):
        if mid in seen:
            continue
        seen.add(mid)
        parts = [read_json(part) for part in sorted((storage / "part" / mid).glob("*.json"))]
        res.add(parse_ts(created), sid, ctx.show(path), _opencode_text(parts))


def read_opencode(ctx, res):
    _opencode_store(ctx, res, ctx.data_home("XDG_DATA_HOME", ".local", "share") / "opencode", "opencode*.db")


# --------------------------------------------------------------------------
# Cline, Roo Code, Kilo Code -- best effort from documentation
# --------------------------------------------------------------------------
# From the Cline and Roo Code sources (shared/ExtensionMessage.ts,
# core/storage/disk.ts, core/task-persistence/TaskHistoryStore.ts, Cline
# sdk/packages/shared/src/prompt/format.ts) and Kilo's legacy importer. Not run
# against real files.
#   <VS Code User>/globalStorage/<extension>/tasks/<taskId>/ui_messages.json
#     [{"ts": ms, "type": "say", "say": "text" | "task" | "user_feedback", "text"}]
#     The first message is the task as typed; "user_feedback" rows are the
#     follow-ups, answers and typed rejections. The text is stored raw.
#   The task's folder: state/taskHistory.json (Cline, cwdOnTaskInitialization),
#     tasks/<id>/history_item.json or tasks/_index.json (Roo, workspace), else
#     the "# Current Working|Workspace Directory (<path>) Files" line of
#     api_conversation_history.json.
#   A task with parentTaskId was started by the model; its first message is
#     skipped. Older data has no such marker, and a follow-up suggestion the
#     user clicked is stored like typed feedback; neither can be told apart.
#   Cline's newer store: ~/.cline/data/sessions/<id>/<id>.json (manifest with
#     cwd) and <id>.messages.json; typed text is wrapped in <user_input ...>
#     or <user_command slash="x">.
#   Kilo Code's current versions use an OpenCode-style kilo.db instead.

_CLINE_CWD_RE = re.compile(r"# Current (?:Working|Workspace) Directory \((.+?)\) Files")
_CLINE_NOTICE = r"^\s*(?:<mode_notice>.*?</mode_notice>\s*)?"
_CLINE_INPUT_RE = re.compile(_CLINE_NOTICE + r"<user_input\b[^>]*>(.*)</user_input>\s*$", re.S)
_CLINE_COMMAND_RE = re.compile(_CLINE_NOTICE + r'<user_command\s+slash="([^"]*)"[^>]*>(.*)</user_command>\s*$', re.S)
_CLINE_APPROVAL = "The user approved switching to act mode. Continue with the approved plan now."


def _extension_stores(ctx, extension):
    users = [user for _p, user in ctx.vscode_user_dirs(["Code", "Code - Insiders", "VSCodium", "Cursor", "Windsurf"])]
    for server in (".vscode-server", ".vscode-server-insiders", ".cursor-server", ".windsurf-server"):
        users.append(ctx.home / server / "data" / "User")
    stores = [user / "globalStorage" / extension for user in users]
    return [store for store in stores if store.is_dir()]


def _cline_tasks(ctx, res, store, seen):
    tasks = store / "tasks"
    if not tasks.is_dir():
        return
    res.present = True
    history = {}
    for index in (store / "state" / "taskHistory.json", tasks / "taskHistory.json", tasks / "_index.json"):
        try:
            data = read_json(index)
        except (OSError, ValueError):
            continue
        for item in (data.get("entries") if isinstance(data, dict) else data) or []:
            if isinstance(item, dict) and item.get("id") is not None:
                history[str(item["id"])] = item
    for task in sorted(p for p in tasks.iterdir() if p.is_dir()):
        ui = task / "ui_messages.json"
        if not ui.is_file():
            continue
        res.examined += 1
        try:
            item = dict(history.get(task.name) or {})
            try:
                item.update(read_json(task / "history_item.json"))
            except (OSError, ValueError, TypeError):
                pass
            cwd = item.get("cwdOnTaskInitialization") or item.get("workspace")
            if not isinstance(cwd, str):
                cwd = _cline_cwd_from_api(task / "api_conversation_history.json")
            if not ctx.inside(cwd):
                continue
            res.attach(task.name, task, "started in the folder")
            for position, message in enumerate(read_json(ui)):
                if not isinstance(message, dict) or message.get("type") != "say":
                    continue
                say = message.get("say")
                first = (say == "task" or (position == 0 and say == "text")) and not item.get("parentTaskId")
                if not (first or say == "user_feedback"):
                    continue
                key = (message.get("ts"), message.get("text"))
                if key in seen:
                    continue
                seen.add(key)
                res.add(parse_ts(message.get("ts")), task.name, ctx.show(ui), message.get("text"))
        except Exception as exc:
            res.fail(ctx.show(ui), exc)


def _cline_cwd_from_api(path):
    try:
        with open(str(path), "r", encoding="utf-8", errors="replace") as handle:
            match = _CLINE_CWD_RE.search(handle.read(4000000))
    except OSError:
        return None
    if not match:
        return None
    try:    # the file is JSON, so the path is JSON-escaped
        return json.loads('"%s"' % match.group(1))
    except ValueError:
        return match.group(1)


def _cline_sessions(ctx, res, data_dir, seen):
    sessions = data_dir / "sessions"
    if not sessions.is_dir():
        return
    res.present = True
    for folder in sorted(p for p in sessions.iterdir() if p.is_dir()):
        manifest = folder / (folder.name + ".json")
        log = folder / (folder.name + ".messages.json")     # other *.messages.json are sub-agents
        if not (manifest.is_file() and log.is_file()):
            continue
        res.examined += 1
        try:
            meta = read_json(manifest)
            if not isinstance(meta, dict):
                continue
            if not (ctx.inside(meta.get("cwd")) or ctx.inside(meta.get("workspace_root"))):
                continue
            res.attach(folder.name, folder, "started in the folder")
            if meta.get("is_subagent") or meta.get("parent_session_id"):
                continue
            data = read_json(log)
            for message in (data.get("messages") if isinstance(data, dict) else data) or []:
                if not isinstance(message, dict) or message.get("role") != "user":
                    continue
                content = message.get("content")
                blocks = [content] if isinstance(content, str) else [
                    b.get("text") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]
                for block in blocks:
                    text = _cline_typed(block)
                    key = (message.get("ts"), text)
                    if text is None or key in seen:
                        continue
                    seen.add(key)
                    res.add(parse_ts(message.get("ts")), folder.name, ctx.show(log), text)
        except Exception as exc:
            res.fail(ctx.show(log), exc)


def _cline_typed(text):
    if not isinstance(text, str):
        return None
    command = _CLINE_COMMAND_RE.match(text)
    if command:
        return ("/%s %s" % (command.group(1), command.group(2).strip())).strip()
    wrapped = _CLINE_INPUT_RE.match(text)
    text = wrapped.group(1) if wrapped else re.sub(_CLINE_NOTICE, "", text, count=1, flags=re.S)
    head = text.lstrip()
    if head.startswith("[TASK RESUMPTION]") or head.startswith("<hook_context") or text.strip() == _CLINE_APPROVAL:
        return None
    return text


def read_cline(ctx, res):
    seen = set()
    for store in _extension_stores(ctx, "saoudrizwan.claude-dev"):
        _cline_tasks(ctx, res, store, seen)
    data_dir = ctx.env("CLINE_DATA_DIR")
    data_dir = Path(data_dir) if data_dir else ctx.data_home("CLINE_DIR", ".cline") / "data"
    _cline_tasks(ctx, res, data_dir, seen)
    _cline_sessions(ctx, res, data_dir, seen)


def read_roo(ctx, res):
    seen = set()
    for store in _extension_stores(ctx, "rooveterinaryinc.roo-cline"):
        _cline_tasks(ctx, res, store, seen)


def read_kilo(ctx, res):
    seen = set()
    for store in _extension_stores(ctx, "kilocode.kilo-code"):
        _cline_tasks(ctx, res, store, seen)
    _opencode_store(ctx, res, ctx.data_home("XDG_DATA_HOME", ".local", "share") / "kilo", "kilo*.db")


# --------------------------------------------------------------------------
# Aider -- best effort from documentation
# --------------------------------------------------------------------------
# From the Aider source (aider/io.py) and prompt_toolkit's FileHistory. Not run
# against real files. Both files live in the project folder (the git root):
#   .aider.input.history     every line typed at the prompt:
#                              (blank line)
#                              # 2026-01-05 10:00:00.123456   local time
#                              +first line of the input
#                              +second line
#                            This is the source used. It also holds answers
#                            typed at confirmation questions ("y", "n") and
#                            commands aider re-ran from its own suggestions;
#                            they are kept, because they cannot be told from
#                            typed input.
#   .aider.chat.history.md   "# aider chat started at <local time>" opens a
#                            session; "#### <line>" lines are user input, but
#                            aider writes some of its own text the same way
#                            (architect replies, lint errors). Used for session
#                            boundaries, and for prompts only when the input
#                            history is missing (ts is then null).

_AIDER_START_RE = re.compile(r"^# aider chat started at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*$")


def read_aider(ctx, res):
    done = set()
    for folder in ctx.project_dirs():
        real = os.path.realpath(folder)
        if real in done:
            continue
        done.add(real)
        chat = Path(folder) / ".aider.chat.history.md"
        typed = Path(folder) / ".aider.input.history"
        if not (chat.is_file() or typed.is_file()):
            continue
        res.present = True
        res.examined += 1
        before = set(res.sessions)
        try:
            _aider_folder(ctx, res, chat, typed)
        except Exception as exc:
            res.fail(ctx.show(folder), exc)
        # aider keeps every session of a folder in the same two files: each session carries both
        for sid in sorted(set(res.sessions) - before) or ["aider:" + ctx.show(folder)]:
            for path in (chat, typed):
                if path.is_file():
                    res.attach(sid, path, "started in the folder")


def _aider_folder(ctx, res, chat, typed):
    starts = []         # (start time, session name), in file order
    from_chat = []      # (session name, text)
    if chat.is_file():
        session, block = "aider", []
        with open(str(chat), "r", encoding="utf-8", errors="replace") as handle:
            for line in list(handle) + [""]:
                line = line.rstrip("\n")
                if line.startswith("#### ") or line.rstrip() == "####":
                    piece = line[5:]
                    block.append(piece[:-2] if piece.endswith("  ") else piece)   # markdown line break
                    continue
                if block:
                    from_chat.append((session, "\n".join(block).strip("\n")))
                    block = []
                start = _AIDER_START_RE.match(line)
                if start:
                    session = "aider-" + start.group(1).replace(" ", "T")
                    starts.append((parse_ts(start.group(1), naive="local"), session))
    if not typed.is_file():
        for session, text in from_chat:
            res.add(None, session, ctx.show(chat), text)
        if from_chat:
            res.notes.append("%s is missing; prompts were taken from the chat history, which has no time per "
                             "prompt and can include text aider wrote itself" % ctx.show(typed))
        return
    ts, block = None, None
    with open(str(typed), "r", encoding="utf-8", errors="replace") as handle:
        for line in list(handle) + [""]:
            line = line.rstrip("\n")
            if line.startswith("+") and block is not None:
                block.append(line[1:])
                continue
            if block:
                session = "aider"
                for start, name in starts:
                    if start is not None and ts is not None and start <= ts + timedelta(seconds=1):
                        session = name
                res.add(ts, session, ctx.show(typed), "\n".join(block))
            block = None
            if line.startswith("# "):
                ts, block = parse_ts(line[2:], naive="local"), []


# --------------------------------------------------------------------------
# Hand-written files in the output folder
# --------------------------------------------------------------------------

MANUAL_NAME = "prompts_manual.md"
EXTRA_NAME = "prompts_extra.jsonl"

MANUAL_TEMPLATE = """# Prompts typed by hand into web chats

<!--
Fill this in for AI chats that leave no files on this computer (ChatGPT,
claude.ai, Gemini in the browser, ...). The export merges it on every run.

A prompt starts with a heading line of this form, at the start of the line:

    ## 2026-01-15 14:30 | ChatGPT | optional chat title

  - time: your local time, YYYY-MM-DD HH:MM. Leave it empty ("## | ChatGPT")
    when you do not know it.
  - app: the chat you used.
  - chat title: optional; prompts with the same title form one session.

Everything below the heading, up to the next such heading, is the prompt
exactly as you typed it. Paste only your own prompts, not the answers.
Text above the first heading (like this comment) is ignored.
-->
"""

_MANUAL_HEAD_RE = re.compile(r"^##(?!#)\s*([^|]*)\|(.*)$")


def read_manual(ctx, res, out_dir):
    path = out_dir / MANUAL_NAME
    if not path.is_file():
        return
    res.present = True
    res.examined += 1
    shown = ctx.show(path)
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError as exc:
        res.fail(shown, exc)
        return
    entries = []
    current = None
    for number, line in enumerate(lines, 1):
        head = _MANUAL_HEAD_RE.match(line)
        if head:
            fields = [f.strip() for f in head.group(2).split("|")]
            when = head.group(1).strip()
            ts = parse_ts(when, naive="local") if when else None
            if when and ts is None:
                res.notes.append("%s line %d: time %r not understood, prompt kept without a time"
                                 % (MANUAL_NAME, number, when))
            app = fields[0] or "manual"
            title = fields[1] if len(fields) > 1 and fields[1] else None
            current = {"ts": ts, "app": app, "session": title or "manual-" + app, "body": [], "line": number}
            entries.append(current)
        elif current is not None:
            current["body"].append(line)
    for entry in entries:
        body = entry["body"]
        while body and not body[0].strip():
            body.pop(0)
        while body and not body[-1].strip():
            body.pop()
        if not body:
            res.notes.append("%s line %d: heading without prompt text, skipped" % (MANUAL_NAME, entry["line"]))
            continue
        res.add(entry["ts"], entry["session"], shown, "\n".join(body), app=entry["app"])


def read_extra(ctx, res, out_dir):
    path = out_dir / EXTRA_NAME
    if not path.is_file():
        return
    res.present = True
    res.examined += 1
    shown = ctx.show(path)
    bad = []
    with open(str(path), "r", encoding="utf-8-sig", errors="replace") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                bad.append(number)
                continue
            if (not isinstance(obj, dict) or not isinstance(obj.get("text"), str)
                    or not obj["text"].strip() or not isinstance(obj.get("app"), str)
                    or not obj["app"].strip()):
                bad.append(number)
                continue
            ts = parse_ts(obj.get("ts"))
            if obj.get("ts") is not None and ts is None:
                res.notes.append("%s line %d: ts not understood, kept without a time" % (EXTRA_NAME, number))
            source = obj.get("source_file") if isinstance(obj.get("source_file"), str) else shown
            res.add(ts, obj.get("session"), source, obj["text"], app=obj["app"].strip())
    if bad:
        res.fail(shown, "line(s) %s are not objects with a non-empty \"app\" and \"text\""
                 % ", ".join(str(n) for n in bad[:20]))


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------

# (app name, status, reader). The status is printed in the summary, so a
# reader is "verified" only when it was run against real files of that app.
READERS = [
    ("claude-code", VERIFIED, read_claude_code),
    ("codex", VERIFIED, read_codex),
    ("gemini-cli", BEST_EFFORT, read_gemini),
    ("copilot-cli", BEST_EFFORT, read_copilot_cli),
    ("copilot-chat", BEST_EFFORT, read_vscode_chat),
    ("cursor", BEST_EFFORT, read_cursor),
    ("cursor-agent", BEST_EFFORT, read_cursor_agent),    # after cursor: skips chats it exported
    ("opencode", BEST_EFFORT, read_opencode),
    ("cline", BEST_EFFORT, read_cline),
    ("roo-code", BEST_EFFORT, read_roo),
    ("kilo-code", BEST_EFFORT, read_kilo),
    ("aider", BEST_EFFORT, read_aider),
]


def collect(ctx, out_dir):
    results = []
    for app, status, reader in READERS:
        res = Result(app, status)
        try:
            reader(ctx, res)
        except Exception as exc:  # a broken reader must not take the others down
            res.crashed = "%s: %s" % (type(exc).__name__, exc)
        results.append(res)
    for app, reader in (("manual", read_manual), ("extra", read_extra)):
        res = Result(app, "merged from the output folder", archives=False)
        try:
            reader(ctx, res, out_dir)
        except Exception as exc:
            res.crashed = "%s: %s" % (type(exc).__name__, exc)
        results.append(res)
    return results


def select(results, since, until):
    """Apply the time window, drop exact repeats and sort by time. A session is kept when one of
    its prompts falls in the window, or when none of them has a time."""
    chosen = []
    seen = set()
    for res in results:
        for sid in list(res.sessions):
            times = res.sessions[sid].times
            if times and not any((not since or t >= since) and (not until or t < until) for t in times):
                del res.sessions[sid]
        kept = []
        for order, prompt in enumerate(res.prompts):
            ts = prompt["ts"]
            if ts is not None:
                if (since and ts < since) or (until and ts >= until):
                    continue
                key = (prompt["app"], prompt["session"], format_ts(ts), prompt["text"])
                if key in seen:     # the same prompt found in two files
                    continue
                seen.add(key)
            prompt["order"] = order
            kept.append(prompt)
        res.prompts = kept
        chosen.extend(kept)
    far = datetime.max.replace(tzinfo=timezone.utc)
    chosen.sort(key=lambda p: (p["ts"] is None, p["ts"] or far, p["app"], p["session"], p["order"]))
    return chosen


def _write(path, text):
    tmp = Path(str(path) + ".tmp")
    with open(str(tmp), "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    os.replace(str(tmp), str(path))


def _json_line(record):
    line = json.dumps(record, ensure_ascii=False)
    try:
        line.encode("utf-8")
    except UnicodeEncodeError:      # lone surrogates: escape instead of failing
        line = json.dumps(record, ensure_ascii=True)
    return line


def _fence(text):
    longest = max([len(run) for run in re.findall(r"`+", text)] or [0])
    return "`" * max(3, longest + 1)


def render_jsonl(prompts):
    lines = []
    for prompt in prompts:
        lines.append(_json_line({
            "ts": format_ts(prompt["ts"]),
            "app": prompt["app"],
            "session": prompt["session"],
            "source_file": prompt["source"],
            "in_folder": prompt["in_folder"],
            "text": prompt["text"],
        }))
    return "".join(line + "\n" for line in lines)


def render_markdown(prompts, sessions):
    """The readable index: every session in the archive, then its typed prompts."""
    by_session = {}
    for prompt in prompts:
        by_session.setdefault((prompt["app"], prompt["session"]), []).append(prompt)
    keys = [(s.app, s.id) for s in sessions]
    keys += [key for key in by_session if key not in keys]     # hand-filled prompts
    dated = [p["ts"] for p in prompts if p["ts"] is not None]
    out = ["# Session log", ""]
    line = "%d session(s) in sessions.zip, %d prompt(s) typed" % (len(sessions), len(prompts))
    if dated:
        line += ", %s to %s UTC" % (min(dated).strftime("%Y-%m-%d %H:%M"), max(dated).strftime("%Y-%m-%d %H:%M"))
    out += [line + ".", "",
            "sessions.zip holds each session whole, as the app stored it: prompts, the AI's replies, tool "
            "calls and their output. This file lists the sessions and, for reading, the prompts typed in them. "
            "Prompts marked *(outside the folder)* were typed while the session worked elsewhere.", ""]
    info = {(s.app, s.id): s for s in sessions}
    for key in keys:
        app, sid = key
        items = by_session.get(key, [])
        out += ["## %s - session %s" % (app, sid), ""]
        session = info.get(key)
        if session is not None:
            facts = ["in scope: %s" % session.reason]
            if session.launcher:
                facts.append("started by: %s" % session.launcher)
            facts.append("%d prompt(s) typed" % len(items))
            out += ["; ".join(facts) + ".", ""]
            out += ["- `%s`" % name for name in session.archived] + [""]
        else:
            out += ["%d prompt(s), from %s" % (len(items), ", ".join(sorted({"`%s`" % p["source"] for p in items}))), ""]
        for prompt in items:
            when = prompt["ts"].strftime("%Y-%m-%d %H:%M:%S UTC") if prompt["ts"] else "time unknown"
            fence = _fence(prompt["text"])
            where = "" if prompt["in_folder"] else " *(outside the folder)*"
            out += ["### %s%s" % (when, where), "", fence + "text", prompt["text"], fence, ""]
    text = "\n".join(out)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", errors="backslashreplace").decode("utf-8")
    return text


# --------------------------------------------------------------------------
# The archive and the secret scan
# --------------------------------------------------------------------------

ARCHIVE_NAME = "sessions.zip"

# Strings that look like credentials. A hit is listed for the candidate to look at; nothing is
# changed or removed by the script.
SECRET_PATTERNS = [
    ("private key", re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("AWS access key", re.compile(rb"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(rb"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}")),
    ("API key (sk-...)", re.compile(rb"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}")),
    ("Google API key", re.compile(rb"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Slack token", re.compile(rb"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("password or secret setting", re.compile(
        rb"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\b[\"']?\s*[:=]\s*[\"']?[^\s\"'\\,;]{6,}")),
    ("connection string with a password", re.compile(rb"\b[a-z][a-z0-9+.-]*://[^/\s:@\"']+:[^@\s\"'/]{3,}@")),
]


def _members(session):
    """(name in the zip, path on disk) for every file of a session; folders are walked."""
    for path in session.files:
        if path.is_dir():
            for current, names, files in os.walk(str(path)):
                names.sort()
                for name in sorted(files):
                    yield Path(current) / name
        elif path.is_file():
            yield path


def _zip_name(ctx, app, path):
    shown = ctx.show(path)
    shown = shown[2:] if shown.startswith("~/") else shown.lstrip("/").replace(":", "")
    return "%s/files/%s" % (app, shown)


def scan_secrets(data):
    """[(kind, line number)] for every credential-looking string in `data` (bytes)."""
    hits = []
    for kind, pattern in SECRET_PATTERNS:
        lines = sorted({data.count(b"\n", 0, m.start()) + 1 for m in pattern.finditer(data)})
        hits += [(kind, line) for line in lines]
    return hits


def write_archive(ctx, sessions, path):
    """Writes the archive; returns (files, bytes before compression, secret hits [(name, kind, line)])."""
    tmp = Path(str(path) + ".tmp")
    written, size, hits = set(), 0, []
    with zipfile.ZipFile(str(tmp), "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
        for session in sessions:
            session.archived = []
            for member in _members(session):
                name = _zip_name(ctx, session.app, member)
                session.archived.append(name)
                if name in written:     # a file several sessions share (aider) goes in once
                    continue
                try:
                    data = member.read_bytes()
                except OSError as exc:
                    session.archived[-1] += " (not readable: %s)" % exc.strerror
                    continue
                written.add(name)
                size += len(data)
                hits += [(name, kind, line) for kind, line in scan_secrets(data)]
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))     # same bytes on every run
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, data)
            for number, (kind, obj) in enumerate(session.extracts):
                name = "%s/extracted/%s/%s-%d.json" % (session.app, _safe(session.id), kind, number)
                session.archived.append(name)
                data = (json.dumps(obj, ensure_ascii=False, indent=1, default=str) + "\n").encode("utf-8", "replace")
                written.add(name)
                size += len(data)
                hits += [(name, kind_, line) for kind_, line in scan_secrets(data)]
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, data)
    os.replace(str(tmp), str(path))
    return len(written), size, hits


def _safe(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(text))[:80] or "session"


def print_summary(ctx, results, prompts, out_dir, window, archive):
    say = print
    say("session-log: export for %s" % ctx.show(ctx.project))
    if window:
        say("time window: %s" % window)
    say("")
    say("%-22s %-32s %8s %8s" % ("app", "reader", "sessions", "prompts"))
    empty = []
    for res in results:
        if res.app in ("manual", "extra"):
            if not res.present:
                continue
            label = MANUAL_NAME if res.app == "manual" else EXTRA_NAME
            sessions = len({(p["app"], p["session"]) for p in res.prompts})
            say("%-22s %-32s %8d %8d" % (res.app, label, sessions, len(res.prompts)))
            continue
        say("%-22s %-32s %8d %8d" % (res.app, res.status, len(res.sessions), len(res.prompts)))
        if not res.sessions:
            if not res.present:
                empty.append("%s (no data folder on this machine)" % res.app)
            else:
                empty.append("%s (data found, %d item(s) checked, none for this folder)" % (res.app, res.examined))
    undated = sum(1 for p in prompts if p["ts"] is None)
    outside = sum(1 for p in prompts if not p["in_folder"])
    files, size, hits = archive
    say("")
    say("total: %d session(s), %d prompt(s)%s%s" % (
        sum(len(r.sessions) for r in results), len(prompts),
        ", %d without a time (listed last)" % undated if undated else "",
        ", %d typed outside the folder (marked in sessions.md)" % outside if outside else ""))
    say("archive: %s, %d file(s), %.1f MB before compression" % (ARCHIVE_NAME, files, size / 1e6))
    if hits:
        say("")
        say("possible secrets in the archive (check these before handing in; nothing was changed):")
        counted = {}
        for name, kind, line in hits:
            counted.setdefault((name, kind), []).append(line)
        for (name, kind), lines in sorted(counted.items()):
            shown = ", ".join(str(n) for n in lines[:5]) + (" ..." if len(lines) > 5 else "")
            say("  - %s: %s, line(s) %s" % (name, kind, shown))
    if empty:
        say("")
        say("known apps with nothing exported:")
        for line in empty:
            say("  - " + line)
    problems = [(res.app, path, reason) for res in results for path, reason in res.unparsed]
    crashes = [(res.app, res.crashed) for res in results if res.crashed]
    if problems or crashes:
        say("")
        say("could not parse:")
        for app, crash in crashes:
            say("  - %s reader stopped early: %s" % (app, crash))
        for app, path, reason in problems:
            say("  - [%s] %s: %s" % (app, path, reason))
    notes = [(res.app, note) for res in results for note in res.notes]
    if notes:
        say("")
        say("notes:")
        for app, note in notes:
            say("  - [%s] %s" % (app, note))
    say("")
    say("wrote %s, sessions.md and prompts.jsonl in %s" % (ARCHIVE_NAME, ctx.show(out_dir)))
    say("hand-filled files merged on every run: %s (web chats), %s (other apps)" % (MANUAL_NAME, EXTRA_NAME))


def _window_bound(text, end):
    stamp = parse_ts(text, naive="utc")
    if stamp is None:
        raise ValueError("not an ISO date or time: %r" % text)
    if end and re.match(r"^\d{4}-\d{1,2}-\d{1,2}$", text.strip()):
        stamp += timedelta(days=1)      # a bare date includes that whole day
    return stamp


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Export the prompts typed to AI coding tools for one project folder.")
    parser.add_argument("--project", required=True, help="the assignment folder")
    parser.add_argument("--out", help="output folder (default: <project>/submission)")
    parser.add_argument("--also", action="append", default=[], metavar="DIR",
                        help="another folder that held the same work; repeatable")
    parser.add_argument("--since", help="keep prompts at or after this ISO date/time (UTC)")
    parser.add_argument("--until", help="keep prompts up to this ISO date/time (UTC); a date includes the day")
    parser.add_argument("--home", help="read app data below this directory instead of the home directory")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass

    project = Path(os.path.abspath(os.path.expanduser(args.project)))
    if not project.is_dir():
        print("error: --project is not a folder: %s" % project, file=sys.stderr)
        return 2
    try:
        since = _window_bound(args.since, end=False) if args.since else None
        until = _window_bound(args.until, end=True) if args.until else None
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    home = Path(os.path.abspath(os.path.expanduser(args.home))) if args.home else Path.home()
    out_dir = Path(os.path.abspath(os.path.expanduser(args.out))) if args.out else project / "submission"
    ctx = Context(project, home, also=[os.path.expanduser(p) for p in args.also], use_env=not args.home)

    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        if not (out_dir / MANUAL_NAME).exists():
            _write(out_dir / MANUAL_NAME, MANUAL_TEMPLATE)
    except OSError as exc:
        print("error: cannot write to %s: %s" % (out_dir, exc), file=sys.stderr)
        return 1

    results = collect(ctx, out_dir)
    prompts = select(results, since, until)
    sessions = sorted((s for r in results for s in r.sessions.values()),
                      key=lambda s: (min(s.times) if s.times else datetime.max.replace(tzinfo=timezone.utc),
                                     s.app, s.id))
    try:
        archive = write_archive(ctx, sessions, out_dir / ARCHIVE_NAME)
        _write(out_dir / "prompts.jsonl", render_jsonl(prompts))
        _write(out_dir / "sessions.md", render_markdown(prompts, sessions))
    except OSError as exc:
        print("error: cannot write to %s: %s" % (out_dir, exc), file=sys.stderr)
        return 1

    window = " ".join(part for part in (
        "since " + format_ts(since) if since else "", "until " + format_ts(until) if until else "") if part)
    print_summary(ctx, results, prompts, out_dir, window, archive)
    return 0


if __name__ == "__main__":
    sys.exit(main())
