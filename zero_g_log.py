"""失重日志 (ZeroGLog) — Export locally saved Antigravity conversations to Markdown."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
import ctypes
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
import time
from tkinter import BooleanVar, StringVar, TclError, Text, Tk, Toplevel, filedialog, messagebox, ttk
import traceback
from urllib.parse import unquote, urlsplit


APP_NAME = "失重日志"
APP_EN_NAME = "ZeroGLog"
APP_TITLE = "失重日志 · ZeroGLog"
DEFAULT_FOLDER = Path.home() / ".gemini"
SUMMARY_DB = "conversation_summaries.db"
NORMAL_LOG = "transcript.jsonl"
FULL_LOG = "transcript_full.jsonl"
USER_TYPES = {"USER_INPUT", "USER_MESSAGE"}
MODEL_TYPES = {"PLANNER_RESPONSE", "MODEL_RESPONSE", "ASSISTANT", "ASSISTANT_MESSAGE"}
SYSTEM_SOURCES = {"SYSTEM", "TOOL", "SUBAGENT"}
FENCE = "`"
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}

_SETTINGS_BLOCK_RE = re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.DOTALL)
_METADATA_BLOCK_RE = re.compile(r"<ADDITIONAL_METADATA>(.*?)</ADDITIONAL_METADATA>", re.DOTALL)
_LOCAL_TIME_LINE_RE = re.compile(r"^[ \t]*The current local time is:[^\r\n]*$", re.MULTILINE)
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\r?\n?(.*?)\r?\n?</USER_REQUEST>", re.DOTALL)


@dataclass(frozen=True)
class Session:
    key: str
    profile: str
    profile_root: Path
    normal: Path | None
    full: Path | None
    modified: float
    size_bytes: int
    title: str
    project: str
    workspace: str
    preview: str
    date_text: str
    searchable: str

    def log_paths(self) -> list[Path]:
        return [path for path in (self.full, self.normal) if path is not None]


def text_value(value: object) -> str:
    if isinstance(value, str):
        return value.strip("\n\r") if value.strip() else ""
    if isinstance(value, dict):
        return text_value(value.get("text")) or text_value(value.get("content"))
    if isinstance(value, list):
        return "\n".join(filter(None, map(text_value, value)))
    return ""


def event_text(event: dict) -> str:
    return (
        text_value(event.get("content"))
        or text_value(event.get("text"))
        or text_value(event.get("message"))
    )


def _strip_metadata_block(match: re.Match[str]) -> str:
    cleaned = _LOCAL_TIME_LINE_RE.sub("", match.group(1)).strip()
    return f"\n\n{cleaned}\n\n" if cleaned else ""


def clean_user_text(raw: str, *, preview_only: bool = False) -> str:
    if not raw:
        return ""
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = _SETTINGS_BLOCK_RE.sub("", text)
    if preview_only:
        text = _METADATA_BLOCK_RE.sub("", text)
    else:
        text = _METADATA_BLOCK_RE.sub(_strip_metadata_block, text)
    text = _USER_REQUEST_RE.sub(lambda match: match.group(1), text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip("\n\r") if text.strip() else ""


def role_of(event: dict) -> str:
    kind = str(event.get("type", "")).upper()
    source = str(event.get("source", "")).upper()
    if kind in USER_TYPES:
        return "" if source in SYSTEM_SOURCES else "user"
    if kind in MODEL_TYPES:
        return "assistant"
    if kind and kind not in {"MESSAGE", "TURN"}:
        return ""
    entry = event.get("message")
    nested_role = entry.get("role") if isinstance(entry, dict) else ""
    role = str(event.get("role") or nested_role or event.get("source", "")).lower()
    if role in {"user", "user_explicit"}:
        return "user"
    if role in {"assistant", "model"}:
        return "assistant"
    return ""


def format_event_time(event: dict) -> str:
    raw = event.get("created_at") or event.get("timestamp") or event.get("createdAt")
    if raw is None or isinstance(raw, bool):
        return ""
    if isinstance(raw, (int, float)):
        epoch = raw / 1000.0 if abs(raw) > 1e12 else float(raw)
        try:
            return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            return ""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ""
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return ""
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    return ""


def events_in(path: Path):
    with path.open(encoding="utf-8-sig", errors="replace") as transcript:
        for line in transcript:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except ValueError:
                yield None
                continue
            yield event if isinstance(event, dict) else None


def one_line(value: str, limit: int) -> str:
    value = " ".join(value.split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def first_prompt(paths) -> str:
    for path in paths:
        try:
            for event in events_in(path):
                if event and role_of(event) == "user":
                    prompt = clean_user_text(event_text(event), preview_only=True)
                    if prompt:
                        return one_line(prompt, 180)
        except OSError:
            continue
    return ""


def query_summaries(path: Path, mode: str = "ro", immutable: bool = False) -> dict[str, dict]:
    uri = path.as_uri() + f"?mode={mode}" + ("&immutable=1" if immutable else "")
    with closing(sqlite3.connect(uri, uri=True, timeout=0.4)) as database:
        database.row_factory = sqlite3.Row
        available = {row["name"] for row in database.execute("PRAGMA table_info(conversation_summaries)")}
        if "conversation_id" not in available:
            return {}
        columns = ["conversation_id"]
        columns.extend(field for field in ("title", "preview", "workspace_uris") if field in available)
        return {
            str(row["conversation_id"]): dict(row)
            for row in database.execute(f"SELECT {', '.join(columns)} FROM conversation_summaries")
        }


def database_signature(path: Path, wal: Path) -> list[tuple[Path, int, int]]:
    files = [path] + ([wal] if wal.is_file() else [])
    items = []
    for item in files:
        info = item.stat()
        items.append((item, info.st_size, info.st_mtime_ns))
    return items


def read_summaries(profile: Path) -> tuple[dict[str, dict], bool]:
    path = profile / SUMMARY_DB
    if not path.is_file():
        return {}, False
    try:
        return query_summaries(path), False
    except (OSError, sqlite3.Error):
        pass

    # Some running profiles prevent read-only SQLite from opening their WAL.
    # A temporary copy allows SQLite to rebuild its index away from the profile.
    wal = path.with_name(path.name + "-wal")
    try:
        with TemporaryDirectory(prefix="zeroglog-") as folder:
            snapshot = Path(folder) / path.name
            before = database_signature(path, wal)
            for item, _, _ in before:
                shutil.copyfile(item, snapshot.with_name(item.name))
            if before == database_signature(path, wal):
                # Use a writable connection only to the copy so WAL recovery can run.
                return query_summaries(snapshot, mode="rw"), False
    except (OSError, sqlite3.Error):
        pass
    try:
        return query_summaries(path, immutable=True), True
    except (OSError, sqlite3.Error):
        return {}, True


def workspace_paths(raw: object) -> list[str]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            pass
    values = raw if isinstance(raw, list) else [raw]
    paths: list[str] = []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        if value.lower().startswith("file:"):
            try:
                uri = urlsplit(value)
                path = unquote(uri.path)
                if uri.netloc and uri.netloc.lower() != "localhost":
                    value = "//" + uri.netloc + path
                else:
                    value = path[1:] if re.match(r"^/[A-Za-z]:", path) else path
            except ValueError:
                pass
        if value not in paths:
            paths.append(value)
    return paths


def _discover_profiles(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    if (folder / "brain").is_dir() or (folder / SUMMARY_DB).is_file():
        return [folder]
    if folder.name.lower() == "brain":
        return [folder.parent]
    return sorted(path for path in folder.glob("antigravity*") if path.is_dir())


def collect_sessions(folder: Path) -> tuple[list[Session], int, bool]:
    folder = folder.expanduser().resolve()
    profiles = _discover_profiles(folder)
    sessions: list[Session] = []
    without_logs = 0
    incomplete_metadata = False
    for profile in profiles:
        brain = profile / "brain"
        if not brain.is_dir() and not (profile / SUMMARY_DB).is_file():
            continue
        profile_root = profile.resolve()
        indexed, incomplete = read_summaries(profile)
        incomplete_metadata |= incomplete
        found_keys: set[str] = set()
        if brain.is_dir():
            for directory in brain.glob("*/.system_generated/logs"):
                normal, full = directory / NORMAL_LOG, directory / FULL_LOG
                try:
                    files = {path: path.stat() for path in (normal, full) if path.is_file()}
                except OSError:
                    continue
                files = {path: info for path, info in files.items() if info.st_size}
                if not files:
                    continue
                key = directory.parents[1].name
                found_keys.add(key)
                metadata = indexed.get(key, {})
                paths = workspace_paths(metadata.get("workspace_uris"))
                project = ""
                if paths:
                    address = paths[0].rstrip("/\\")
                    project = re.split(r"[/\\]", address)[-1] or address
                raw_preview = text_value(metadata.get("preview"))
                preview = one_line(clean_user_text(raw_preview, preview_only=True), 180) if raw_preview else ""
                if not preview:
                    # Prefer smaller transcript.jsonl over transcript_full.jsonl when scanning previews.
                    preview = first_prompt(path for path in (normal, full) if path in files)
                raw_title = text_value(metadata.get("title"))
                clean_title = clean_user_text(raw_title, preview_only=True) if raw_title else ""
                title = one_line(clean_title or preview or ("会话 " + key[:8]), 150)
                modified = max(info.st_mtime for info in files.values())
                size_bytes = files[full].st_size if full in files else files[normal].st_size
                date_text = datetime.fromtimestamp(modified).strftime("%Y-%m-%d %H:%M")
                workspace = " ｜ ".join(paths)
                searchable = " ".join((title, workspace, preview, key)).casefold()
                sessions.append(Session(
                    key=key,
                    profile=profile.name,
                    profile_root=profile_root,
                    normal=normal if normal in files else None,
                    full=full if full in files else None,
                    modified=modified,
                    size_bytes=size_bytes,
                    title=title,
                    project=project,
                    workspace=workspace,
                    preview=preview,
                    date_text=date_text,
                    searchable=searchable,
                ))
        without_logs += len(indexed.keys() - found_keys)
    sessions.sort(key=lambda session: session.modified, reverse=True)
    return sessions, without_logs, incomplete_metadata


def fenced(content: str, language: str = "") -> str:
    longest = max((len(run) for run in re.findall(FENCE + "+", content)), default=0)
    boundary = FENCE * max(3, longest + 1)
    return f"{boundary}{language}\n{content}\n{boundary}"


def visible_text_truncated(event: dict) -> bool:
    fields = event.get("truncated_fields")
    return bool(
        role_of(event)
        and isinstance(fields, list)
        and {"content", "text", "message"}.intersection(field for field in fields if isinstance(field, str))
    )


def _stream_log_blocks(
    path: Path,
    detailed: bool,
    include_timestamps: bool,
) -> tuple[list[tuple[str, str, str]], int, int] | None:
    invalid = 0
    compact_blocks: list[tuple[str, str, str]] = []
    compact_truncated = 0
    detailed_blocks: list[tuple[str, str, str]] = []
    detailed_truncated = 0

    final_replies: list[tuple[str, str, bool]] = []
    fallback_reply: tuple[str, str, bool] | None = None

    def flush_assistant() -> None:
        nonlocal compact_truncated, fallback_reply
        if final_replies:
            for reply_text, reply_ts, reply_trunc in final_replies:
                compact_blocks.append(("助手", reply_text, reply_ts))
                if reply_trunc:
                    compact_truncated += 1
        elif fallback_reply is not None:
            reply_text, reply_ts, reply_trunc = fallback_reply
            compact_blocks.append(("助手", reply_text, reply_ts))
            if reply_trunc:
                compact_truncated += 1
        final_replies.clear()
        fallback_reply = None

    for event in events_in(path):
        if event is None:
            invalid += 1
            continue
        role = role_of(event)
        raw_content = event_text(event)
        ts = format_event_time(event) if include_timestamps else ""
        tools = event.get("tool_calls") or event.get("toolCalls")
        vis_trunc = visible_text_truncated(event)

        if role == "user":
            user_text = clean_user_text(raw_content, preview_only=False) if raw_content else ""
            if user_text:
                flush_assistant()
                compact_blocks.append(("用户", user_text, ts))
                if vis_trunc:
                    compact_truncated += 1
                if detailed:
                    detailed_blocks.append(("用户", user_text, ts))
        elif role == "assistant":
            if raw_content:
                if tools:
                    fallback_reply = (raw_content, ts, vis_trunc)
                else:
                    final_replies.append((raw_content, ts, vis_trunc))
            if detailed:
                thinking = next(filter(None, (
                    text_value(event.get(field)) for field in ("thinking", "reasoning", "analysis")
                )), "")
                if thinking:
                    detailed_blocks.append(("模型思考记录", thinking, ts))
                if raw_content:
                    detailed_blocks.append(("助手", raw_content, ts))
                if tools:
                    detailed_blocks.append(("工具调用", fenced(json.dumps(tools, ensure_ascii=False, indent=2), "json"), ts))
        elif detailed:
            kind = str(event.get("type", "")).upper()
            source = str(event.get("source", "")).upper()
            if kind == "ERROR_MESSAGE":
                error = text_value(event.get("error")) or raw_content
                if error:
                    body = fenced(error, "text") if ("\n" in error or error.lstrip().startswith("#")) else error
                    detailed_blocks.append(("错误", body, ts))
            elif "TOOL" in kind or kind == "GENERIC":
                if raw_content:
                    detailed_blocks.append(("执行记录", fenced(raw_content, "text"), ts))
            elif kind in USER_TYPES and source in SYSTEM_SOURCES:
                sys_text = clean_user_text(raw_content, preview_only=False) if raw_content else ""
                if sys_text:
                    detailed_blocks.append(("系统消息", fenced(sys_text, "text"), ts))

        if detailed and bool(event.get("truncated_fields")):
            detailed_truncated += 1

    flush_assistant()
    if not compact_blocks:
        return None
    blocks = detailed_blocks if detailed else compact_blocks
    truncated = detailed_truncated if detailed else compact_truncated
    return blocks, invalid, truncated


def render_session(
    session: Session,
    detailed: bool = False,
    *,
    include_handoff_note: bool = False,
    include_timestamps: bool = True,
) -> tuple[str, int, int]:
    for path in session.log_paths():
        try:
            streamed = _stream_log_blocks(path, detailed, include_timestamps)
        except OSError:
            continue
        if streamed is None:
            continue
        blocks, invalid, truncated = streamed
        parts = ["# " + session.title]
        meta = [f"- **最近更新**：{session.date_text}"]
        if session.workspace:
            meta.append(f"- **工作区**：{session.workspace}")
        meta.append(f"- **来源**：{session.profile}")
        parts.append("\n".join(meta))
        if include_handoff_note:
            parts.append("> 以下为 Antigravity 历史对话记录，供后续项目接续参考。")
        seen_turn = False
        for label, content, ts in blocks:
            if label == "用户":
                if seen_turn:
                    parts.append("---")
                seen_turn = True
            heading = f"## {label} ({ts})" if ts else f"## {label}"
            parts.append(f"{heading}\n\n{content}")
        return "\n\n".join(parts), invalid, truncated
    raise ValueError("会话中没有可导出的用户或助手消息。")


def render_sessions_bundle(
    sessions: list[Session],
    detailed: bool = False,
    *,
    include_handoff_note: bool = False,
    include_timestamps: bool = True,
) -> tuple[list[str], list[Session], list[str]]:
    ordered = sorted(sessions, key=lambda entry: entry.modified)
    documents: list[str] = []
    exported: list[Session] = []
    issues: list[str] = []
    for session in ordered:
        try:
            markdown, invalid, truncated = render_session(
                session,
                detailed,
                include_handoff_note=include_handoff_note,
                include_timestamps=include_timestamps,
            )
            documents.append(markdown)
            exported.append(session)
            if invalid:
                issues.append(f"「{session.title}」跳过 {invalid} 行无法解析的日志。")
            if truncated:
                issues.append(f"「{session.title}」有 {truncated} 条记录被原始日志标记为截断。")
        except ValueError as error:
            issues.append(f"「{session.title}」{error}")
    return documents, exported, issues


def safe_stem(text: str, limit: int = 75, fallback: str = "对话") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text)
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip(" ._")[:limit].rstrip(" ._")
    if not cleaned:
        return fallback
    if cleaned.split(".")[0].upper() in WINDOWS_RESERVED_NAMES:
        return "_" + cleaned
    return cleaned


def safe_filename(title: str, prefix: str = f"{APP_EN_NAME} - ") -> str:
    return f"{prefix}{safe_stem(title)}.md"


def merged_filename(sessions: list[Session]) -> str:
    if len(sessions) == 1:
        return safe_filename(sessions[0].title)
    projects = {session.project for session in sessions if session.project}
    scope = next(iter(projects)) if len(projects) == 1 else "多项目合并"
    stamp = datetime.now().strftime("%Y%m%d")
    return f"{APP_EN_NAME} - {safe_stem(scope, 40)} ({len(sessions)}条_{stamp}).md"


def format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def is_inside_protected_dir(target: Path, protected_roots: set[Path]) -> bool:
    resolved = target.resolve()
    return any(resolved == root or resolved.is_relative_to(root) for root in protected_roots)


def batch_export_sessions(
    sessions: list[Session],
    target_dir: Path,
    detailed: bool = False,
    *,
    include_handoff_note: bool = False,
    include_timestamps: bool = True,
) -> tuple[list[Path], list[str]]:
    target_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    issues: list[str] = []
    for session in sorted(sessions, key=lambda entry: entry.modified):
        try:
            markdown, invalid, truncated = render_session(
                session,
                detailed,
                include_handoff_note=include_handoff_note,
                include_timestamps=include_timestamps,
            )
        except ValueError as error:
            issues.append(f"「{session.title}」{error}")
            continue
        stamp = datetime.fromtimestamp(session.modified).strftime("%Y%m%d_%H%M")
        base_stem = f"{stamp}_{safe_stem(session.title, 65)}"
        candidate = target_dir / f"{base_stem}.md"
        counter = 2
        while candidate.exists():
            candidate = target_dir / f"{base_stem}_{counter}.md"
            counter += 1
        candidate.write_text(markdown + "\n", encoding="utf-8", newline="\n")
        written.append(candidate)
        if invalid:
            issues.append(f"「{session.title}」跳过 {invalid} 行无法解析的日志。")
        if truncated:
            issues.append(f"「{session.title}」有 {truncated} 条记录被原始日志标记为截断。")
    return written, issues


def filter_sessions(
    sessions: list[Session],
    *,
    ids: list[str] | None = None,
    project: str | None = None,
    query: str | None = None,
) -> list[Session]:
    id_prefixes = [item.strip() for item in (ids or ()) if item and item.strip()]
    project_needle = project.strip().casefold() if project and project.strip() else ""
    query_needle = query.strip().casefold() if query and query.strip() else ""
    result: list[Session] = []
    for session in sessions:
        if id_prefixes and not any(session.key == prefix or session.key.startswith(prefix) for prefix in id_prefixes):
            continue
        if project_needle and project_needle not in (session.project or "未关联工作区").casefold() and project_needle not in session.workspace.casefold():
            continue
        if query_needle and query_needle not in session.searchable:
            continue
        result.append(session)
    return result


def enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def write_windows_clipboard(text: str) -> bool:
    if sys.platform != "win32":
        return False
    normalized = text.replace("\r\n", "\n").replace("\n", "\r\n")
    payload = normalized.encode("utf-16-le") + b"\x00\x00"
    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32

    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p

    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = ctypes.c_int

    GMEM_MOVEABLE = 0x0002
    CF_UNICODETEXT = 13

    hglobal = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
    if not hglobal:
        return False
    locked = kernel32.GlobalLock(hglobal)
    if not locked:
        kernel32.GlobalFree(hglobal)
        return False
    try:
        ctypes.memmove(locked, payload, len(payload))
    finally:
        kernel32.GlobalUnlock(hglobal)

    opened = False
    for _ in range(3):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)
    if not opened:
        kernel32.GlobalFree(hglobal)
        return False
    try:
        if not user32.EmptyClipboard():
            kernel32.GlobalFree(hglobal)
            return False
        if not user32.SetClipboardData(CF_UNICODETEXT, hglobal):
            kernel32.GlobalFree(hglobal)
            return False
        # Windows takes ownership of hglobal after SetClipboardData succeeds.
        return True
    finally:
        user32.CloseClipboard()


class ZeroGLogApp:
    COLUMN_DEFS = (
        ("title", "对话标题", 400, True),
        ("project", "项目", 190, True),
        ("date", "最近更新", 145, False),
        ("size", "大小", 85, False),
        ("source", "来源", 130, False),
    )

    def __init__(self, window: Tk, folder: Path, *, auto_load_async: bool = True):
        self.window = window
        self.folder = folder
        self.auto_load_async = auto_load_async
        window.title(APP_TITLE)
        window.geometry("1100x650")
        window.minsize(860, 520)

        self.sessions: list[Session] = []
        self.without_logs = 0
        self.incomplete_metadata = False
        self.project_labels: dict[str, str] = {}
        self.sort_column = "date"
        self.sort_reverse = True
        self._load_token = 0
        self._filter_after_id: str | None = None

        self.query = StringVar()
        self.project = StringVar(value="全部项目")
        self.detailed = BooleanVar(value=False)
        self.include_timestamps = BooleanVar(value=True)
        self.include_handoff = BooleanVar(value=False)
        self.status = StringVar()
        self.detail = StringVar(value="选择一条或多条对话。按住 Ctrl / Shift 可多选，双击可预览。")
        self.location = StringVar(value=str(folder))

        frame = ttk.Frame(window, padding=18)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)

        header = ttk.Frame(frame)
        header.grid(row=0, sticky="ew")
        ttk.Label(header, text=APP_NAME, font=("Microsoft YaHei UI", 18, "bold")).pack(side="left")
        ttk.Label(header, text=f"{APP_EN_NAME} · Antigravity 对话导出与归档", foreground="#555555").pack(
            side="left", padx=(10, 0), pady=(6, 0)
        )

        location = ttk.Frame(frame)
        location.grid(row=1, sticky="ew", pady=(10, 6))
        ttk.Label(location, textvariable=self.location).pack(side="left")
        self.refresh_button = ttk.Button(location, text="刷新 (F5)", command=self.reload)
        self.refresh_button.pack(side="right")
        ttk.Button(location, text="选择数据目录…", command=self.choose_folder).pack(side="right", padx=8)

        filters = ttk.Frame(frame)
        filters.grid(row=2, sticky="ew", pady=(0, 8))
        ttk.Label(filters, text="项目").pack(side="left")
        self.projects = ttk.Combobox(filters, textvariable=self.project, state="readonly", width=30)
        self.projects.pack(side="left", padx=(8, 16))
        self.projects.bind("<<ComboboxSelected>>", lambda _e: self.filter_rows())
        ttk.Label(filters, text="搜索标题、工作区或首句").pack(side="left")
        self.query_entry = ttk.Entry(filters, textvariable=self.query)
        self.query_entry.pack(side="left", fill="x", expand=True, padx=(8, 6))
        ttk.Button(filters, text="清空", width=6, command=self.clear_query).pack(side="left")
        self.query.trace_add("write", self._schedule_filter)

        list_frame = ttk.Frame(frame)
        list_frame.grid(row=3, sticky="nsew")
        self.table = ttk.Treeview(
            list_frame,
            columns=tuple(key for key, *_ in self.COLUMN_DEFS),
            show="headings",
            selectmode="extended",
        )
        for key, heading, width, stretch in self.COLUMN_DEFS:
            self.table.heading(key, text=heading, command=lambda col=key: self.sort_by(col))
            self.table.column(key, width=width, stretch=stretch)
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(side="left", fill="both", expand=True)
        self.table.bind("<<TreeviewSelect>>", self.selection_changed)
        self.table.bind("<Double-1>", lambda _e: self.open_preview())
        self.table.bind("<Control-a>", self.select_visible)
        self.table.bind("<Control-c>", self._shortcut_copy)

        self.detail_label = ttk.Label(frame, textvariable=self.detail, wraplength=750)
        self.detail_label.grid(row=4, sticky="ew", pady=(8, 4))
        frame.bind("<Configure>", self._update_wraplength)

        options = ttk.Frame(frame)
        options.grid(row=5, sticky="ew", pady=(0, 8))
        ttk.Checkbutton(options, text="详尽模式（含思考与工具调用）", variable=self.detailed).pack(side="left")
        ttk.Checkbutton(options, text="附带时间戳", variable=self.include_timestamps).pack(side="left", padx=(14, 0))
        ttk.Checkbutton(options, text="添加交接提示语", variable=self.include_handoff).pack(side="left", padx=(14, 0))

        controls = ttk.Frame(frame)
        controls.grid(row=6, sticky="ew")
        self.preview_button = ttk.Button(controls, text="预览", command=self.open_preview)
        self.preview_button.pack(side="left")
        self.save_button = ttk.Button(controls, text="导出 Markdown 并复制…", command=self.save)
        self.save_button.pack(side="right")
        self.batch_button = ttk.Button(controls, text="批量导出到目录…", command=self.batch_save)
        self.batch_button.pack(side="right", padx=(0, 8))
        self.copy_button = ttk.Button(controls, text="复制到剪贴板", command=self.copy)
        self.copy_button.pack(side="right", padx=(0, 8))

        ttk.Label(frame, textvariable=self.status).grid(row=7, sticky="w", pady=(8, 0))

        window.bind("<Control-s>", self._shortcut_save)
        window.bind("<Control-f>", self._focus_search)
        window.bind("<F5>", lambda _e: self.reload())
        window.bind("<Escape>", lambda _e: self.clear_query())

        self._update_heading_arrows()
        self.reload(async_load=auto_load_async)

    def _update_wraplength(self, event) -> None:
        width = max(300, event.width - 40)
        self.detail_label.configure(wraplength=width)

    def _focus_search(self, _event=None):
        self.query_entry.focus_set()
        self.query_entry.select_range(0, "end")
        return "break"

    def clear_query(self) -> None:
        if self.query.get():
            self.query.set("")
            self.filter_rows()

    def _schedule_filter(self, *_args) -> None:
        if self._filter_after_id is not None:
            try:
                self.window.after_cancel(self._filter_after_id)
            except TclError:
                pass
        self._filter_after_id = self.window.after(150, self._run_scheduled_filter)

    def _run_scheduled_filter(self) -> None:
        self._filter_after_id = None
        self.filter_rows()

    def _shortcut_copy(self, _event=None):
        if self.table.selection():
            self.copy()
        return "break"

    def _shortcut_save(self, _event=None):
        if self.table.selection():
            self.save()
        return "break"

    def choose_folder(self) -> None:
        folder = filedialog.askdirectory(
            parent=self.window,
            title="选择 .gemini 或 Antigravity 数据目录",
            initialdir=self.folder if self.folder.is_dir() else Path.home(),
        )
        if folder:
            self.folder = Path(folder)
            self.location.set(folder)
            self.reload(async_load=self.auto_load_async)

    def reload(self, async_load: bool | None = None) -> None:
        if async_load is None:
            async_load = self.auto_load_async
        self._load_token += 1
        token = self._load_token
        target_folder = self.folder
        if not async_load:
            self._apply_sessions(token, *collect_sessions(target_folder))
            return

        self.status.set("正在扫描本地对话记录…")
        self.refresh_button.state(["disabled"])

        def worker() -> None:
            try:
                result = collect_sessions(target_folder)
            except Exception as exc:
                self._schedule_ui(lambda: self._handle_load_error(token, exc))
                return
            self._schedule_ui(lambda: self._apply_sessions(token, *result))

        threading.Thread(target=worker, daemon=True).start()

    def _schedule_ui(self, callback) -> None:
        try:
            if self.window.winfo_exists():
                self.window.after(0, callback)
        except TclError:
            pass

    def _handle_load_error(self, token: int, exc: Exception) -> None:
        if token != self._load_token:
            return
        self.refresh_button.state(["!disabled"])
        self.status.set(f"加载失败：{exc}")

    def _apply_sessions(
        self,
        token: int,
        sessions: list[Session],
        without_logs: int,
        incomplete_metadata: bool,
    ) -> None:
        if token != self._load_token:
            return
        self.refresh_button.state(["!disabled"])
        self.sessions = sessions
        self.without_logs = without_logs
        self.incomplete_metadata = incomplete_metadata

        # Keep same-named repositories separate when their paths differ.
        names = {session.workspace: session.project for session in self.sessions if session.workspace}
        counts = Counter(names.values())
        self.project_labels = {
            path: name if counts[name] == 1 else f"{name} · {path}"
            for path, name in names.items()
        }
        options = ["全部项目", *sorted(set(self.project_labels.values()), key=str.casefold)]
        if any(not session.workspace for session in self.sessions):
            options.append("未关联工作区")
        self.projects["values"] = options
        if self.project.get() not in options:
            self.project.set("全部项目")
        self.filter_rows()

    def _sort_key(self, session: Session):
        label = self.project_labels.get(session.workspace, "未关联工作区")
        if self.sort_column == "title":
            return session.title.casefold()
        if self.sort_column == "project":
            return (label.casefold(), session.modified)
        if self.sort_column == "size":
            return session.size_bytes
        if self.sort_column == "source":
            return (session.profile.casefold(), session.modified)
        return session.modified

    def _update_heading_arrows(self) -> None:
        for key, heading, _, _ in self.COLUMN_DEFS:
            suffix = (" ▼" if self.sort_reverse else " ▲") if key == self.sort_column else ""
            self.table.heading(key, text=heading + suffix)

    def sort_by(self, column: str) -> None:
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = column
            self.sort_reverse = column in {"date", "size"}
        self._update_heading_arrows()
        self.filter_rows()

    def filter_rows(self, *_args) -> None:
        if self._filter_after_id is not None:
            try:
                self.window.after_cancel(self._filter_after_id)
            except TclError:
                pass
            self._filter_after_id = None

        needle = self.query.get().strip().casefold()
        project = self.project.get()
        selected_keys = {
            self.sessions[int(iid)].key
            for iid in self.table.selection()
            if iid.isdigit() and int(iid) < len(self.sessions)
        }
        children = self.table.get_children()
        if children:
            self.table.delete(*children)

        matching: list[tuple[int, Session, str]] = []
        for index, session in enumerate(self.sessions):
            label = self.project_labels.get(session.workspace, "未关联工作区")
            if (project not in ("全部项目", label)) or (needle and needle not in session.searchable):
                continue
            matching.append((index, session, label))

        matching.sort(key=lambda item: self._sort_key(item[1]), reverse=self.sort_reverse)

        restore_ids: list[str] = []
        for index, session, label in matching:
            iid = str(index)
            self.table.insert(
                "",
                "end",
                iid=iid,
                values=(session.title, label, session.date_text, format_size(session.size_bytes), session.profile),
            )
            if session.key in selected_keys:
                restore_ids.append(iid)
        if restore_ids:
            self.table.selection_set(restore_ids)

        self.selection_changed()
        if not self.sessions:
            self.status.set("未找到对话日志。可尝试选择包含 brain 文件夹的 Antigravity 数据目录。")
            return
        notes = [f"显示 {len(matching)} / {len(self.sessions)} 条会话"]
        if self.without_logs:
            notes.append(f"{self.without_logs} 条仅有索引，未找到正文日志")
        if self.incomplete_metadata:
            notes.append("部分会话标题或工作区可能缺失")
        self.status.set("  ·  ".join(notes))

    def select_visible(self, _event=None):
        self.table.selection_set(self.table.get_children())
        return "break"

    def _selected_sessions(self) -> list[Session]:
        return [self.sessions[int(index)] for index in self.table.selection()]

    def selection_changed(self, *_args) -> None:
        selection = self.table.selection()
        state = "!disabled" if selection else "disabled"
        self.copy_button.state([state])
        self.save_button.state([state])
        self.batch_button.state([state])
        self.preview_button.state([state])
        if len(selection) == 1:
            session = self.sessions[int(selection[0])]
            self.detail.set(" ｜ ".join(filter(None, (session.workspace, session.preview))) or session.title)
        elif selection:
            self.detail.set(f"已选 {len(selection)} 条对话，将按时间顺序合并；或点击「批量导出到目录…」分别保存。")
        else:
            self.detail.set("选择一条或多条对话。按住 Ctrl / Shift 可多选，双击可预览。")

    def selected_document(self) -> tuple[str, str, list[str]] | None:
        sessions = self._selected_sessions()
        if not sessions:
            return None
        documents, exported, issues = render_sessions_bundle(
            sessions,
            self.detailed.get(),
            include_handoff_note=self.include_handoff.get(),
            include_timestamps=self.include_timestamps.get(),
        )
        if not documents:
            messagebox.showerror("导出失败", "\n".join(issues), parent=self.window)
            return None
        return "\n\n---\n\n".join(documents) + "\n", merged_filename(exported), issues

    def open_preview(self):
        document = self.selected_document()
        if document is None:
            return None
        markdown, name, issues = document
        dialog = Toplevel(self.window)
        dialog.title(f"预览 · {name}")
        dialog.geometry("820x580")
        dialog.minsize(560, 400)
        dialog.transient(self.window)

        container = ttk.Frame(dialog, padding=14)
        container.pack(fill="both", expand=True)
        container.rowconfigure(0, weight=1)
        container.columnconfigure(0, weight=1)

        text_area = Text(container, wrap="word", font=("Consolas", 10), undo=False)
        text_area.insert("1.0", markdown)
        text_area.configure(state="disabled")
        vscroll = ttk.Scrollbar(container, orient="vertical", command=text_area.yview)
        text_area.configure(yscrollcommand=vscroll.set)
        text_area.grid(row=0, column=0, sticky="nsew")
        vscroll.grid(row=0, column=1, sticky="ns")

        footer = ttk.Frame(container)
        footer.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(10, 0))
        note_text = f"共 {len(markdown.splitlines())} 行 · {len(markdown)} 字符"
        if issues:
            note_text += f" · {len(issues)} 条提示"
        ttk.Label(footer, text=note_text).pack(side="left")
        ttk.Button(footer, text="关闭", command=dialog.destroy).pack(side="right")

        def copy_preview() -> None:
            if self.copy_to_clipboard(markdown):
                self.finish("已从预览复制到剪贴板，可直接粘贴到目标工具。", issues)
            else:
                messagebox.showerror("无法复制", "剪贴板暂不可用，请重试。", parent=dialog)

        ttk.Button(footer, text="复制到剪贴板", command=copy_preview).pack(side="right", padx=(0, 8))
        dialog.bind("<Escape>", lambda _e: dialog.destroy())
        return dialog

    def protected_roots(self) -> set[Path]:
        roots = {self.folder.expanduser().resolve()}
        roots.update(session.profile_root.resolve() for session in self.sessions)
        return roots

    def finish(self, result: str, issues: list[str]) -> None:
        self.status.set(result)
        if issues:
            messagebox.showwarning("导出结果", result + "\n\n" + "\n".join(issues), parent=self.window)

    def save(self) -> None:
        document = self.selected_document()
        if document is None:
            return
        markdown, name, issues = document
        destination = filedialog.asksaveasfilename(
            parent=self.window,
            title="导出 Markdown",
            initialfile=name,
            defaultextension=".md",
            filetypes=[("Markdown", "*.md")],
        )
        if not destination:
            return
        path = Path(destination)
        if path.suffix.lower() != ".md":
            messagebox.showerror("无法保存", "请保存为扩展名为 .md 的 Markdown 文件。", parent=self.window)
            return
        if is_inside_protected_dir(path, self.protected_roots()):
            messagebox.showerror("无法保存", "请选择 Antigravity 数据目录以外的保存位置。", parent=self.window)
            return
        try:
            path.write_text(markdown, encoding="utf-8", newline="\n")
        except OSError as error:
            messagebox.showerror("无法保存", str(error), parent=self.window)
            return
        result = "已导出到 " + destination
        if self.copy_to_clipboard(markdown):
            result += "，并复制到剪贴板。"
        else:
            issues.append("文件已保存。剪贴板暂不可用，可直接打开导出的 Markdown 文件。")
        self.finish(result, issues)

    def batch_save(self) -> None:
        sessions = self._selected_sessions()
        if not sessions:
            return
        destination = filedialog.askdirectory(
            parent=self.window,
            title="选择批量导出目录（每条对话单独保存一个 .md）",
            initialdir=Path.home() / "Documents" if (Path.home() / "Documents").is_dir() else Path.home(),
        )
        if not destination:
            return
        target_dir = Path(destination)
        if is_inside_protected_dir(target_dir, self.protected_roots()):
            messagebox.showerror("无法保存", "请选择 Antigravity 数据目录以外的保存目录。", parent=self.window)
            return
        try:
            written, issues = batch_export_sessions(
                sessions,
                target_dir,
                self.detailed.get(),
                include_handoff_note=self.include_handoff.get(),
                include_timestamps=self.include_timestamps.get(),
            )
        except OSError as error:
            messagebox.showerror("无法保存", str(error), parent=self.window)
            return
        if not written:
            messagebox.showerror("导出失败", "\n".join(issues) or "没有可导出的对话内容。", parent=self.window)
            return
        self.finish(f"已批量导出 {len(written)} 个 Markdown 文件到 {target_dir}", issues)

    def copy_to_clipboard(self, markdown: str) -> bool:
        if write_windows_clipboard(markdown):
            return True
        try:
            self.window.clipboard_clear()
            self.window.clipboard_append(markdown)
            self.window.update()
        except TclError:
            return False
        return True

    def copy(self) -> None:
        document = self.selected_document()
        if document is None:
            return
        markdown, _, issues = document
        if not self.copy_to_clipboard(markdown):
            messagebox.showerror("无法复制", "剪贴板暂不可用，请重试。", parent=self.window)
            return
        self.finish("已复制到剪贴板，可直接按 Ctrl+V 粘贴。", issues)


Exporter = ZeroGLogApp


def _run_cli(args: argparse.Namespace) -> int:
    sessions, without_logs, incomplete = collect_sessions(args.data_dir)
    matched = filter_sessions(sessions, ids=args.id, project=args.project, query=args.query)

    if args.list:
        if not matched:
            print("未找到匹配的对话记录。")
            return 0
        for session in matched:
            proj = session.project or "未关联工作区"
            print(f"{session.key[:8]}  {session.date_text}  {format_size(session.size_bytes):>8}  [{proj}]  {session.title}")
        notes = [f"共 {len(matched)} / {len(sessions)} 条会话"]
        if without_logs:
            notes.append(f"{without_logs} 条仅有索引")
        if incomplete:
            notes.append("部分元数据可能缺失")
        print(" · ".join(notes))
        return 0

    if not matched:
        print("未找到匹配的对话记录，无法导出。", file=sys.stderr)
        return 1

    target = args.export.expanduser()
    protected = {args.data_dir.expanduser().resolve(), *(s.profile_root.resolve() for s in sessions)}
    if is_inside_protected_dir(target, protected):
        print("错误：导出路径不能位于 Antigravity 数据目录内部。", file=sys.stderr)
        return 1

    split_mode = args.split or target.is_dir() or (len(matched) > 1 and target.suffix.lower() != ".md")
    if split_mode:
        if target.suffix.lower() == ".md":
            print("错误：拆分批量导出模式请指定目标目录，而不是 .md 文件名。", file=sys.stderr)
            return 1
        written, issues = batch_export_sessions(
            matched,
            target,
            args.detailed,
            include_handoff_note=args.handoff,
            include_timestamps=not args.no_timestamps,
        )
        for issue in issues:
            print("提示:", issue, file=sys.stderr)
        if not written:
            print("错误：没有成功导出任何对话。", file=sys.stderr)
            return 1
        print(f"已批量导出 {len(written)} 个文件到 {target}")
        return 0

    if target.suffix.lower() != ".md":
        print("错误：单文件导出请指定 .md 文件路径。", file=sys.stderr)
        return 1

    documents, _exported, issues = render_sessions_bundle(
        matched,
        args.detailed,
        include_handoff_note=args.handoff,
        include_timestamps=not args.no_timestamps,
    )

    for issue in issues:
        print("提示:", issue, file=sys.stderr)
    if not documents:
        print("错误：所选对话中没有可导出的消息。", file=sys.stderr)
        return 1

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n\n---\n\n".join(documents) + "\n", encoding="utf-8", newline="\n")
    print(f"已导出 {len(documents)} 条对话到 {target}")
    return 0


def _install_gui_exception_hook(window: Tk) -> None:
    def show_error(exc_type, exc_value, exc_tb) -> None:
        details = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            messagebox.showerror(f"{APP_TITLE} 异常", str(exc_value) or details, parent=window)
        except TclError:
            print(details, file=sys.stderr)

    sys.excepthook = show_error
    window.report_callback_exception = show_error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_FOLDER, help="Antigravity 数据目录（默认 ~/.gemini）")
    parser.add_argument("--list", action="store_true", help="命令行列出已发现的对话")
    parser.add_argument("--export", type=Path, help="命令行导出到指定的 .md 文件或目录")
    parser.add_argument("--split", action="store_true", help="将匹配的对话拆分为单独的 .md 文件导出到目标目录")
    parser.add_argument("--id", action="append", help="按会话 ID（或前缀）筛选，可重复指定")
    parser.add_argument("--project", help="按项目名或工作区路径筛选")
    parser.add_argument("--query", help="按标题、工作区、首句或 ID 关键词筛选")
    parser.add_argument("--detailed", action="store_true", help="详尽模式（包含思考与工具调用）")
    parser.add_argument("--no-timestamps", action="store_true", help="导出时省略消息级时间戳")
    parser.add_argument("--handoff", action="store_true", help="在导出内容顶部附加交接提示语")
    args = parser.parse_args(argv)

    if args.list or args.export is not None:
        return _run_cli(args)

    enable_windows_dpi_awareness()
    window = Tk()
    _install_gui_exception_hook(window)
    ZeroGLogApp(window, args.data_dir)
    window.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
