"""Export Codex or Claude Code JSONL transcripts as Markdown or plain text."""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import os
import shlex
import tempfile
from collections import Counter
import re
import sys
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any


TEXT_BLOCK_TYPES = {"input_text", "output_text", "text"}
DEFAULT_OUTPUT_TOOLS = ["Bash", "PowerShell", "exec_command", "shell_command", "shell", "local_shell_call", "container.exec"]
SHELL_TOOLS = {name.casefold() for name in DEFAULT_OUTPUT_TOOLS}
DEFAULT_OUTPUT_TOOLS.append("write_stdin")
IDENTIFIER_KEY_PATTERN = re.compile(r"(?:id|uuid)$", re.IGNORECASE)
LOCAL_COMMAND_CAVEAT_PATTERN = re.compile(r"^\s*<local-command-caveat>.*?</local-command-caveat>\s*$", re.DOTALL)
COMMAND_NAME_PATTERN = re.compile(r"^\s*<command-name>")
IDE_OPENED_FILE_TAG_PATTERN = re.compile(r"</?ide_opened_file>")
SYSTEM_REMINDER_PATTERN = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.DOTALL)
TASK_NOTIFICATION_PATTERN = re.compile(r"<task-notification>.*?</task-notification>\s*", re.DOTALL)
COMPACT_OUTPUT_PATTERN = re.compile(r"\s*<local-command-stdout>Compacted\s*</local-command-stdout>\s*")
SUBAGENT_HANDBACK_NOTE_PATTERN = re.compile(r"^That \"other Claude session\" is an agent working inside this same session[^\n]*\s*\Z", re.MULTILINE)
MID_TURN_MESSAGE_PATTERN = re.compile(r"The user sent a new message while you were working:\n(.*?)\n\s*This is how Claude Code surfaces messages the user sends mid-turn\b.*?Address the message above as you continue this turn\.", re.DOTALL)
PASTED_CONTENT_PATTERN = re.compile(r'<pasted_content id="([^"\n]+)">(.*?)</pasted_content id="\1">', re.DOTALL)
PASTED_IMAGE_PATTERN = re.compile(r"\[Image: original (\d+x\d+), displayed at \d+x\d+\. Multiply coordinates by \d+(?:\.\d+)? to map to original image\.\]")
LOCAL_COMMAND_STDOUT_OPEN_TAG_PATTERN = re.compile(r"<local-command-stdout>")
LOCAL_COMMAND_STDOUT_CLOSE_TAG_PATTERN = re.compile(r"</local-command-stdout>")
CONTENT_ESCAPE_PATTERN = re.compile(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')
UUIDV4_FILENAME_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


class TranscriptError(Exception):
    """Raised when the input transcript cannot be converted."""


class CombinedFilterAction(argparse.Action):
    """Set input and output filters together in command-line order."""

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: str, option_string: str | None = None) -> None:
        setattr(namespace, self.dest, values)
        setattr(namespace, f"{self.dest}_out", values)


@dataclass
class Message:
    """A visible user or assistant message."""
    role: str
    text: str
    timestamp: datetime | None = None


@dataclass
class ToolUse:
    """A tool call without transcript metadata or a call identifier."""
    name: str
    input: Any
    output: str = ""
    output_is_error: bool = False
    index: int | None = None
    result: str | None = None # Full result text for tool export; None when no result block exists
    raw_input: bool = False


@dataclass
class QuestionAnswer:
    """One asked question with its optional structured answer and choices."""
    question: str
    answer: Any = None
    options: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class QuestionAnswers:
    """An AskUserQuestion interaction kept outside ordinary tool filtering."""
    questions: list[QuestionAnswer]
    timestamp: datetime | None = None


@dataclass(frozen=True)
class ToolDisplay:
    """The normalized visible parts of a tool entry."""
    name: str
    description: str
    kind: str
    value: str


@dataclass
class CompactionMarker:
    """A point where the conversation was compacted."""
    timestamp: datetime | None = None


@dataclass
class CompactionSummary:
    """The summary of an applied compaction that replaces the conversation before it."""
    text: str
    timestamp: datetime | None = None


Event = Message | ToolUse | QuestionAnswers | CompactionMarker | CompactionSummary
FILENAME_VALID_CHAR = r'[^<>:"/\\|?*\x00-\x1f]'
WINDOWS_RESERVED_FILENAMES = {"con", "prn", "aux", "nul", "clock$", *(f"com{index}" for index in range(1, 10)), *(f"lpt{index}" for index in range(1, 10))}
TRUNCATION_MARKER = "[...]"


@dataclass(frozen=True)
class PreviewLimits:
    """Independent character and token budgets for one preview."""
    chars: int | None = None
    tokens: int | None = None

    @property
    def enabled(self) -> bool:
        return self.chars != 0 and self.tokens != 0


@lru_cache(maxsize=1)
def tokenizer_encoding() -> Any:
    """Load one shared o200k_base encoding only when tokenization is needed."""
    try:
        import tiktoken
    except ImportError as error:
        raise TranscriptError("tokenization requires tiktoken; install it with: py -m pip install tiktoken") from error
    try:
        return tiktoken.get_encoding("o200k_base")
    except Exception as error:
        raise TranscriptError(f"could not load tiktoken encoding o200k_base: {error}") from error


@dataclass
class TokenTruncator:
    """Use cached tiktoken IDs and Unicode-safe token boundaries for preview limits."""
    overshoot: int
    enabled: bool = True
    used: bool = False
    elapsed_ms: float = 0
    token_ids: dict[str, tuple[int, ...]] = field(default_factory=dict)
    boundaries: dict[str, tuple[tuple[int, int], ...]] = field(default_factory=dict)
    prefixes: dict[tuple[str, PreviewLimits], str] = field(default_factory=dict)

    def encode(self, value: str) -> tuple[int, ...]:
        """Tokenize literal transcript text, including strings resembling special tokens."""
        if not value:
            return ()
        if not self.enabled:
            raise TranscriptError("exact token limits require tokenizer truncation")
        if value not in self.token_ids:
            if len(self.token_ids) >= 4096:
                self.token_ids.clear()
                self.boundaries.clear()
                self.prefixes.clear()
            encoding = tokenizer_encoding()
            started = time.perf_counter()
            try:
                self.token_ids[value] = tuple(encoding.encode_ordinary(value))
            except (UnicodeError, ValueError) as error:
                raise TranscriptError(f"tiktoken encoding failed: {error}") from error
            finally:
                self.elapsed_ms += (time.perf_counter() - started) * 1000
            self.used = True
        return self.token_ids[value]

    def token_boundaries(self, value: str) -> tuple[tuple[int, int], ...]:
        """Return token-count and character-offset pairs only at complete UTF-8 characters."""
        if value not in self.boundaries:
            tokens = self.encode(value)
            encoding = tokenizer_encoding()
            token_edges: dict[int, int] = {}
            byte_offset = 0
            for count, token in enumerate(tokens, 1):
                byte_offset += len(encoding.decode_single_token_bytes(token))
                token_edges[byte_offset] = count
            edges = [(0, 0)]
            byte_offset = 0
            try:
                for index, character in enumerate(value, 1):
                    byte_offset += len(character.encode("utf-8"))
                    if byte_offset in token_edges:
                        edges.append((token_edges[byte_offset], index))
            except UnicodeError as error:
                raise TranscriptError(f"preview text is not valid Unicode: {error}") from error
            self.boundaries[value] = tuple(edges)
        return self.boundaries[value]

    def truncate(self, value: str, maximum: int) -> str:
        """Truncate at a real token boundary or fall back to a character cut."""
        if maximum == 0:
            return TRUNCATION_MARKER
        if len(value) <= maximum:
            return value
        if not self.enabled:
            return f"{value[:maximum]}{TRUNCATION_MARKER}"
        try:
            candidates = tuple(offset for _, offset in self.token_boundaries(value))
        except TranscriptError as error:
            self.enabled = False
            print(f"session-export.py: tokenizer truncation disabled: {error}", file=sys.stderr)
            return f"{value[:maximum]}{TRUNCATION_MARKER}"
        index = bisect_left(candidates, maximum)
        if index < len(candidates) and candidates[index] <= maximum + self.overshoot:
            boundary = candidates[index]
        else:
            boundary = candidates[index - 1] if index else 0
        if boundary == 0:
            return f"{value[:maximum]}{TRUNCATION_MARKER}"
        return value[:boundary] if boundary == len(value) else f"{value[:boundary]}{TRUNCATION_MARKER}"

    def prefix(self, value: str, limits: PreviewLimits) -> str:
        """Return an exact, Unicode-safe token prefix within both active budgets."""
        if not limits.enabled or not value:
            return ""
        key = (value, limits)
        if key in self.prefixes:
            return self.prefixes[key]
        tokens = self.encode(value)
        candidates = self.token_boundaries(value)
        maximum = len(tokens) if limits.tokens is None else min(len(tokens), limits.tokens)
        index = bisect_right(candidates, (maximum, len(value))) - 1
        if limits.chars is not None:
            char_offsets = tuple(offset for _, offset in candidates)
            index = min(index, bisect_right(char_offsets, limits.chars) - 1)
        while index > 0:
            shown = value[:candidates[index][1]]
            if limits.tokens is None or len(self.encode(shown)) <= limits.tokens:
                self.prefixes[key] = shown
                return shown
            index -= 1
        self.prefixes[key] = ""
        return ""

    def truncate_preview(self, value: str, limits: PreviewLimits) -> str:
        """Apply exact token limits when requested, otherwise retain character-only behavior."""
        if not limits.enabled:
            return ""
        if limits.tokens is None:
            return value if limits.chars is None else self.truncate(value, limits.chars)
        shown = self.prefix(value, limits)
        return shown if shown == value else f"{shown}{TRUNCATION_MARKER}"


PreparedTranscript = tuple[str, str, str | None, TokenTruncator, list[ToolUse], re.Pattern[str] | None] # Content, title, date, truncator, tools, cwd pattern


def is_existing_directory(value: str) -> bool:
    """Return whether a path names an existing directory."""
    if not value:
        return False
    try:
        return Path(value).is_dir()
    except (OSError, ValueError):
        return False


def build_cwd_pattern(cwd: str) -> re.Pattern[str] | None:
    """Build a case-insensitive pattern for child paths below a cwd."""
    parts = [part for part in re.split(r"[\\/]+", cwd.rstrip("\\/")) if part]
    if not parts:
        return None
    cwd_text = r"[\\/]+".join(re.escape(part) for part in parts)
    if cwd.startswith(("/", "\\")):
        cwd_text = r"[\\/]+" + cwd_text
    return re.compile(rf"(?<![\w:/\\]){cwd_text}[\\/]+(?={FILENAME_VALID_CHAR})", 0 if cwd.startswith("/") else re.IGNORECASE)


def choose_cwd_pattern(records: list[dict[str, Any]], manual_cwd: Path | None, no_cwd_strip: bool) -> re.Pattern[str] | None:
    """Select the manual or first valid automatic cwd pattern."""
    if no_cwd_strip:
        return None
    if manual_cwd is not None:
        cwd = str(manual_cwd)
        if not is_existing_directory(cwd):
            print(f"session-export.py: --cwd directory does not exist: {cwd}", file=sys.stderr)
            if not sys.stdin.isatty():
                print("session-export.py: continuing without cwd stripping because input is noninteractive", file=sys.stderr)
                return None
            print("Continue with this cwd for stripping? (y/N) ", end="", file=sys.stderr, flush=True)
            try:
                answer = sys.stdin.readline()
            except (OSError, KeyboardInterrupt):
                answer = ""
            print(file=sys.stderr)
            if answer.strip().casefold() != "y":
                return None
        return build_cwd_pattern(cwd)
    for record in records:
        cwd = record.get("cwd") or (record.get("payload", {}).get("cwd") if isinstance(record.get("payload"), dict) and record.get("type") in {"session_meta", "turn_context"} else None)
        if isinstance(cwd, str) and cwd:
            return build_cwd_pattern(cwd)
    return None


def strip_cwd_paths(text: str, cwd_pattern: re.Pattern[str] | None) -> str:
    """Strip a cwd prefix only when a valid child filename follows it."""
    return cwd_pattern.sub("", text) if cwd_pattern is not None else text


def non_negative_int(value: str) -> int:
    """Parse a non-negative integer argument."""
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be an integer") from error
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


def positive_int(value: str) -> int:
    """Parse a positive integer argument."""
    parsed = non_negative_int(value)
    if parsed == 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def preview_limits(value: str) -> tuple[int, int]:
    """Parse separate input and output preview budgets."""
    parts = value.split(",")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError("must contain two non-negative integers separated by a comma: IN,OUT")
    return non_negative_int(parts[0]), non_negative_int(parts[1])


