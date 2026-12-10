"""Google Gemini and Antigravity CLI integration.

Gemini chats are discovered from ``~/.gemini/tmp/<project>/chats`` and
continued headlessly with ``gemini --resume <id> -p <message>``. Gemini has
no machine-readable shared quota endpoint here (interactive ``/stats`` is
not one), so — like OpenCode — no quota percentages are invented: automatic
dashboard recovery resumes only chats whose last recorded turn ended with a
quota/rate-limit error. Wrapped interactive terminals additionally use
explicit reset messages shown by the terminal itself.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import time

from .parser import LimitWatcher, parse_absolute_time, strip_ansi

CLI_NAMES = {"gemini": "gemini", "antigravity": "agy"}
LABELS = {"gemini": "Google Gemini CLI", "antigravity": "Google Antigravity CLI"}


def limitation(provider):
    if provider == "antigravity":
        return (
            "Google Antigravity supports quota checks via agy usage --json, saved agy CLI "
            "and Antigravity Desktop conversation discovery, /goal recovery, headless Desktop "
            "continuation via agy acp, and wrapped interactive agy terminals "
            "(recharge-ai-task run --provider antigravity)."
        )
    return (
        f"{LABELS[provider]} chats are discovered from local Gemini storage and continued "
        "headlessly (gemini --resume <id> -p). Gemini has no machine-readable shared quota "
        "endpoint in this integration, so no shared quota percentages are shown; use /stats "
        "inside Gemini for its native usage view. Automatic dashboard recovery resumes only "
        "chats whose last turn ended with a quota or rate-limit error; wrapped terminals "
        f"(recharge-ai-task run --provider {provider}) additionally use explicit reset "
        "messages. Native retries, model fallback and choice dialogs stay in control; "
        "typing cancels a wrapped-terminal wait. Codex Goal recovery is unavailable."
    )


def discover_google_cli(provider, explicit=None):
    name = CLI_NAMES[provider]
    candidate = explicit or os.environ.get(provider.upper() + "_CLI_PATH")
    if candidate:
        path = shutil.which(candidate) or str(Path(candidate).expanduser())
        if Path(path).is_file():
            return path
        raise FileNotFoundError(f"{LABELS[provider]} executable not found: {candidate}")
    found = shutil.which(name)
    if found:
        return found
    directories = [Path.home() / ".local/bin"]
    if provider == "gemini" and os.environ.get("APPDATA"):
        directories.append(Path(os.environ["APPDATA"]) / "npm")
    if provider == "antigravity" and os.environ.get("LOCALAPPDATA"):
        directories.append(Path(os.environ["LOCALAPPDATA"]) / "agy/bin")
    for directory in directories:
        for filename in (name, name + ".exe", name + ".cmd"):
            path = directory / filename
            if path.is_file():
                return str(path)
    raise FileNotFoundError(f"Install {LABELS[provider]} ({name}) or pass --{provider} PATH.")


def fetch_google_quota(provider, explicit=None):
    if provider == "antigravity":
        from .antigravity import fetch_antigravity_quota
        return fetch_antigravity_quota(explicit)
    # Gemini interactive /stats is not a stable machine-readable quota API.
    raise RuntimeError(limitation(provider))


GEMINI_NONINTERACTIVE_SUBCOMMANDS = frozenset({
    "extensions",
    "help",
    "hooks",
    "mcp",
    "skills",
})


def validate_interactive_args(provider, args):
    headless = {"-p", "--prompt", "--print", "--output-format", "--input-format", "--acp", "--experimental-acp", "--remote-agent"}
    if provider == "antigravity":
        from .antigravity import NONINTERACTIVE_SUBCOMMANDS
        if args and args[0] in NONINTERACTIVE_SUBCOMMANDS:
            raise ValueError(f"{LABELS[provider]} wrapping requires a local interactive terminal; the {args[0]!r} subcommand cannot receive continuation prompts.")
    elif provider == "gemini":
        if args and args[0] in GEMINI_NONINTERACTIVE_SUBCOMMANDS:
            raise ValueError(f"{LABELS[provider]} wrapping requires a local interactive terminal; the {args[0]!r} subcommand cannot receive continuation prompts.")
    if any(arg.split("=", 1)[0] in headless or
           (arg.startswith("-p") and not arg.startswith("--")) for arg in args):
        raise ValueError(f"{LABELS[provider]} wrapping requires a local interactive terminal; headless, ACP and remote-agent modes cannot receive continuation prompts.")


_LIMIT = re.compile(r"(?:usage|rate|quota|weekly|5[- ]hour|five[- ]hour)[ _-]+limit|quota\s+(?:exhausted|exceeded|reached)|(?:exhausted|exceeded).{0,80}(?:capacity|quota)|resource[ _-]+exhausted", re.I)
_UNIT = r"(?:weeks?|days?|hours?|hrs?|minutes?|mins?|seconds?|secs?|[wdhms])"
_DURATION = rf"(?:\d+(?:\.\d+)?\s*{_UNIT}\s*)+"
_RESET = re.compile(rf"(?:try again|please retry|retry|resets?|will reset|available again)\s+(?:in|after)\s+({_DURATION})", re.I)
_ABSOLUTE = re.compile(r"(?:try again|resets?)\s+at\s+([^\r\n]+)", re.I)
_NATIVE = re.compile(r"\bretrying\b|\bretry\s+(?:attempt|#|\d)|\battempt\s*#?\s*\d+|\bswitch(?:ing)?\s+to\b|\bkeep trying\b|\bpress (?:enter|return)\b|\bselect (?:a |another )?model\b", re.I)


class GoogleLimitWatcher(LimitWatcher):
    """Never infer a reset from a bare 429, or submit into a native choice dialog."""
    def __init__(self):
        super().__init__()
        self.native_retry = False
        self.last_banner = None
        self.last_result = None

    def reset(self):
        super().reset()
        self.last_banner = self.last_result = None

    def feed(self, chunk):
        self._buf = (self._buf + strip_ansi(chunk))[-20000:]
        limits = list(_LIMIT.finditer(self._buf))
        native = list(_NATIVE.finditer(self._buf))
        if native and (not limits or native[-1].start() > limits[-1].start()):
            self.native_retry = True
            return None
        if not limits:
            return None
        banner = self._buf[limits[-1].start():]
        match = _RESET.search(banner)
        if match:
            raw = match.group(1).strip()
            factors = {'w': 604800, 'd': 86400, 'h': 3600, 'm': 60, 's': 1}
            seconds = sum(float(amount) * factors[unit[0].lower()]
                          for amount, unit in re.findall(rf"(\d+(?:\.\d+)?)\s*({_UNIT})", raw, re.I))
            if seconds <= 0:
                return None
            signature = banner[:match.end()]
            reset_at = time.time() + seconds
        else:
            match = _ABSOLUTE.search(banner)
            if not match:
                return None
            raw = match.group(1).strip().rstrip(' .)')
            try:
                reset_at = parse_absolute_time(raw).timestamp()
            except ValueError:
                return None
            signature = banner[:match.end()]
        # Output following the same banner must not push its timer into the future.
        if signature != self.last_banner:
            self.last_banner = signature
            self.last_result = (reset_at, raw)
        self.native_retry = False
        return self.last_result


def gemini_home():
    override = os.environ.get("GEMINI_CLI_HOME")
    if override:
        return Path(override).expanduser() / ".gemini"
    return Path.home() / ".gemini"


def gemini_project_paths(home=None):
    """Map Gemini project directory names (slugs or legacy hashes) to paths.

    Newer Gemini CLI versions name ``tmp/`` entries with a slug recorded in
    ``projects.json`` (``{path: slug}``) and a ``.project_root`` marker file
    inside the directory. Older versions used the SHA-256 of the project
    path. Markers win, then the registry, then a hash match against
    registry paths.
    """
    home = Path(home or gemini_home())
    tmp_dir = home / "tmp"
    registry = {}
    try:
        if not (home / "projects.json").is_symlink():
            data = json.loads((home / "projects.json").read_text(encoding="utf-8"))
            projects = data.get("projects") if isinstance(data, dict) else None
            if isinstance(projects, dict):
                registry = {str(slug): str(path) for path, slug in projects.items()
                            if isinstance(path, str) and isinstance(slug, str)}
    except (OSError, ValueError):
        registry = {}
    slug_to_path = dict(registry)
    if tmp_dir.is_dir():
        for entry in tmp_dir.iterdir():
            if not entry.is_dir() or entry.is_symlink():
                continue
            marker = entry / ".project_root"
            try:
                if marker.is_file() and not marker.is_symlink() \
                        and marker.resolve().is_relative_to(entry.resolve()):
                    owner = marker.read_text(encoding="utf-8", errors="replace").strip()
                    if owner:
                        slug_to_path[entry.name] = owner
                        continue
            except OSError:
                pass
            if entry.name not in slug_to_path and len(entry.name) == 64:
                for path in set(registry.values()):
                    if hashlib.sha256(os.fsencode(path)).hexdigest() == entry.name:
                        slug_to_path[entry.name] = path
                        break
    return slug_to_path


_GEMINI_LIMIT_MARKERS = (
    "quota", "rate limit", "rate_limit", "429", "resource exhausted",
    "resource_exhausted", "too many requests", "capacity",
)


def gemini_text_content(content):
    """Flatten a Gemini record content value (string, part or parts) to text."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    if isinstance(content, list):
        return " ".join(filter(None, (gemini_text_content(part) for part in content)))
    return ""