def resolve_preview_limits(args: argparse.Namespace) -> tuple[PreviewLimits, PreviewLimits]:
    """Use character defaults only when no token budgets were requested."""
    chars = args.max_chars
    if chars is None and args.max_cmd_chars is not None:
        chars = (args.max_cmd_chars, 0)
    if chars is None:
        chars = (None, None) if args.max_tokens is not None else (200, 0)
    tokens = args.max_tokens if args.max_tokens is not None else (None, None)
    return PreviewLimits(chars[0], tokens[0]), PreviewLimits(chars[1], tokens[1])


def output_tool_names(value: str) -> set[str]:
    """Parse a case-insensitive replacement list of output tool names."""
    names = [name.strip() for name in value.split(",")]
    if any(not name for name in names):
        raise argparse.ArgumentTypeError("must contain comma-separated tool names without empty entries")
    return {name.casefold() for name in names}


def non_negative_finite_float(value: str) -> float:
    """Parse a non-negative finite floating-point argument."""
    try:
        parsed = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("must be a number") from error
    if not math.isfinite(parsed):
        raise argparse.ArgumentTypeError("must be finite")
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return parsed


def decode_content_escapes(value: str) -> str:
    """Decode standard JSON escape sequences in raw content."""
    def replace_escape(match: re.Match[str]) -> str:
        try:
            return json.loads(f'"{match.group(0)}"')
        except (json.JSONDecodeError, UnicodeError):
            return match.group(0)
    return CONTENT_ESCAPE_PATTERN.sub(replace_escape, value)


def normalized_content_lines(value: str) -> list[str]:
    """Decode and normalize raw content one line at a time."""
    decoded = decode_content_escapes(value)
    lines = [re.sub(r"\s+", " ", line).strip() for line in decoded.splitlines()]
    return lines or [""]


def normalized_content_pattern(value: str) -> str:
    """Decode and normalize a content filter pattern."""
    return re.sub(r"\s+", " ", decode_content_escapes(value)).strip()


def content_matches(value: str, pattern: str) -> bool:
    """Return whether any normalized content line matches a filter pattern."""
    normalized_pattern = normalized_content_pattern(pattern).casefold()
    lines = [line.casefold() for line in normalized_content_lines(value)]
    if "*" not in normalized_pattern and "?" not in normalized_pattern:
        return any(normalized_pattern in line for line in lines)
    regex_pattern = "".join(".*" if char == "*" else "." if char == "?" else re.escape(char) for char in normalized_pattern)
    matcher = re.compile(regex_pattern)
    return any(matcher.search(line) is not None for line in lines)


def content_match_count(value: str, pattern: str) -> int:
    """Count non-empty, non-overlapping matches on normalized content lines."""
    normalized_pattern = normalized_content_pattern(pattern).casefold()
    if not normalized_pattern:
        return 0
    regex_pattern = "".join(".*" if char == "*" else "." if char == "?" else re.escape(char) for char in normalized_pattern)
    matcher = re.compile(regex_pattern)
    return sum(1 for line in normalized_content_lines(value) for match in matcher.finditer(line.casefold()) if match.end() > match.start())


def content_filter_reason(value: str, contain: str | None, not_contain: str | None) -> str | None:
    """Return the first content-filter exclusion reason, if any."""
    if contain is not None and not content_matches(value, contain):
        return "--contain did not match"
    if not_contain is not None and content_matches(value, not_contain):
        return "--not-contain matched"
    return None


def first_transcript_cwd(records: list[dict[str, Any]]) -> str | None:
    """Return the first non-empty cwd stored by the transcript."""
    for record in records:
        cwd = record.get("cwd") or (record.get("payload", {}).get("cwd") if isinstance(record.get("payload"), dict) and record.get("type") in {"session_meta", "turn_context"} else None)
        if isinstance(cwd, str) and cwd:
            return cwd
    return None


def cwd_filter_reason(records: list[dict[str, Any]], from_cwd: str | None) -> str | None:
    """Return the cwd-filter exclusion reason, if any."""
    if from_cwd is None:
        return None
    cwd = first_transcript_cwd(records)
    return None if cwd is not None and content_matches(cwd, from_cwd) else "--from-cwd did not match"


def read_input_text(path: Path) -> str:
    """Read the raw session transcript text."""
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as error:
        raise TranscriptError(f"could not read {path}: {error}") from error


def parse_jsonl(path: Path, text: str | None = None, allow_partial: bool = False) -> list[dict[str, Any]]:
    """Read JSON objects from a UTF-8 JSONL file."""
    records: list[dict[str, Any]] = []
    raw_text = read_input_text(path) if text is None else text
    lines = raw_text.splitlines()
    for line_number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as error:
            if allow_partial and line_number == len(lines) and not raw_text.endswith(("\n", "\r")):
                print(f"session-export.py: ignoring incomplete last line in {path}", file=sys.stderr)
                break
            raise TranscriptError(f"invalid JSON on line {line_number}: {error.msg}") from error
        if isinstance(value, dict):
            records.append(value)
    return records


def has_wildcards(value: str) -> bool:
    """Return whether a filename filter contains supported wildcard characters."""
    return "*" in value or "?" in value


def normalize_claude_filter(value: str) -> str:
    """Add the JSONL suffix omitted from a filename filter."""
    return value if value.casefold().endswith(".jsonl") else f"{value}.jsonl"


def discover_claude_files(root: Path, filename_filter: str) -> list[Path]:
    """Find session JSONL files with UUIDv4 or UUIDv7 (and other UUID) names recursively."""
    try:
        files = [path for path in root.rglob("*") if path.is_file() and path.suffix.casefold() == ".jsonl" and UUIDV4_FILENAME_PATTERN.search(path.name) and (fnmatch.fnmatchcase(path.name.casefold(), filename_filter.casefold()) or (path.name.startswith("rollout-") and fnmatch.fnmatchcase(UUIDV4_FILENAME_PATTERN.search(path.name).group().casefold() + ".jsonl", filename_filter.casefold())))]
    except OSError as error:
        raise TranscriptError(f"could not scan {root}: {error}") from error
    return sorted(files, key=lambda path: str(path).casefold())


def resolve_input_files(input_path: Path) -> tuple[Path | None, list[Path], bool]:
    """Resolve a file, directory, or basename-only wildcard input into files."""
    if any(has_wildcards(part) for part in input_path.parts[:-1]):
        raise TranscriptError("wildcards are allowed only in the input filename")
    if has_wildcards(input_path.name):
        root = input_path.parent
        if not root.is_dir():
            raise TranscriptError(f"input directory does not exist: {root}")
        return root, discover_claude_files(root, normalize_claude_filter(input_path.name)), True
    if input_path.is_dir():
        return input_path, discover_claude_files(input_path, "*.jsonl"), True
    if input_path.is_file():
        return None, [input_path], False
    raise TranscriptError(f"input path does not exist: {input_path}")


def filter_source_files_by_age(input_paths: list[Path], args: argparse.Namespace, directory_input: bool) -> list[Path]:
    """Filter discovered source files by modification age when requested."""
    if not directory_input or args.max_days is None and args.max_hours is None:
        return input_paths
    maximum_age_seconds = args.max_days * 24 * 60 * 60 if args.max_days is not None else args.max_hours * 60 * 60
    now = time.time()
    eligible_paths: list[Path] = []
    for input_path in input_paths:
        try:
            age_seconds = now - input_path.stat().st_mtime
        except OSError as error:
            raise TranscriptError(f"could not inspect source file age for {input_path}: {error}") from error
        if age_seconds <= maximum_age_seconds:
            eligible_paths.append(input_path)
    return eligible_paths


def transcript_title(records: list[dict[str, Any]], input_path: Path, override: str | None) -> str:
    """Select a manual, custom, Claude-generated, or session-ID transcript title."""
    if override is not None:
        return override
    ai_title: str | None = None
    custom_title: str | None = None
    for record in records:
        if record.get("type") == "ai-title" and ai_title is None:
            title = record.get("aiTitle")
            if isinstance(title, str) and title.strip():
                ai_title = title
        elif record.get("type") == "custom-title":
            title = record.get("customTitle")
            if isinstance(title, str) and title.strip():
                custom_title = title
    if custom_title is not None:
        return custom_title
    if ai_title is not None:
        return ai_title
    return f"Claude Code Transcript - {input_path.stem}"


def fallback_transcript_title(input_path: Path) -> str:
    """Return the descriptive session-ID title used when no title is available."""
    return f"{'Codex' if input_path.name.startswith('rollout-') else 'Claude Code'} Transcript - {input_path.stem}"


def title_filename_stem(title: str, suffix: str, prefix: str = "") -> str | None:
    """Normalize a title to a valid Windows filename stem."""
    stem = title.lower().replace(" ", "-")
    stem = re.sub(r"-{2,}", "-", stem)
    stem = stem.translate(str.maketrans("", "", "?!,@"))
    stem = stem.rstrip(".")
    stem = re.sub(r"(?<!&)&(?!&)", "and", stem)
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", stem)
    reserved_name = stem.split(".", 1)[0]
    if not stem or reserved_name in WINDOWS_RESERVED_FILENAMES or len(prefix) + len(stem) + len(suffix) > 255:
        return None
    return stem


def title_output_path(input_path: Path, title: str, text_mode: bool, title_date: str | None = None) -> Path:
    """Return the title-derived output path or a safe session-ID fallback."""
    suffix = ".txt" if text_mode else ".md"
    prefix = f"{title_date}_" if title_date else ""
    stem = title_filename_stem(title, suffix, prefix)
    if stem is None:
        stem = title_filename_stem(fallback_transcript_title(input_path), suffix, prefix)
    if stem is None:
        raise TranscriptError("title could not be normalized to a valid Windows filename")
    return input_path.with_name(f"{prefix}{stem}{suffix}")


def message_blocks(value: Any) -> list[Any]:
    """Return message content blocks while preserving their source order."""
    if isinstance(value, list):
        return value
    return [value]


def message_role(record: dict[str, Any], message: dict[str, Any]) -> str | None:
    """Return the role carried by a message record."""
    role = message.get("role")
    if isinstance(role, str) and role in {"assistant", "user"}:
        return role
    record_type = record.get("type")
    return record_type if record_type in {"assistant", "user"} else None


def is_mid_turn_user_message(record: dict[str, Any]) -> bool:
    """Return whether a record is a queued prompt the user sent during a running turn."""
    attachment = record.get("attachment")
    if record.get("type") != "attachment" or not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
        return False
    origin = attachment.get("origin")
    return attachment.get("commandMode") == "prompt" and isinstance(origin, dict) and origin.get("kind") == "human"


def record_text(record: dict[str, Any]) -> str:
    """Join the text blocks of a record's message."""
    message = record.get("message")
    parts: list[str] = []
    for block in message_blocks(message.get("content") if isinstance(message, dict) else None):
        text = block.get("text") if isinstance(block, dict) and block.get("type") in TEXT_BLOCK_TYPES else block
        if isinstance(text, str):
            parts.append(text)
    return "\n\n".join(parts)


def apply_compactions(records: list[dict[str, Any]], keep_count: int | None) -> tuple[list[dict[str, Any]], set[str]]:
    """Drop records before the compaction after the newest keep_count ones, except those it preserved, and return its summary UUID."""
    if keep_count is None:
        return records, set()
    # Re-appended segments can repeat a summary; the last occurrence counts.
    summary_indexes: dict[str, int] = {}
    for index, record in enumerate(records):
        if record.get("isCompactSummary") is True and isinstance(record.get("uuid"), str):
            summary_indexes.pop(record["uuid"], None)
            summary_indexes[record["uuid"]] = index
    if len(summary_indexes) <= keep_count:
        return records, set()
    summary_uuid, summary_index = list(summary_indexes.items())[-keep_count - 1]
    parent_uuid = records[summary_index].get("parentUuid")
    boundary_candidates = [index for index in range(summary_index - 1, -1, -1) if records[index].get("subtype") == "compact_boundary"]
    boundary_index = next((index for index in boundary_candidates if records[index].get("uuid") == parent_uuid), boundary_candidates[0] if boundary_candidates else summary_index)
    metadata = records[boundary_index].get("compactMetadata") if records[boundary_index].get("subtype") == "compact_boundary" else None
    preserved = metadata.get("preservedMessages") if isinstance(metadata, dict) else None
    preserved_uuids = set(preserved.get("uuids") or []) if isinstance(preserved, dict) else set()
    # Messages the compaction kept in context are stored before its boundary and keep their file position.
    kept = [record for record in records[:boundary_index] if record.get("uuid") in preserved_uuids]
    return kept + records[boundary_index:], {summary_uuid}


def is_tool_result_record(record: dict[str, Any]) -> bool:
    """Return whether a record contains a tool-result block."""
    message = record.get("message")
    return isinstance(message, dict) and any(isinstance(block, dict) and block.get("type") == "tool_result" for block in message_blocks(message.get("content")))


def tool_result_text(content: Any, cwd_pattern: re.Pattern[str] | None, keep_system_reminders: bool) -> str:
    """Extract literal result text without applying chat-message transformations."""
    parts: list[str] = []
    for block in message_blocks(content):
        if isinstance(block, str):
            text = block
        elif isinstance(block, dict) and block.get("type") in TEXT_BLOCK_TYPES:
            text = block.get("text")
        else:
            continue
        if isinstance(text, str):
            cleaned = text if keep_system_reminders else SYSTEM_REMINDER_PATTERN.sub("", text)
            cleaned = strip_cwd_paths(cleaned, cwd_pattern).rstrip()
            if cleaned.strip():
                parts.append(cleaned)
    return "\n\n".join(parts)


def export_message_text(text: str, cwd_pattern: re.Pattern[str] | None, keep_system_reminders: bool = False, user_message: bool = False, keep_compact_summaries: bool = False) -> str | None:
    """Filter command messages and remove local IDE markers from visible text."""
    if LOCAL_COMMAND_CAVEAT_PATTERN.fullmatch(text) or COMMAND_NAME_PATTERN.match(text):
        return None
    if not keep_compact_summaries and COMPACT_OUTPUT_PATTERN.fullmatch(text):
        return None
    # Messages left empty after removing system reminders or task notifications are dropped with their role heading.
    cleaned = text if keep_system_reminders else SYSTEM_REMINDER_PATTERN.sub("", text)
    cleaned = TASK_NOTIFICATION_PATTERN.sub("", cleaned)
    if user_message:
        cleaned = MID_TURN_MESSAGE_PATTERN.sub(r"\1", cleaned)
        cleaned = SUBAGENT_HANDBACK_NOTE_PATTERN.sub("", cleaned)
        cleaned = PASTED_CONTENT_PATTERN.sub(r"\2", cleaned)
        cleaned = PASTED_IMAGE_PATTERN.sub(r"[Image, \1]", cleaned)
    cleaned = IDE_OPENED_FILE_TAG_PATTERN.sub("", cleaned)
    cleaned = LOCAL_COMMAND_STDOUT_OPEN_TAG_PATTERN.sub("Local command output: ", cleaned)
    cleaned = LOCAL_COMMAND_STDOUT_CLOSE_TAG_PATTERN.sub("", cleaned)
    cleaned = strip_cwd_paths(cleaned, cwd_pattern)
    return postprocess_local_links(cleaned) if cleaned.strip() else None


def parse_timestamp(value: Any) -> datetime | None:
    """Parse a transcript timestamp when it uses a supported ISO-8601 form."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(f"{value[:-1]}+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None


def display_timestamp(timestamp: datetime, time_mode: str) -> datetime:
    """Convert a timestamp to the selected display timezone."""
    # Keep the source clock time unless a display timezone was requested.
    if time_mode == "local":
        return timestamp.astimezone()
    if time_mode == "utc":
        return timestamp.astimezone(timezone.utc)
    return timestamp


def transcript_date(records: list[dict[str, Any]], time_mode: str) -> str | None:
    """Return the first valid record's date in the display timezone."""
    date_mode = "local" if time_mode == "none" else time_mode
    for record in records:
        timestamp = parse_timestamp(record.get("timestamp"))
        if timestamp is not None:
            return display_timestamp(timestamp, date_mode).strftime("%Y-%m-%d")
    return None


def collect_events(records: list[dict[str, Any]], cwd_pattern: re.Pattern[str] | None, keep_system_reminders: bool = False, keep_compact_summaries: bool = False,
                   include_skills: bool = False, output_tools: set[str] | None = None, collect_results: bool = False, expanded_summary_uuids: set[str] | None = None) -> list[Event]:
    """Collect visible chat and tool calls in transcript order."""
    events: list[Event] = []
    skill_tool_ids: set[str] = set()
    slash_command_uuids: set[str] = set()
    tool_result_ids: set[str] = set()
    answers_by_tool_id: dict[str, dict[str, Any]] = {}
    outputs_by_tool_id: dict[str, list[str]] = {}
    results_by_tool_id: dict[str, list[str]] = {}
    failed_tool_ids: set[str] = set()
    tool_index = 0
    for record in records:
        if record.get("type") in {"last-prompt", "api-request-blob"}:
            continue
        message = record.get("message")
        if isinstance(message, dict):
            for block in message_blocks(message.get("content")):
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Skill" and isinstance(block.get("id"), str):
                    skill_tool_ids.add(block["id"])
            # Skills invoked as slash commands have no Skill tool call; their body is a companion of the command record.
            if message.get("role") == "user" and isinstance(record.get("uuid"), str) and "<command-name>" in record_text(record):
                slash_command_uuids.add(record["uuid"])
        if not is_tool_result_record(record):
            continue
        if isinstance(record.get("uuid"), str):
            tool_result_ids.add(record["uuid"])
        result = record.get("toolUseResult")
        answers = result.get("answers") if isinstance(result, dict) else None
        for block in message_blocks(record["message"].get("content")):
            if not isinstance(block, dict) or block.get("type") != "tool_result" or not isinstance(block.get("tool_use_id"), str):
                continue
            tool_id = block["tool_use_id"]
            if isinstance(answers, dict) and block.get("is_error") is not True:
                answers_by_tool_id.setdefault(tool_id, answers)
            if (output_tools is None and not collect_results) or (record.get("isCompactSummary") is True and not keep_compact_summaries):
                continue
            # The result block is canonical; toolUseResult can repeat the same stdout.
            output = tool_result_text(block.get("content"), cwd_pattern, keep_system_reminders)
            if collect_results:
                results_by_tool_id.setdefault(tool_id, [])
                if output:
                    results_by_tool_id[tool_id].append(output)
            if output_tools is None:
                continue
            if output:
                outputs_by_tool_id.setdefault(tool_id, []).append(output)
            if block.get("is_error") is True:
                failed_tool_ids.add(tool_id)
    for record in records:
        # API request blobs repeat messages that already have their own records.
        if record.get("type") in {"last-prompt", "api-request-blob"}:
            continue
        source_tool_id = record.get("sourceToolUseID")
        if not include_skills and record.get("isMeta") is True and record.get("turnCompanion") is True and (
                (isinstance(source_tool_id, str) and source_tool_id in skill_tool_ids) or record.get("parentUuid") in slash_command_uuids):
            continue
        if record.get("isCompactSummary") is True and expanded_summary_uuids and record.get("uuid") in expanded_summary_uuids:
            text = export_message_text(record_text(record), cwd_pattern, keep_system_reminders)
            if text is not None:
                events.append(CompactionSummary(text, parse_timestamp(record.get("timestamp"))))
            continue
        if record.get("isCompactSummary") is True and not keep_compact_summaries:
            events.append(CompactionMarker(parse_timestamp(record.get("timestamp"))))
            continue

        # Mid-turn user messages are only stored as queued command attachments.
        message = {"role": "user", "content": record["attachment"].get("prompt")} if is_mid_turn_user_message(record) else record.get("message")
        if not isinstance(message, dict):
            continue
        role = message_role(record, message)
        if role is None:
            continue
        user_message = role == "user"
        # Tool-result companions use the user role for metadata, not a human message.
        parent_uuid = record.get("parentUuid")
        if user_message and record.get("isMeta") is True and record.get("turnCompanion") is True and isinstance(parent_uuid, str) and parent_uuid in tool_result_ids:
            role = "assistant"
        timestamp = parse_timestamp(record.get("timestamp"))
        for block in message_blocks(message.get("content")):
            if isinstance(block, str):
                text = export_message_text(block, cwd_pattern, keep_system_reminders, user_message, keep_compact_summaries)
                if text is not None:
                    events.append(Message(role=role, text=text, timestamp=timestamp))
                continue
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type in TEXT_BLOCK_TYPES and isinstance(block.get("text"), str):
                text = export_message_text(block["text"], cwd_pattern, keep_system_reminders, user_message, keep_compact_summaries)
                if text is not None:
                    events.append(Message(role=role, text=text, timestamp=timestamp))
                continue
            if block_type == "tool_use":
                name = block.get("name")
                if name == "AskUserQuestion":
                    tool_input = block.get("input")
                    questions = tool_input.get("questions") if isinstance(tool_input, dict) else None
                    answers = answers_by_tool_id.get(block.get("id"), {}) if isinstance(block.get("id"), str) else {}
                    if isinstance(questions, list):
                        entries: list[QuestionAnswer] = []
                        for question in questions:
                            if isinstance(question, dict) and isinstance(question.get("question"), str):
                                options = question.get("options") if isinstance(question.get("options"), list) else []
                                entries.append(QuestionAnswer(question["question"], answers.get(question["question"]), options))
                        if entries:
                            events.append(QuestionAnswers(entries, timestamp))
                    continue
                name = name if isinstance(name, str) and name else "Unknown tool"
                tool_id = block.get("id")
                include_output = output_tools is not None and (name.casefold() in output_tools or "*" in output_tools) and isinstance(tool_id, str)
                output = "\n\n".join(outputs_by_tool_id.get(tool_id, [])) if include_output else ""
                results = results_by_tool_id.get(tool_id) if isinstance(tool_id, str) else None
                tool_index += 1
                events.append(ToolUse(name=name, input=block.get("input"), output=output, output_is_error=include_output and tool_id in failed_tool_ids, index=tool_index,
                                      result="\n\n".join(results) if results is not None else None))
    return events


def is_identifier_key(key: str) -> bool:
    """Return whether a field name identifies a transcript entity."""
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return bool(IDENTIFIER_KEY_PATTERN.search(normalized))


def remove_identifier_fields(value: Any) -> Any:
    """Remove identifier-like object fields recursively."""
    if isinstance(value, dict):
        return {key: remove_identifier_fields(item) for key, item in value.items() if not isinstance(key, str) or not is_identifier_key(key)}
    if isinstance(value, list):
        return [remove_identifier_fields(item) for item in value]
    return value


def compact_json(value: Any) -> str:
    """Serialize tool input compactly after removing identifier fields."""
    sanitized = remove_identifier_fields(value)
    if sanitized is None or sanitized == {} or sanitized == []:
        return ""
    try:
        return json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return str(sanitized)


def input_field(tool: ToolUse, name: str) -> str:
    """Return a string tool input field when available."""
    if not isinstance(tool.input, dict):
        return ""
    value = tool.input.get(name)
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def truncate_command(command: str, limits: PreviewLimits, truncator: TokenTruncator | None = None) -> str:
    """Limit a single-line command while leaving its Markdown fence intact."""
    command = command.rstrip()
    if limits.tokens is not None:
        return truncate_tool_text(command, limits, truncator)
    leading_length = len(command) - len(command.lstrip())
    leading = command[:leading_length]
    content = command[leading_length:]
    shown = truncate_tool_text(content, limits, truncator)
    return f"{leading}{shown}"


def balanced_budgets(lengths: list[int], maximum: int) -> list[int]:
    """Blend equal and proportional line budgets to avoid outlier starvation."""
    total = sum(lengths)
    if total == 0 or maximum <= 0:
        return [0] * len(lengths)
    active = [index for index, length in enumerate(lengths) if length]
    fixed_budget = maximum / len(active)
    desired = [(fixed_budget + maximum * length / total) / 2 if length else 0 for length in lengths]
    allocations = [min(length, int(desired[index])) for index, length in enumerate(lengths)]
    remainder = maximum - sum(allocations)
    while remainder:
        order = sorted(active, key=lambda index: (desired[index] - allocations[index], lengths[index]), reverse=True)
        changed = False
        for index in order:
            if allocations[index] < lengths[index]:
                allocations[index] += 1
                remainder -= 1
                changed = True
                if not remainder:
                    break
        if not changed:
            break
    return allocations