def _gemini_record_text(record):
    return " ".join(str(record.get(key) or "") for key in ("content", "displayContent")) \
        if isinstance(record, dict) else ""


def gemini_session_limit_state(path):
    """Classify a Gemini session file's last turn: quota / error / idle / unknown."""
    records = _gemini_tail_records(path, limit=12)
    for record in reversed(records):
        rtype = record.get("type") if isinstance(record, dict) else None
        if rtype == "error":
            text = (_gemini_record_text(record) + " " + gemini_text_content(record.get("content"))).lower()
            return "quota" if any(m in text for m in _GEMINI_LIMIT_MARKERS) else "error"
        if rtype in ("gemini", "user", "info", "warning"):
            return "idle"
    return "unknown"


def _gemini_tail_records(path, limit=12):
    path = Path(path)
    try:
        if path.suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            messages = data.get("messages") if isinstance(data, dict) else None
            if not isinstance(messages, list):
                return []
            return [record for record in messages if isinstance(record, dict)][-limit:]
        with path.open("rb") as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - 256 * 1024))
            raw = stream.read()
    except (OSError, ValueError):
        return []
    records = []
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            records.append(value)
    return records[-limit:]


def gemini_user_count(path):
    """Count user records in a Gemini session file; -1 when unavailable."""
    path = Path(path)
    try:
        if path.suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            messages = data.get("messages") if isinstance(data, dict) else None
            if isinstance(messages, list):
                return sum(1 for m in messages if isinstance(m, dict) and m.get("type") == "user")
            return -1
        count = 0
        with path.open("rb") as stream:
            for line in stream:
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict) and value.get("type") == "user":
                    count += 1
        return count
    except (OSError, ValueError):
        return -1