def multiline_line_limit(maximum: int, maximum_lines: int) -> int:
    """Return the derived number of visible source lines for a command."""
    return max(2, min(maximum_lines, maximum // 32))


def is_multiline_command_closer(line: str) -> bool:
    """Return whether a line is a standalone double-quote command closer."""
    return line.strip() == '"'


def truncate_token_lines(lines: list[str], limits: PreviewLimits, truncator: TokenTruncator) -> list[str]:
    """Share exact budgets across retained lines, including whitespace and closing lines."""
    maximum = limits.tokens
    if maximum is None:
        raise TranscriptError("exact multiline truncation requires a token budget")
    payload = "\n".join(lines)
    token_count = len(truncator.encode(payload))
    if token_count <= maximum and (limits.chars is None or len(payload) <= limits.chars):
        return lines
    token_allocations = balanced_budgets([len(truncator.encode(line)) for line in lines], maximum)
    char_allocations: list[int | None] = [None] * len(lines) if limits.chars is None else balanced_budgets([len(line) for line in lines], limits.chars)
    shown = [truncator.prefix(line, PreviewLimits(chars, tokens)) for line, chars, tokens in zip(lines, char_allocations, token_allocations)]
    retained = [bool(part) or not line for line, part in zip(lines, shown)]
    while True:
        # Omission markers and their layout are not source text and do not consume preview budgets.
        payload = "\n".join(part for part, keep in zip(shown, retained) if keep)
        token_overage = len(truncator.encode(payload)) - maximum
        char_overage = 0 if limits.chars is None else len(payload) - limits.chars
        if token_overage <= 0 and char_overage <= 0:
            break
        candidates = [index for index, part in enumerate(shown) if part]
        if not candidates:
            retained[max(index for index, keep in enumerate(retained) if keep)] = False
            continue
        index = max(candidates, key=lambda item: (len(truncator.encode(shown[item])), len(shown[item]), -item))
        if char_overage > 0:
            char_allocations[index] = max(0, len(shown[index]) - char_overage)
        else:
            token_allocations[index] = max(0, len(truncator.encode(shown[index])) - max(1, token_overage))
        shown[index] = truncator.prefix(lines[index], PreviewLimits(char_allocations[index], token_allocations[index]))
        retained[index] = bool(shown[index])
    return [part if keep and part == line else f"{part}{TRUNCATION_MARKER}" for line, part, keep in zip(lines, shown, retained)]


def truncate_multiline_command(command: str, limits: PreviewLimits, truncator: TokenTruncator | None = None, max_cmd_lines: int = 20) -> str:
    """Render a bounded head-and-tail excerpt of a shell command."""
    command = command.rstrip()
    if not limits.enabled:
        return ""
    maximum = limits.chars
    lines = [line.rstrip() for line in command.splitlines()]
    if len(lines) <= 1:
        return truncate_command(command, limits, truncator)
    line_limit = max(2, max_cmd_lines) if maximum is None else multiline_line_limit(maximum, max_cmd_lines)
    counted_indices = [index for index, line in enumerate(lines) if not is_multiline_command_closer(line)]
    omitted_count = len(counted_indices) - line_limit
    marker: str | None = None
    head_count = len(lines)
    if omitted_count >= 2:
        head_count = (line_limit + 1) // 2
        tail_count = line_limit - head_count
        head_end = counted_indices[head_count - 1]
        tail_start = counted_indices[-tail_count]
        lines = [*lines[:head_end + 1], *lines[tail_start:]]
        head_count = head_end + 1
        marker = f"[... {omitted_count} lines omitted ...]"
    line_breaks = len(lines) - 1
    contents = [line.lstrip() for line in lines]
    closers = [is_multiline_command_closer(line) for line in lines]
    if limits.tokens is not None:
        tokenizer = truncator if truncator is not None else TokenTruncator(0)
        rendered = truncate_token_lines(lines, limits, tokenizer)
    elif maximum is None or sum(len(content) for content, closer in zip(contents, closers) if not closer) + line_breaks <= maximum:
        rendered = lines
    else:
        content_budget = max(0, maximum - line_breaks)
        allocations = balanced_budgets([0 if closer else len(content) for content, closer in zip(contents, closers)], content_budget)
        rendered = []
        for line, content, closer, allocation in zip(lines, contents, closers, allocations):
            if closer:
                rendered.append(line)
                continue
            leading = line[:len(line) - len(content)]
            shown = truncator.truncate(content, allocation) if truncator is not None else TokenTruncator(0, False).truncate(content, allocation)
            rendered.append(f"{leading}{shown}")
    if marker is not None:
        rendered.insert(head_count, marker)
    return "\n".join(rendered)


def truncate_tool_text(value: str, limits: PreviewLimits, truncator: TokenTruncator | None = None) -> str:
    """Limit non-shell tool details while retaining a truncation marker."""
    value = value.rstrip()
    tokenizer = truncator if truncator is not None else TokenTruncator(0, limits.tokens is not None)
    return tokenizer.truncate_preview(value, limits)


def inline_code(value: str) -> str:
    """Wrap text in a Markdown code span with a safe delimiter."""
    longest = max((len(match.group(0)) for match in re.finditer(r"`+", value)), default=0)
    delimiter = "`" * (longest + 1)
    padding = " " if value.startswith("`") or value.endswith("`") else ""
    return f"{delimiter}{padding}{value}{padding}{delimiter}"


def postprocess_local_links(text: str) -> str:
    """Replace redundant local Markdown links with inline-code paths."""
    link_pattern = re.compile(r"\[([^\]\r\n]+)\]\(([^)\r\n]+)\)")

    def replace_link(match: re.Match[str]) -> str:
        label = match.group(1).strip()
        destination = match.group(2).strip()
        if destination.startswith("<") and ">" in destination:
            target = destination[1:destination.index(">")]
        else:
            target = destination.split(None, 1)[0]
        if re.match(r"^(?:[A-Za-z][A-Za-z0-9+.-]*:|//)", target):
            return match.group(0)
        link_tail = re.split(r"[/\\]", re.split(r"[?#]", target, 1)[0].rstrip("/"))[-1]
        return inline_code(target) if link_tail.casefold() == label.casefold() else match.group(0)

    converted = link_pattern.sub(replace_link, text)
    return re.sub(r"\*\*((?:`+)[^`\r\n]*`+)\*\*", r"\1", converted)


def fenced_block(value: str) -> str:
    """Render a language-neutral fenced Markdown code block."""
    longest = max((len(match.group(0)) for match in re.finditer(r"`+", value)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{value.rstrip()}\n{fence}"


def tool_display(tool: ToolUse, input_limits: PreviewLimits, cwd_pattern: re.Pattern[str] | None, truncator: TokenTruncator | None = None, max_cmd_lines: int = 20) -> ToolDisplay:
    """Normalize the visible parts of one tool call."""
    name = tool.name
    normalized_name = name.casefold()
    shell_tool = normalized_name in SHELL_TOOLS
    description = strip_cwd_paths(input_field(tool, "description"), cwd_pattern)
    command = strip_cwd_paths(input_field(tool, "command"), cwd_pattern)
    if description:
        if not shell_tool and input_limits.enabled:
            description = truncate_tool_text(description.strip(), input_limits, truncator)
        else:
            description = description.strip()
    if not input_limits.enabled:
        return ToolDisplay(name, description, "input", "")
    if shell_tool and command:
        command = truncate_multiline_command(command, input_limits, truncator, max_cmd_lines)
        return ToolDisplay(name, description, "command", command)
    elif normalized_name in {"edit", "read"}:
        file_path = strip_cwd_paths(input_field(tool, "file_path"), cwd_pattern)
        if file_path:
            return ToolDisplay(name, description, "file", truncate_tool_text(file_path, input_limits, truncator))
    details = truncate_tool_text(strip_cwd_paths(tool.input if isinstance(tool.input, str) and tool.raw_input else compact_json(tool.input), cwd_pattern), input_limits, truncator)
    return ToolDisplay(name, description, "input", details)


def chunked_read_signature(tool: ToolUse) -> tuple[str, dict[str, Any]] | None:
    """Return the file path and non-chunking Read arguments for grouping."""
    if tool.name.casefold() != "read" or not isinstance(tool.input, dict):
        return None
    file_path = tool.input.get("file_path")
    if not isinstance(file_path, str):
        return None
    arguments = {key: value for key, value in tool.input.items() if key not in {"file_path", "offset", "limit"}}
    return file_path, arguments


def grouped_tool_descriptions(tools: list[ToolUse], input_limits: PreviewLimits, cwd_pattern: re.Pattern[str] | None, truncator: TokenTruncator | None = None,
                              max_cmd_lines: int = 20) -> tuple[str, ...]:
    """Collect non-empty normalized descriptions in source order."""
    descriptions: list[str] = []
    for tool in tools:
        description = strip_cwd_paths(input_field(tool, "description"), cwd_pattern).strip()
        if description and tool.name.casefold() not in SHELL_TOOLS and input_limits.enabled:
            description = truncate_tool_text(description, input_limits, truncator)
        if not description and tool.name.casefold() in SHELL_TOOLS and tool.raw_input is False and tool.name.casefold() not in {"bash", "powershell"} and input_limits.enabled:
            command = strip_cwd_paths(input_field(tool, "command"), cwd_pattern)
            description = truncate_tool_text(command.splitlines()[0], input_limits, truncator) if command.splitlines() else ""
        if description:
            descriptions.append(description)
    return tuple(descriptions)


def tool_markdown(tool: ToolUse, input_limits: PreviewLimits, cwd_pattern: re.Pattern[str] | None, count: int = 1, chunked: bool = False, descriptions: tuple[str, ...] = (),
                  truncator: TokenTruncator | None = None, max_cmd_lines: int = 20, output_limits: PreviewLimits = PreviewLimits(chars=0), show_index: bool = False) -> str:
    """Render one tool call as readable Markdown."""
    display = tool_display(tool, input_limits, cwd_pattern, truncator, max_cmd_lines)
    suffix = f" {tool.index}" if show_index and tool.index is not None else ""
    suffix += f" [x{count}]" if count > 1 else ""
    if chunked:
        suffix += " (Chunked)"
    body: list[str] = [f"### {display.name}{suffix}"]
    if count > 1 and descriptions:
        body.append("\n".join(f"- {description}" for description in descriptions))
    elif display.description:
        body.append(display.description)
    if display.kind == "file" and display.value != TRUNCATION_MARKER:
        body.append(f"File: {inline_code(display.value)}")
    elif display.value:
        body.append(fenced_block(display.value))
    if output_limits.enabled and tool.output:
        label = "Output (error):" if tool.output_is_error else "Output:"
        body.extend((label, fenced_block(truncate_tool_text(tool.output, output_limits, truncator))))
    return "\n\n".join(body)


def tool_text(tool: ToolUse, input_limits: PreviewLimits, cwd_pattern: re.Pattern[str] | None, count: int = 1, chunked: bool = False, descriptions: tuple[str, ...] = (),
              truncator: TokenTruncator | None = None, max_cmd_lines: int = 20, output_limits: PreviewLimits = PreviewLimits(chars=0), show_index: bool = False) -> str:
    """Render one tool call as minimally formatted plain text."""
    display = tool_display(tool, input_limits, cwd_pattern, truncator, max_cmd_lines)
    suffix = f" {tool.index}" if show_index and tool.index is not None else ""
    suffix += f" [x{count}]" if count > 1 else ""
    if chunked:
        suffix += " (Chunked)"
    lines = [f"{display.name}{suffix}"]
    if count > 1 and descriptions:
        lines.extend(f"- {description}" for description in descriptions)
    elif display.description:
        lines.append(display.description)
    if display.kind == "command":
        lines.extend(("Command:", display.value.rstrip()))
    elif display.kind == "file":
        lines.append(f"File: {display.value}")
    elif display.value:
        lines.append(f"Input: {display.value}")
    if output_limits.enabled and tool.output:
        label = "Output (error):" if tool.output_is_error else "Output:"
        lines.extend((label, truncate_tool_text(tool.output, output_limits, truncator)))
    return "\n".join(lines)


def group_tool_events(events: list[Event], input_limits: PreviewLimits, cwd_pattern: re.Pattern[str] | None, collapse: bool, truncator: TokenTruncator | None = None,
                      max_cmd_lines: int = 20) -> list[tuple[Event, int, bool, tuple[str, ...]]]:
    """Group adjacent tool events by name and chunked Read events by signature."""
    grouped: list[tuple[Event, int, bool, tuple[str, ...]]] = []
    index = 0
    while index < len(events):
        event = events[index]
        if not collapse or not isinstance(event, ToolUse):
            grouped.append((event, 1, False, ()))
            index += 1
            continue
        read_signature = chunked_read_signature(event)
        if read_signature is not None:
            chunked_end = index + 1
            while chunked_end < len(events) and isinstance(events[chunked_end], ToolUse) and chunked_read_signature(events[chunked_end]) == read_signature:
                chunked_end += 1
            if chunked_end > index + 1 and any(events[group_index].input != event.input for group_index in range(index + 1, chunked_end)):
                tools = [events[group_index] for group_index in range(index, chunked_end)]
                grouped.append((event, chunked_end - index, True, grouped_tool_descriptions(tools, input_limits, cwd_pattern, truncator, max_cmd_lines)))
                index = chunked_end
                continue
        tool_name = event.name.casefold()
        count = 1
        descriptions = list(grouped_tool_descriptions([event], input_limits, cwd_pattern, truncator, max_cmd_lines))
        index += 1
        while index < len(events) and isinstance(events[index], ToolUse):
            if events[index].name.casefold() != tool_name:
                break
            descriptions.extend(grouped_tool_descriptions([events[index]], input_limits, cwd_pattern, truncator, max_cmd_lines))
            count += 1
            index += 1
        grouped.append((event, count, False, tuple(descriptions)))
    return grouped


def role_label(role: str, assistant_label: str = "Claude") -> str:
    """Return the readable transcript label for a message role."""
    return "User" if role == "user" else assistant_label


def message_label(message: Message, time_mode: str, uppercase: bool = False, assistant_label: str = "Claude") -> str:
    """Return the role label with an optional message time."""
    label = role_label(message.role, assistant_label).upper() if uppercase else role_label(message.role, assistant_label)
    return timed_label(label, message.timestamp, time_mode)


def timed_label(label: str, timestamp: datetime | None, time_mode: str) -> str:
    """Append an optional display time to a heading label."""
    if timestamp is None or time_mode == "none":
        return label
    timestamp = display_timestamp(timestamp, time_mode)
    return f"{label} at {timestamp.strftime('%H:%M')}"


def markdown_message_text(text: str) -> str:
    """Escape line-leading hashtags without changing headings or fenced code."""
    lines: list[str] = []
    fence_character: str | None = None
    fence_length = 0
    for line in text.strip().splitlines(keepends=True):
        fence_match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)", line)
        if fence_character is not None:
            # Only a matching fence with sufficient length can end the code block.
            if fence_match and fence_match[1][0] == fence_character and len(fence_match[1]) >= fence_length and not fence_match[2].strip():
                fence_character = None
        elif fence_match and (fence_match[1][0] == "~" or "`" not in fence_match[2]):
            fence_character = fence_match[1][0]
            fence_length = len(fence_match[1])
        else:
            # Preserve intentional headings with whitespace after their hashes.
            line = re.sub(r"^( {0,3})(#+)(?=[^#\s])", lambda match: f"{match[1]}\\{match[2]}", line)
        lines.append(line)
    return "".join(lines)


def plain_message_text(text: str) -> str:
    """Remove common Markdown presentation while preserving message content."""
    lines: list[str] = []
    fence_character: str | None = None
    for line in text.splitlines():
        fence_match = re.match(r"^\s*(`{3,}|~{3,})", line)
        if fence_match:
            character = fence_match.group(1)[0]
            if fence_character is None:
                fence_character = character
            elif character == fence_character:
                fence_character = None
            continue
        if fence_character is None:
            line = re.sub(r"^\s{0,3}#{1,6}\s+", "", line)
            line = re.sub(r"^\s{0,3}>\s?", "", line)
            line = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", line)
            line = re.sub(r"(`+)([^`\n]+?)\1", r"\2", line)
            line = re.sub(r"(\*\*|__)(.+?)\1", r"\2", line)
            line = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"\1", line)
            line = re.sub(r"(?<!_)_([^_\n]+)_(?!_)", r"\1", line)
        lines.append(line)
    return "\n".join(lines).strip()


def question_answer_text(answer: Any) -> str | None:
    """Format a structured answer without parsing the tool's prose result."""
    if answer is None:
        return None
    if isinstance(answer, str):
        return answer.removesuffix(" (Recommended)")
    if isinstance(answer, list) and all(isinstance(item, str) for item in answer):
        return ", ".join(item.removesuffix(" (Recommended)") for item in answer)
    return json.dumps(answer, ensure_ascii=False)


def render_question_answers(event: QuestionAnswers, verbose: bool, markdown: bool, time_mode: str, assistant_label: str = "Claude") -> str:
    """Render one standalone question-and-answer section."""
    format_text = markdown_message_text if markdown else plain_message_text
    title = timed_label("Q&A", event.timestamp, time_mode)
    parts = [f"## {title}" if markdown else title]
    for entry in event.questions:
        answer = question_answer_text(entry.answer)
        heading = f"{assistant_label} Question (Unanswered)" if answer is None else f"{assistant_label} Question"
        question = format_text(entry.question)
        lines = [f"### {heading}\n\n{question}" if markdown else f"{heading}\n{question}"]
        for option in entry.options:
            if not isinstance(option, dict) or not isinstance(option.get("label"), str):
                continue
            label = format_text(option["label"])
            description = format_text(option["description"]) if verbose and isinstance(option.get("description"), str) else ""
            lines.append(f"- {label}: {description}" if description else f"- {label}")
        parts.append("\n".join(lines))
        if answer is not None:
            formatted_answer = format_text(answer)
            parts.append(f"### User Answer\n\n{formatted_answer}" if markdown else f"User Answer\n{formatted_answer}")
    return "\n\n".join(parts)


def render_markdown(title: str, events: list[Event], input_limits: PreviewLimits, cwd_pattern: re.Pattern[str] | None, collapse_dupes: bool,
                    truncator: TokenTruncator | None = None, merge_messages: bool = True, time_mode: str = "none", max_cmd_lines: int = 20,
                    verbose_qa: bool = False, output_limits: PreviewLimits = PreviewLimits(chars=0), show_index: bool = False, assistant_label: str = "Claude") -> str:
    """Render events as a Markdown transcript."""
    parts = [f"# {title}"]
    tool_heading_required = True
    previous_assistant_message = False
    # Indexed headings must map to exactly one tool call.
    collapse = collapse_dupes and not output_limits.enabled and not show_index
    for event, count, chunked, descriptions in group_tool_events(events, input_limits, cwd_pattern, collapse, truncator, max_cmd_lines):
        if isinstance(event, Message):
            text = markdown_message_text(event.text)
            # Keep consecutive assistant bodies in one section with a visible time separator.
            if merge_messages and previous_assistant_message and event.role == "assistant":
                parts[-1] = f"{parts[-1]}\n\n...\n\n{text}"
            else:
                parts.append(f"## {message_label(event, time_mode, assistant_label=assistant_label)}\n\n{text}")
            previous_assistant_message = event.role == "assistant"
            tool_heading_required = event.role == "user"
        elif isinstance(event, QuestionAnswers):
            parts.append(render_question_answers(event, verbose_qa, True, time_mode, assistant_label))
            previous_assistant_message = False
            tool_heading_required = True
        elif isinstance(event, CompactionMarker):
            parts.append(f"## {timed_label('Conversation compacted', event.timestamp, time_mode)}")
            previous_assistant_message = False
            tool_heading_required = True
        elif isinstance(event, CompactionSummary):
            parts.append(f"## {timed_label('Compaction Summary', event.timestamp, time_mode)}\n\n{markdown_message_text(event.text)}")
            previous_assistant_message = False
            tool_heading_required = True
        else:
            previous_assistant_message = False
            if tool_heading_required:
                parts.append(f"## {assistant_label}")
                tool_heading_required = False
            parts.append(tool_markdown(event, input_limits, cwd_pattern, count, chunked, descriptions, truncator, max_cmd_lines, output_limits, show_index))
    return "\n\n".join(parts) + "\n"


def render_text(title: str, events: list[Event], input_limits: PreviewLimits, cwd_pattern: re.Pattern[str] | None, collapse_dupes: bool,
                truncator: TokenTruncator | None = None, merge_messages: bool = True, time_mode: str = "none", max_cmd_lines: int = 20,
                verbose_qa: bool = False, output_limits: PreviewLimits = PreviewLimits(chars=0), show_index: bool = False, assistant_label: str = "Claude") -> str:
    """Render events as minimally formatted plain text."""
    parts: list[str] = [title]
    previous_assistant_message = False
    # Indexed headings must map to exactly one tool call.
    collapse = collapse_dupes and not output_limits.enabled and not show_index
    for event, count, chunked, descriptions in group_tool_events(events, input_limits, cwd_pattern, collapse, truncator, max_cmd_lines):
        if isinstance(event, Message):
            text = plain_message_text(event.text)
            # Plain-text separators replace the repeated label and its surrounding spacing.
            if merge_messages and previous_assistant_message and event.role == "assistant":
                parts[-1] = f"{parts[-1]}\n...\n{text}"
            else:
                parts.append(f"{message_label(event, time_mode, uppercase=True, assistant_label=assistant_label)}\n{text}")
            previous_assistant_message = event.role == "assistant"
        elif isinstance(event, QuestionAnswers):
            parts.append(render_question_answers(event, verbose_qa, False, time_mode, assistant_label))
            previous_assistant_message = False
        elif isinstance(event, CompactionMarker):
            parts.append(timed_label("CONVERSATION COMPACTED", event.timestamp, time_mode))
            previous_assistant_message = False
        elif isinstance(event, CompactionSummary):
            parts.append(f"{timed_label('COMPACTION SUMMARY', event.timestamp, time_mode)}\n{plain_message_text(event.text)}")
            previous_assistant_message = False
        else:
            previous_assistant_message = False
            parts.append(tool_text(event, input_limits, cwd_pattern, count, chunked, descriptions, truncator, max_cmd_lines, output_limits, show_index))
    return "\n\n".join(parts) + "\n"


def default_output_path(input_path: Path, text_mode: bool) -> Path:
    """Return the default sibling path for the selected output format."""
    suffix = ".txt" if text_mode else ".md"
    return input_path.with_name(f"{input_path.stem}-transcript{suffix}")


def output_path_for_input(input_path: Path, input_root: Path | None, output_directory: Path | None, text_mode: bool, title: str | None = None, title_date: str | None = None) -> Path:
    """Map an input transcript to its default or mirrored output path."""
    if output_directory is None:
        return title_output_path(input_path, title, text_mode, title_date) if title is not None else default_output_path(input_path, text_mode)
    if input_root is None:
        return output_directory
    relative_path = input_path.relative_to(input_root)
    filename = title_output_path(input_path, title, text_mode, title_date).name if title is not None else default_output_path(input_path, text_mode).name
    return (output_directory / relative_path).with_name(filename)


def confirm_overwrite(path: Path) -> bool:
    """Ask whether an existing output path should be overwritten."""
    if not sys.stdin.isatty():
        return False
    print(f'File "{path}" already exists. Overwrite? [y/N] ', end="", file=sys.stderr, flush=True)
    try:
        response = sys.stdin.readline()
    except OSError:
        return False
    return response.strip().casefold() in {"y", "yes"}


def resolve_output_path(path: Path, overwrite: bool, allow_prompt: bool = True) -> Path:
    """Return an output path after applying overwrite or collision handling."""
    if overwrite or not path.exists() or (allow_prompt and confirm_overwrite(path)):
        return path
    index = 2
    while True:
        candidate = path.with_name(f"{path.stem}_{index}{path.suffix}")
        if not candidate.exists():
            return candidate
        index += 1


def export_directory_path(file_path: Path) -> Path:
    """Return the tool export folder for a transcript file path, e.g. x.md to x_md."""
    return file_path.with_name(f"{file_path.stem}_{file_path.suffix[1:]}") if file_path.suffix else file_path


def resolve_export_directory(path: Path, overwrite: bool) -> Path:
    """Return the path itself when it is missing or an empty directory, otherwise the next free numbered name."""
    if not path.exists() or (path.is_dir() and not any(path.iterdir())):
        return path
    # Insert the number before a _md or _txt suffix to mirror x_2.md file collisions.
    match = re.fullmatch(r"(.*)(_md|_txt)", path.name)
    stem, suffix = (match[1], match[2]) if match else (path.name, "")
    index = 2
    while True:
        candidate = path.with_name(f"{stem}_{index}{suffix}")
        if not candidate.exists() or (candidate.is_dir() and not any(candidate.iterdir())):
            break
        index += 1
    if overwrite:
        print(f"session-export.py: {path} is not empty, ignoring --overwrite and writing to {candidate}", file=sys.stderr)
    return candidate


def tool_call_text(tool: ToolUse, cwd_pattern: re.Pattern[str] | None) -> str:
    """Return the untruncated exported call: the command for shell tools, otherwise compact JSON input."""
    command = input_field(tool, "command")
    if tool.name.casefold() in SHELL_TOOLS and command:
        return strip_cwd_paths(command, cwd_pattern)
    if isinstance(tool.input, str) and tool.raw_input:
        return strip_cwd_paths(tool.input, cwd_pattern)
    return strip_cwd_paths(compact_json(tool.input), cwd_pattern)


def tool_file_stem(name: str) -> str:
    """Normalize a tool name for use in export filenames."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name.casefold().replace(" ", "-"))


def write_tool_export(directory: Path, tools: list[ToolUse], cwd_pattern: re.Pattern[str] | None, count_tokens: bool) -> int:
    """Write one call file and one optional result file per tool, plus tools.tsv with one row per tool index."""
    rows = ["TOOL\tCALL_FILE\tCALL_TOKENS\tCALL_LINES\tRESULT_FILE\tRESULT_TOKENS\tRESULT_LINES"]
    for tool in tools:
        stem = f"{tool.index}-{tool_file_stem(tool.name)}"
        cells = [tool.name]
        for kind, text in (("call", tool_call_text(tool, cwd_pattern)), ("result", tool.result)):
            if text is None:
                cells.extend(("", "", ""))
                continue
            filename = f"{stem}-{kind}.txt"
            (directory / filename).write_text(text, encoding="utf-8", newline="\n")
            token_count = tokenizer_token_count(text) if count_tokens else None
            cells.extend((filename, "" if token_count is None else str(token_count), str(len(text.splitlines()))))
        rows.append("\t".join(cells))
    (directory / "tools.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8", newline="\n")
    return len(tools)


def tokenizer_token_count(text: str) -> int | None:
    """Count literal text tokens using the shared o200k_base encoding."""
    try:
        return len(tokenizer_encoding().encode_ordinary(text))
    except (TranscriptError, UnicodeError, ValueError) as error:
        print(f"session-export.py: token count failed: {error}", file=sys.stderr)
        return None


def format_token_count(count: int) -> str:
    """Format a token count for display."""
    return f"{count / 1000:.1f}k" if count >= 10000 else str(count)


# Codex rollout adapter. Keep the existing Claude parser and shared renderer separate.
def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()


def is_codex(records: list[dict[str, Any]], path: Path) -> bool:
    return any(r.get("type") in {"session_meta", "response_item", "turn_context", "event_msg", "compacted"} and isinstance(r.get("payload"), dict) for r in records[:100]) or path.name.startswith("rollout-")


def codex_metadata(records: list[dict[str, Any]]) -> dict[str, Any]:
    return next((r["payload"] for r in records if r.get("type") == "session_meta" and isinstance(r.get("payload"), dict)), {})


def codex_title(records: list[dict[str, Any]], path: Path) -> str:
    meta = codex_metadata(records)
    thread_id = meta.get("id")
    for key in ("thread_name", "title", "name"):
        if isinstance(meta.get(key), str) and meta[key].strip():
            return meta[key]
    if thread_id:
        # Index is append-only; the latest matching name wins.
        title = None
        try:
            with (codex_home() / "session_index.jsonl").open(encoding="utf-8-sig") as stream:
                for line in stream:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict) and entry.get("id") == thread_id and isinstance(entry.get("thread_name"), str) and entry["thread_name"].strip():
                        title = entry["thread_name"]
        except OSError:
            pass
        if title:
            return title
    return f"Codex Transcript - {thread_id or path.stem}"


def codex_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return json.dumps(content, ensure_ascii=False) if content is not None else ""
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict):
            if isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif str(block.get("type", "")).casefold() in {"input_image", "image", "output_image", "local_image", "localimage"}:
                parts.append("[Image omitted]")
            elif block.get("type") in {"encrypted_content", "input_audio", "output_audio", "audio"}:
                parts.append("[Non-text content omitted]")
            elif block.get("type") in {"input_file", "file"}:
                parts.append(f"[File: {block.get('filename', 'attachment')}]")
            else:
                parts.append(json.dumps(block, ensure_ascii=False))
    return "\n\n".join(parts)


def decoded_json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            pass
    return value


def codex_injected(text: str) -> str | None:
    start = text.lstrip()
    if start.startswith(("<skill>", "<skill_content>")):
        return "skill"
    if start.startswith(("# AGENTS.md instructions for", "<environment_context>", "<permissions instructions>", "<collaboration_mode>")):
        return "system"
    return None


def codex_history_item(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    # Recent rollouts wrap ResponseItem in an envelope with annotations.
    for key in ("item", "response_item"):
        if isinstance(entry.get(key), dict):
            return entry[key]
    return entry


def codex_completed_items(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize paginated TurnItems; raw replay calls take precedence over mirrors."""
    records = [dict(r, payload=codex_history_item(r["payload"])) if r.get("type") == "response_item" and isinstance(r.get("payload"), dict) and any(isinstance(r["payload"].get(k), dict) for k in ("item", "response_item")) else r for r in records]
    raw_calls = set()
    raw_compaction = any(r.get("type") == "compacted" for r in records)
    for r in records:
        p = r.get("payload")
        if r.get("type") == "response_item" and isinstance(p, dict) and p.get("type") in {"function_call", "custom_tool_call", "local_shell_call", "web_search_call", "image_generation_call", "mcp_call", "computer_call", "tool_search_call"}:
            raw_calls.update(x for x in (p.get("id"), p.get("call_id")) if isinstance(x, str))
    out = []
    for r in records:
        p = r.get("payload")
        if r.get("type") != "event_msg" or not isinstance(p, dict) or p.get("type") != "item_completed" or not isinstance(p.get("item"), dict):
            out.append(r)
            continue
        item = p["item"]
        kind = re.sub(r"[^a-z]", "", str(item.get("type", "")).casefold())
        def emit(typ: str, payload: dict[str, Any]) -> None:
            out.append({"type": typ, "timestamp": r.get("timestamp"), "payload": payload})
        if kind in {"usermessage", "agentmessage", "assistantmessage"}:
            role = "user" if kind == "usermessage" else "assistant"
            emit("event_msg", {"type": "user_message" if role == "user" else "agent_message", "message": codex_text(item.get("content", item.get("text", "")))})
            continue
        if kind == "plan":
            emit("event_msg", {"type": "agent_message", "message": item.get("text", "")})
            continue
        if kind == "contextcompaction":
            if not raw_compaction:
                emit("compacted", {"message": ""})
            continue
        if kind in {"reasoning", "hookprompt", "functioncalloutput"}:
            continue
        call_id = item.get("id")
        if not isinstance(call_id, str) or call_id in raw_calls:
            continue
        if kind == "commandexecution":
            name = "exec_command"
            inp = {"command": item.get("command"), "workdir": item.get("cwd")}
            value = item.get("aggregated_output", item.get("aggregatedOutput"))
        elif kind == "mcptoolcall":
            name = f"mcp__{item.get('server', 'unknown')}__{item.get('tool', 'unknown')}"
            inp = item.get("arguments")
            value = item.get("result") or item.get("error")
        elif kind == "filechange":
            name = "apply_patch"
            inp = item.get("changes")
            value = "\n".join(str(item.get(k) or "") for k in ("stdout", "stderr")).strip() or None
        elif kind == "websearch":
            name, inp, value = "web_search_call", item.get("action", item.get("query")), item.get("results")
        elif kind in {"dynamictoolcall", "collabagenttoolcall", "imageview", "imagegeneration", "extension", "subagentactivity"}:
            name = str(item.get("tool", item.get("name", item.get("type", "tool"))))
            inp = item.get("arguments", {k: v for k, v in item.items() if k not in {"id", "type", "result", "status", "content_items", "contentItems"}})
            value = item.get("result", item.get("content_items", item.get("contentItems")))
        else:
            continue
        emit("response_item", {"type": "function_call", "name": name, "arguments": inp, "call_id": call_id})
        if value is not None:
            emit("response_item", {"type": "function_call_output", "output": value, "call_id": call_id,
                                   "is_error": item.get("status") in {"failed", "error"} or bool(item.get("exit_code", item.get("exitCode", 0))) or bool(item.get("error"))})
    return out


def codex_compaction_text(payload: dict[str, Any]) -> str:
    message = payload.get("message")
    if isinstance(message, str) and message.strip():
        return message
    return ""


def codex_collect(records: list[dict[str, Any]], cwd_pattern: re.Pattern[str] | None, args: argparse.Namespace, output_tools: set[str] | None) -> list[Event]:
    """Use replay items as canonical messages/calls; event messages only fill gaps."""
    records = codex_completed_items(records)
    checkpoints = [i for i, r in enumerate(records) if r.get("type") == "compacted" and isinstance(r.get("payload"), dict)]
    applied = None
    if args.apply_compactions_after is not None and len(checkpoints) > args.apply_compactions_after:
        applied = checkpoints[-args.apply_compactions_after - 1]
        payload = records[applied]["payload"]
        history = payload.get("replacement_history")
        summary = codex_compaction_text(payload)
        # Never discard recoverable plaintext for an opaque checkpoint.
        if not summary:
            print("session-export.py: compaction has no readable summary; preserving available earlier history", file=sys.stderr)
            applied = None
        elif isinstance(history, list):
            prefix = []
            for entry in history:
                item = codex_history_item(entry)
                if item is not None and item.get("type") not in {"compaction", "context_compaction", "reasoning"}:
                    if summary and item.get("type") == "message" and summary in codex_text(item.get("content")):
                        continue
                    prefix.append({"type": "response_item", "payload": item})
            records = prefix + [dict(records[applied], _expanded=True)] + records[applied + 1:]
        else:
            # Legacy plaintext summary: keep earlier user prompts, as legacy compaction does.
            prefix = [r for r in records[:applied] if r.get("type") == "response_item" and isinstance(r.get("payload"), dict) and r["payload"].get("type") == "message" and r["payload"].get("role") == "user"]
            records = prefix + [dict(records[applied], _expanded=True)] + records[applied + 1:]
    # If the original rollout was pruned, the first available checkpoint may
    # be the only source of older readable prompts. Recover them rather than
    # returning an apparently complete but empty prefix.
    if applied is None:
        prefix_available = False
        recovered = []
        for record in records:
            payload = record.get("payload")
            if not isinstance(payload, dict):
                recovered.append(record)
                continue
            if record.get("type") == "compacted" and not prefix_available:
                history = payload.get("replacement_history")
                if isinstance(history, list):
                    summary = codex_compaction_text(payload)
                    for entry in history:
                        item = codex_history_item(entry)
                        if item is not None and item.get("type") not in {"compaction", "context_compaction", "reasoning"}:
                            if summary and item.get("type") == "message" and summary in codex_text(item.get("content")):
                                continue
                            recovered.append({"type": "response_item", "payload": item})
                    record = dict(record, _expanded=True)
                    print("session-export.py: earlier rollout history unavailable; using readable checkpoint contents", file=sys.stderr)
                prefix_available = True
            elif record.get("type") == "response_item" and payload.get("type") == "message" and payload.get("role") in {"user", "assistant"} and not codex_injected(codex_text(payload.get("content"))):
                prefix_available = True
            elif record.get("type") == "event_msg" and payload.get("type") in {"user_message", "agent_message"}:
                prefix_available = True
            recovered.append(record)
        records = recovered
    # Match event-message mirrors by role/text within a turn (not globally).
    canonical: Counter[tuple[int, str, str]] = Counter()
    turn = 0
    indexed = []
    for record in records:
        p = record.get("payload")
        if not isinstance(p, dict):
            continue
        typ, kind = record.get("type"), p.get("type")
        if typ == "event_msg" and kind in {"task_started", "turn_started"}:
            turn += 1
        indexed.append((turn, record, p))
        if typ == "response_item" and kind == "message" and p.get("role") in {"user", "assistant"}:
            text = codex_text(p.get("content"))
            canonical[(turn, p["role"], text.strip())] += 1
            # Event mirrors of multimodal messages only contain their text.
            content = p.get("content")
            if isinstance(content, list):
                plain = "\n\n".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
                if plain.strip() != text.strip():
                    canonical[(turn, p["role"], plain.strip())] += 1
    events: list[Event] = []
    calls: dict[str, ToolUse] = {}
    questions: dict[str, tuple[QuestionAnswers, list[dict[str, Any]]]] = {}
    tool_index = 0
    def add_message(role: str, text: str, stamp: datetime | None) -> None:
        injected = codex_injected(text)
        if injected == "skill" and not args.include_skills or injected == "system" and not args.keep_system_reminders:
            return
        cleaned = export_message_text(text, cwd_pattern, args.keep_system_reminders, role == "user", args.keep_compact_summaries)
        if cleaned is not None:
            events.append(Message(role, cleaned, stamp))
    for turn, record, p in indexed:
        typ, kind = record.get("type"), p.get("type")
        stamp = parse_timestamp(record.get("timestamp"))
        if typ == "compacted":
            summary = codex_compaction_text(p)
            if summary and (args.keep_compact_summaries or record.get("_expanded")):
                events.append(CompactionSummary(strip_cwd_paths(summary, cwd_pattern), stamp))
            else:
                events.append(CompactionMarker(stamp))
            continue
        if typ == "event_msg":
            if kind in {"user_message", "agent_message"}:
                role = "user" if kind == "user_message" else "assistant"
                text = p.get("message")
                if isinstance(text, str):
                    key = (turn, role, text.strip())
                    if canonical[key]:
                        canonical[key] -= 1
                    else:
                        add_message(role, text, stamp)
            continue
        if typ != "response_item":
            continue
        if kind == "message":
            role = p.get("role")
            if role in {"user", "assistant"}:
                add_message(role, codex_text(p.get("content")), stamp)
            elif role in {"developer", "system"} and args.keep_system_reminders:
                add_message("assistant", codex_text(p.get("content")), stamp)
            continue
        if kind in {"function_call", "custom_tool_call", "local_shell_call", "web_search_call", "image_generation_call", "computer_call", "mcp_call", "tool_search_call"}:
            name = p.get("name") or kind
            if not isinstance(name, str):
                name = kind
            call_id = p.get("call_id") or p.get("id")
            if isinstance(call_id, str) and (call_id in calls or call_id in questions):
                continue
            if args.no_tools and name != "request_user_input":
                continue
            if kind == "function_call":
                inp = decoded_json(p.get("arguments"))
            elif kind == "custom_tool_call":
                inp = p.get("input")
            else:
                inp = p.get("action", p.get("arguments", {k: v for k, v in p.items() if k not in {"type", "id", "call_id", "status"}}))
            if name.casefold() in SHELL_TOOLS and isinstance(inp, dict):
                inp = dict(inp)
                command = inp.get("cmd", inp.get("command"))
                if isinstance(command, list):
                    if len(command) == 3 and str(command[1]) in {"-lc", "-c", "-Command", "-command"}:
                        command = str(command[2])
                    else:
                        command = shlex.join(str(x) for x in command)
                if isinstance(command, str):
                    inp["command"] = command

            if name == "request_user_input" and isinstance(inp, dict) and isinstance(inp.get("questions"), list):
                qs = [q for q in inp["questions"] if isinstance(q, dict) and isinstance(q.get("question"), str)]
                if qs:
                    qa = QuestionAnswers([QuestionAnswer(q["question"], options=q.get("options") or []) for q in qs], stamp)
                    events.append(qa)
                    if isinstance(call_id, str):
                        questions[call_id] = (qa, qs)
                    continue
            tool_index += 1
            tool = ToolUse(name, inp, index=tool_index, raw_input=isinstance(inp, str))
            events.append(tool)
            if isinstance(call_id, str):
                calls[call_id] = tool
            continue
        if kind in {"function_call_output", "custom_tool_call_output", "local_shell_call_output", "mcp_call_output", "tool_search_output", "computer_call_output"}:
            call_id = p.get("call_id") or p.get("id")
            if not isinstance(call_id, str):
                continue
            value = p.get("output", p.get("content", p.get("result")))
            if call_id in questions:
                qa, qs = questions[call_id]
                obj = decoded_json(value)
                if isinstance(obj, list):
                    obj = decoded_json(codex_text(obj))
                answers = obj.get("answers", {}) if isinstance(obj, dict) else {}
                for entry, q in zip(qa.questions, qs):
                    answer = answers.get(q.get("id"), answers.get(q["question"])) if isinstance(answers, dict) else None
                    entry.answer = answer.get("answers", answer) if isinstance(answer, dict) else answer
                continue
            tool = calls.get(call_id)
            if tool is None:
                continue
            if args.export_tools or output_tools is not None and (tool.name.casefold() in output_tools or "*" in output_tools or tool.name.casefold() in SHELL_TOOLS - {"powershell"} and "bash" in output_tools):
                result = codex_text(value)
                if not args.keep_system_reminders:
                    result = SYSTEM_REMINDER_PATTERN.sub("", result)
                result = strip_cwd_paths(result, cwd_pattern)
                if args.export_tools:
                    tool.result = result if tool.result is None else tool.result + "\n\n" + result
                if output_tools is not None and (tool.name.casefold() in output_tools or "*" in output_tools or tool.name.casefold() in SHELL_TOOLS - {"powershell"} and "bash" in output_tools):
                    tool.output = "\n\n".join(filter(None, (tool.output, result)))
                    tool.output_is_error |= p.get("is_error") is True or isinstance(value, dict) and (value.get("is_error") is True or value.get("isError") is True or value.get("success") is False) or p.get("status") in {"failed", "error"} or bool(re.search(r"(?im)^(?:process exited with code|exit code)\s*[: ]\s*[1-9]\d*", result))
    return events


def select_session(args: argparse.Namespace) -> Path:
    roots = [codex_home() / "sessions", codex_home() / "archived_sessions"]
    claude_root = Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))) / "projects"
    roots.append(claude_root)
    session_id = args.session_id or (os.environ.get("CODEX_THREAD_ID") if args.current else None) or (os.environ.get("CLAUDE_SESSION_ID") if args.current else None)
    if session_id:
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", session_id):
            raise TranscriptError("invalid session ID")
        matches = [p for root in roots if root.is_dir() for p in root.rglob(f"*{session_id}.jsonl")]
        if len(matches) != 1:
            raise TranscriptError(f"session ID matched {len(matches)} files; use an explicit transcript path")
        return matches[0]
    if args.current:
        raise TranscriptError("no current session ID in environment; use --hook, --session-id or an explicit path (or --latest for most recent project session)")
    # Latest is intentionally scoped to the current project, never a global guess.
    paths = [p for root in roots[:2] if root.is_dir() for p in discover_claude_files(root, "*.jsonl")]
    for path in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            with path.open(encoding="utf-8-sig") as stream:
                meta = json.loads(stream.readline()).get("payload", {})
            if isinstance(meta.get("source"), dict) and "subagent" in meta["source"]:
                continue
            if isinstance(meta.get("cwd"), str) and Path(meta["cwd"]).resolve() == Path.cwd().resolve():
                return path
        except (OSError, ValueError, AttributeError):
            continue
    raise TranscriptError("no Codex session for the current working directory")


def build_parser() -> argparse.ArgumentParser:
    """Create the command-line parser."""
    parser = argparse.ArgumentParser(description="Export Codex or Claude Code JSONL transcripts as Markdown or plain text.",
                                     epilog="Tokenization uses tiktoken (o200k_base). Install with: py -m pip install tiktoken")
    parser.add_argument("input", type=Path, nargs="?", help="JSONL transcript, directory, or filename filter")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--hook", action="store_true", help="Read PreCompact hook payload from stdin; save a unique snapshot")
    source.add_argument("--current", action="store_true", help="Select exact session from CODEX_THREAD_ID or CLAUDE_SESSION_ID")
    source.add_argument("--session-id", help="Find a transcript by exact session ID")
    source.add_argument("--latest", action="store_true", help="Select most recently modified Codex session for current directory")
    parser.add_argument("--hook-output-dir", type=Path, help="Snapshot directory (default: sibling transcript-exports directory)")
    parser.add_argument("--hook-stop-after-export", action="store_true", help="Ask the hook host to stop before compaction after a successful export")
    parser.add_argument("--hook-block-on-error", action="store_true", help="Ask the hook host to stop before compaction if export fails")
    parser.add_argument("--format", choices=("auto", "codex", "claude"), default="auto", help="Transcript format override")
    parser.add_argument("--contain", metavar="STRING", help="Only export when raw input contains STRING; supports case-insensitive * and ? wildcards")
    parser.add_argument("--not-contain", metavar="STRING", help="Skip input when raw input contains STRING; supports case-insensitive * and ? wildcards")
    parser.add_argument("--contain-out", metavar="STRING", help="Only save output when the final exported text contains STRING; supports case-insensitive * and ? wildcards")
    parser.add_argument("--cc", dest="contain", action=CombinedFilterAction, metavar="STRING", help="Set both --contain and --contain-out to STRING")
    parser.add_argument("--most", metavar="STRING", help="Rank matching inputs by occurrences of STRING; supports case-insensitive * and ? wildcards")
    parser.add_argument("--most-out", metavar="STRING", help="Rank matching transcript outputs by occurrences of STRING; supports case-insensitive * and ? wildcards")
    parser.add_argument("--mm", dest="most", action=CombinedFilterAction, metavar="STRING", help="Set both --most and --most-out to STRING")
    parser.add_argument("--most-n", type=positive_int, metavar="N", help="Maximum number of ranked transcripts to export (default: 1)")
    parser.add_argument("--from-cwd", metavar="STRING", help="Only export when the first transcript cwd matches STRING; supports case-insensitive * and ? wildcards")
    age_group = parser.add_mutually_exclusive_group()
    age_group.add_argument("-dm", "--max-days", type=non_negative_finite_float, metavar="DAYS", help="Maximum source file age in days; accepts fractions (1 day = 24 hours)")
    age_group.add_argument("-dh", "--max-hours", type=non_negative_finite_float, metavar="HOURS", help="Maximum source file age in hours; accepts fractions (1 hour = 60 minutes)")
    parser.add_argument("-o", "--output", type=Path, help="Output file, or output directory for directory or filter input or --export-tools")
    parser.add_argument("-y", "--overwrite", action="store_true", help="Overwrite an existing output file without prompting")
    parser.add_argument("--title", help="Transcript title; disables automatic thread title detection")
    parser.add_argument("--no-title-filename", action="store_true", help="Use the source filename stem instead of the transcript title for the default output filename")
    parser.add_argument("--text", action="store_true", help="Write minimally formatted plain text to a .txt output")
    parser.add_argument("--ts", action="store_true", help="Show message times in headings using local time unless --time specifies otherwise")
    parser.add_argument("--time", choices=("none", "local", "source", "utc"), default="none", help="Message time display: none (default), local, source, or utc; any value except none enables timestamps")
    char_group = parser.add_mutually_exclusive_group()
    char_group.add_argument("--max-chars", type=preview_limits, metavar="IN,OUT", help="Maximum input and output preview characters; 0 disables that preview (default without --max-tokens: 200,0)")
    char_group.add_argument("--max-cmd-chars", type=non_negative_int, metavar="N", help="Limit tool input previews to N characters and disable outputs (default without --max-tokens: 200)")
    parser.add_argument("--max-tokens", type=preview_limits, metavar="IN,OUT",
                        help="Exact o200k_base input/output token limits; 0 disables that preview; combines with explicit character limits, otherwise no character cap")
    parser.add_argument("--max-cmd-lines", type=non_negative_int, default=20, help="Maximum visible lines in multiline Bash and PowerShell excerpts (default: 20)")
    parser.add_argument("--output-tools", type=output_tool_names, default={name.casefold() for name in DEFAULT_OUTPUT_TOOLS}, metavar="NAME,...",
                        help=f"Replace the case-insensitive output tool whitelist; requires an enabled output preview budget (default: {','.join(DEFAULT_OUTPUT_TOOLS)})")
    parser.add_argument("--cwd", type=Path, help="Root directory to strip from exported paths; disables automatic cwd search")
    parser.add_argument("--no-cwd-strip", action="store_true", help="Do not strip cwd prefixes; takes precedence over --cwd")
    parser.add_argument("--no-tools", action="store_true", help="Omit all tool entries from the exported transcript; ignored with --tool-index or --export-tools")
    parser.add_argument("--tool-index", action="store_true", help="Number tool headings from 1 in call order; disables duplicate collapsing")
    parser.add_argument("--export-tools", action="store_true",
                        help="Write the transcript, <n>-<tool>-call.txt and <n>-<tool>-result.txt files, and tools.tsv into an empty output folder (default: <transcript>_md); implies --tool-index, and --max-tokens 0,0 unless preview limits are given")
    parser.add_argument("--include-skills", action="store_true", help="Include skill descriptions injected into the transcript")
    parser.add_argument("--verbose-qa", action="store_true", help="Include descriptions for the choices shown in AskUserQuestion sections")
    parser.add_argument("--keep-system-reminders", action="store_true", help="Keep system-reminder blocks in exported messages")
    parser.add_argument("--keep-compact-summaries", action="store_true", help="Keep compaction summaries and /compact output instead of a compaction marker")
    parser.add_argument("--apply-compactions-after", type=non_negative_int, metavar="N",
                        help="Keep the N most recent compactions as markers and apply the next older one: show its summary and omit earlier messages except those it preserved")
    parser.add_argument("--no-message-merge", action="store_true", help="Keep consecutive assistant messages as separate entries")
    parser.add_argument("--no-dupe-collapse", action="store_true", help="Render every tool entry instead of collapsing adjacent duplicates; automatic when output previews are enabled")
    parser.add_argument("-nt", "--no-tokenizer", "--no-ttok", action="store_true", help="Disable tokenizer usage across the script, taking precedence over specific tokenizer toggles")
    parser.add_argument("--no-token-count", action="store_true", help="Do not count the final exported output with tiktoken; does not disable --max-tokens")
    parser.add_argument("--no-token-trunc", "--no-ttok-trunc", action="store_true", help="Do not use token boundaries for character-limited truncation")
    parser.add_argument("--token-trunc-overshoot-chars", "--ttok-trunc-overshoot-chars", type=non_negative_int, default=32,
                        help="Maximum character overshoot at a token boundary; ignored with --max-tokens (default: 32)")
    return parser


def prepare_transcript(input_path: Path, args: argparse.Namespace, raw_text: str | None = None, records: list[dict[str, Any]] | None = None) -> PreparedTranscript:
    """Render a transcript and retain its output metadata."""
    records = parse_jsonl(input_path, raw_text, args.hook) if records is None else records
    codex = args.format == "codex" or args.format == "auto" and is_codex(records, input_path)
    title = args.title if args.title is not None else codex_title(records, input_path) if codex else transcript_title(records, input_path, None)
    cwd_pattern = choose_cwd_pattern(records, args.cwd, args.no_cwd_strip)
    input_limits, output_limits = resolve_preview_limits(args)
    output_tools = args.output_tools if output_limits.enabled and not args.no_tools else None
    # Title, cwd, and date detection use the full transcript.
    if codex:
        events = codex_collect(records, cwd_pattern, args, output_tools)
    else:
        visible_records, expanded_summary_uuids = apply_compactions(records, args.apply_compactions_after)
        events = collect_events(visible_records, cwd_pattern, args.keep_system_reminders, args.keep_compact_summaries, args.include_skills, output_tools, args.export_tools, expanded_summary_uuids)
    if args.no_tools:
        # Omit complete tool entries before truncation and rendering.
        events = [event for event in events if not isinstance(event, ToolUse)]
    collapse_dupes = not args.no_dupe_collapse
    truncator = TokenTruncator(args.token_trunc_overshoot_chars, not (args.no_tokenizer or args.no_token_trunc))
    time_mode = "local" if args.ts and args.time == "none" else args.time
    title_date = transcript_date(records, time_mode)
    display_title = f"{title} ({title_date})" if title_date else title
    renderer = render_text if args.text else render_markdown
    content = renderer(display_title, events, input_limits, cwd_pattern, collapse_dupes, truncator, merge_messages=not args.no_message_merge, time_mode=time_mode,
                       max_cmd_lines=args.max_cmd_lines, verbose_qa=args.verbose_qa, output_limits=output_limits, show_index=args.tool_index, assistant_label="Codex" if codex else "Claude")
    tools = [event for event in events if isinstance(event, ToolUse)] if args.export_tools else []
    return content, title, title_date, truncator, tools, cwd_pattern


def export_transcript(input_path: Path, args: argparse.Namespace, input_root: Path | None, output_directory: Path | None, directory_input: bool, raw_text: str | None = None,
                      records: list[dict[str, Any]] | None = None, prepared: PreparedTranscript | None = None) -> None:
    """Convert and save one supported JSONL transcript."""
    content, title, title_date, truncator, tools, cwd_pattern = prepare_transcript(input_path, args, raw_text, records) if prepared is None else prepared
    if args.contain_out is not None and not content_matches(content, args.contain_out):
        if not directory_input:
            print(f"session-export.py: skipped {input_path}: --contain-out did not match", file=sys.stderr)
        return
    explicit_output = not directory_input and args.output is not None
    default_path = output_path_for_input(input_path, input_root, output_directory, args.text, None if args.no_title_filename else title, title_date)
    export_directory: Path | None = None
    if args.export_tools:
        # The folder is named after the default transcript file, which keeps its name inside the folder.
        export_directory = resolve_export_directory(args.output if explicit_output else export_directory_path(default_path), args.overwrite)
        output_path = export_directory / default_path.name
    else:
        output_path = args.output if explicit_output else default_path
    if input_path.resolve() == output_path.resolve():
        raise TranscriptError("output path must not overwrite the input JSONL")
    if export_directory is not None:
        export_directory.mkdir(parents=True, exist_ok=True)
    else:
        output_path = resolve_output_path(output_path, args.overwrite, allow_prompt=not directory_input)
        if output_directory is not None:
            output_path.parent.mkdir(parents=True, exist_ok=True)
    if directory_input:
        print(f"Source: {input_path.resolve()}")
    atomic_write(output_path, content)
    tool_count = write_tool_export(export_directory, tools, cwd_pattern, not args.no_tokenizer) if export_directory is not None else None
    token_count = None if args.no_tokenizer or args.no_token_count else tokenizer_token_count(content)
    print(output_path)
    if tool_count is not None:
        print(f"Exported {tool_count} tool calls")
    if truncator.used:
        print(f"Used tiktoken (o200k_base) for truncation decisions, took {round(truncator.elapsed_ms)} ms total")
    if token_count is not None:
        print(f"Token Count: {format_token_count(token_count)}")


def export_ranked_transcripts(input_paths: list[Path], args: argparse.Namespace, input_root: Path | None, output_directory: Path | None, directory_input: bool) -> bool:
    """Filter and rank candidates before writing the selected transcripts."""
    candidates: list[tuple[int, int, Path, str | None, list[dict[str, Any]] | None, PreparedTranscript | None]] = []
    failed = False
    for input_path in input_paths:
        try:
            raw_text = read_input_text(input_path)
            filter_reason = content_filter_reason(raw_text, args.contain, args.not_contain)
            if filter_reason is None:
                for option, pattern in (("--most", args.most),):
                    if pattern is not None and not content_matches(raw_text, pattern):
                        filter_reason = f"{option} did not match raw input"
                        break
            records = parse_jsonl(input_path, raw_text, args.hook) if filter_reason is None and args.from_cwd is not None else None
            if filter_reason is None and records is not None:
                filter_reason = cwd_filter_reason(records, args.from_cwd)
            prepared = None
            if filter_reason is None and (args.most_out is not None or args.contain_out is not None):
                prepared = prepare_transcript(input_path, args, raw_text, records)
                if args.contain_out is not None and not content_matches(prepared[0], args.contain_out):
                    filter_reason = "--contain-out did not match"
                elif args.most_out is not None and not content_matches(prepared[0], args.most_out):
                    filter_reason = "--most-out did not match"
            if filter_reason is not None:
                if not directory_input:
                    print(f"session-export.py: skipped {input_path}: {filter_reason}", file=sys.stderr)
                continue
            input_count = content_match_count(raw_text, args.most) if args.most is not None else 0
            output_count = content_match_count(prepared[0], args.most_out) if args.most_out is not None and prepared is not None else 0
            if args.most is not None and input_count == 0 or args.most_out is not None and output_count == 0:
                continue
            candidates.append((output_count, input_count, input_path, raw_text, records, prepared))
            candidates.sort(key=lambda item: (-item[0], -item[1], str(item[2]).casefold(), str(item[2])))
            del candidates[args.most_n or 1:]
        except (OSError, TranscriptError, UnicodeError) as error:
            print(f"session-export.py: {input_path}: {error}", file=sys.stderr)
            failed = True
    candidates.sort(key=lambda item: (-item[0], -item[1], str(item[2]).casefold(), str(item[2])))
    for _, _, input_path, raw_text, records, prepared in candidates[:args.most_n or 1]:
        try:
            export_transcript(input_path, args, input_root, output_directory, directory_input, raw_text, records, prepared)
        except (OSError, TranscriptError, UnicodeError) as error:
            print(f"session-export.py: {input_path}: {error}", file=sys.stderr)
            failed = True
    return failed


def atomic_write(path: Path, content: str) -> None:
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, prefix=".export-", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(content)
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    """Run the transcript converter."""
    parser = build_parser()
    args = parser.parse_args(argv)
    selected = args.hook or args.current or args.session_id or args.latest
    if args.input is not None and selected:
        parser.error("explicit input cannot be combined with a session selection option")
    if (args.hook_output_dir is not None or args.hook_stop_after_export or args.hook_block_on_error) and not args.hook:
        parser.error("hook-specific options require --hook")
    if args.hook and (args.contain is not None or args.not_contain is not None or args.contain_out is not None or args.from_cwd is not None or args.most is not None or args.most_out is not None):
        parser.error("content, cwd and ranking filters cannot be used in hook mode (a skipped export must not be reported as a successful snapshot)")
    if args.hook:
        try:
            payload = json.load(sys.stdin)
            if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreCompact":
                raise TranscriptError("expected a PreCompact hook payload")
            transcript = payload.get("transcript_path")
            if not isinstance(transcript, str) or not transcript:
                raise TranscriptError("hook payload has no transcript_path")
            args.input = Path(transcript).expanduser()
            if not args.input.is_absolute() and isinstance(payload.get("cwd"), str):
                args.input = Path(payload["cwd"]) / args.input
            if not args.input.is_file():
                raise TranscriptError(f"transcript is not available: {args.input}")
            if args.output is None:
                folder = args.hook_output_dir or args.input.parent / "transcript-exports"
                folder = folder.expanduser()
                folder.mkdir(parents=True, exist_ok=True)
                now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
                name = f"{args.input.stem}-precompact-{now}"
                args.output = folder / (name if args.export_tools else name + (".txt" if args.text else ".md"))
            elif not args.export_tools:
                args.output.parent.mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError, TranscriptError) as error:
            print(f"session-export.py: {error}", file=sys.stderr)
            return 1
    elif selected:
        try:
            args.input = select_session(args)
        except (OSError, TranscriptError) as error:
            print(f"session-export.py: {error}", file=sys.stderr)
            return 1
    elif args.input is None:
        parser.error("provide input, --current, --session-id, --latest or --hook")
    if args.most_n is not None and args.most is None and args.most_out is None:
        parser.error("--most-n requires --most or --most-out")
    args.tool_index = args.tool_index or args.export_tools
    if args.tool_index and args.no_tools:
        print("session-export.py: --no-tools is ignored with --tool-index or --export-tools", file=sys.stderr)
        args.no_tools = False
    if args.max_tokens is not None:
        if args.no_tokenizer or args.no_token_trunc:
            parser.error("--max-tokens cannot be combined with --no-tokenizer/--no-ttok or --no-token-trunc/--no-ttok-trunc")
        try:
            tokenizer_encoding()
        except TranscriptError as error:
            parser.error(str(error))
    elif args.export_tools and args.max_chars is None and args.max_cmd_chars is None:
        # Exported files replace tool previews; 0,0 disables both previews without needing the tokenizer.
        args.max_tokens = (0, 0)
    try:
        input_root, input_paths, directory_input = resolve_input_files(args.input)
        input_paths = filter_source_files_by_age(input_paths, args, directory_input)
        if not input_paths:
            raise TranscriptError("no session JSONL files matched the input")
        output_directory = args.output if directory_input and args.output is not None else None
        if output_directory is not None:
            if output_directory.exists() and not output_directory.is_dir():
                raise TranscriptError(f"output directory is not a directory: {output_directory}")
            output_directory.mkdir(parents=True, exist_ok=True)
    except (OSError, TranscriptError) as error:
        print(f"session-export.py: {error}", file=sys.stderr)
        return 1
    if args.most is not None or args.most_out is not None:
        return 1 if export_ranked_transcripts(input_paths, args, input_root, output_directory if directory_input else None, directory_input) else 0
    failed = False
    for input_path in input_paths:
        try:
            has_content_filter = args.contain is not None or args.not_contain is not None
            has_cwd_filter = args.from_cwd is not None
            raw_text = read_input_text(input_path) if has_content_filter or has_cwd_filter else None
            filter_reason = content_filter_reason(raw_text, args.contain, args.not_contain) if has_content_filter else None
            records = parse_jsonl(input_path, raw_text, args.hook) if filter_reason is None and has_cwd_filter else None
            if filter_reason is None:
                filter_reason = cwd_filter_reason(records, args.from_cwd) if records is not None else None
            if filter_reason is not None:
                if not directory_input:
                    print(f"session-export.py: skipped {input_path}: {filter_reason}", file=sys.stderr)
                continue
            export_transcript(input_path, args, input_root, output_directory if directory_input else None, directory_input, raw_text, records)
        except (OSError, TranscriptError, UnicodeError) as error:
            print(f"session-export.py: {input_path}: {error}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    if "--hook" in sys.argv[1:]:
        from contextlib import redirect_stdout
        with redirect_stdout(sys.stderr):
            status = main()
        if status == 0:
            if "--hook-stop-after-export" in sys.argv[1:]:
                print(json.dumps({"continue": False, "stopReason": "Session transcript exported; compaction stopped by configuration."}))
            else:
                print('{"continue":true}')
        elif "--hook-block-on-error" in sys.argv[1:]:
            print(json.dumps({"continue": False, "stopReason": "Session transcript export failed; review hook diagnostics before compacting."}))
            status = 0
        raise SystemExit(status)
    raise SystemExit(main())
