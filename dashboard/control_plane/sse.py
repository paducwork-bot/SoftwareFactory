"""Durable-First SSE Streamer with Sent-Only Composite Cursor (AC-09 + Condition #3 — v4.0.1).

Composite Cursor format:
    id: db:<last_db_event_id>|out:<stdout_byte_offset>|err:<stderr_byte_offset>

Invariants:
  1. Cursor coordinates advance ONLY AFTER `write_frame(frame_bytes)` succeeds and flushes
     to the client — pre-read or unsent chunks NEVER advance the cursor.
  2. Multi-byte UTF-8 sequences split across partial log chunk reads are trimmed back so
     incomplete trailing bytes remain unconsumed until the remaining bytes arrive.
  3. Interleaved DB audit events, stdout.log chunks, and stderr.log chunks replay with
     zero loss and zero duplicates across arbitrary mid-stream disconnects/reconnects.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

from .contracts import CompositeCursor, TERMINAL_EXECUTION_STATUSES
from .db import ControlPlaneDB

DEFAULT_LOG_CHUNK_BYTES = 4096
DEFAULT_HEARTBEAT_SECONDS = 15.0
MAX_RAW_LOG_STREAM_BYTES = 20 * 1024 * 1024  # 20 MB cap per stream


def trim_incomplete_utf8(raw: bytes) -> bytes:
    """Trim 1..3 trailing bytes if `raw` ends mid-UTF-8 codepoint so partial chunks decode cleanly.
    Inspects only the final <= 4 bytes in O(1) instead of decoding the entire buffer up to 4 times."""
    if not raw:
        return b""
    n = len(raw)
    # Fast path: trailing ASCII byte (< 0x80) can never be an incomplete multi-byte UTF-8 sequence
    if raw[-1] < 0x80:
        return raw
    # Find the last UTF-8 lead byte within the final 4 bytes (not a continuation byte 10xxxxxx)
    start = max(0, n - 4)
    lead_idx = -1
    for i in range(n - 1, start - 1, -1):
        b = raw[i]
        if (b & 0xC0) != 0x80:
            lead_idx = i
            break
    if lead_idx == -1:
        return raw
    lead = raw[lead_idx]
    if lead < 0xC2:
        return raw
    expected_len = 2 if lead < 0xE0 else (3 if lead < 0xF0 else (4 if lead < 0xF5 else 1))
    actual_len = n - lead_idx
    if actual_len < expected_len:
        # Validate that trailing bytes after lead are continuation bytes before trimming
        if all((raw[j] & 0xC0) == 0x80 for j in range(lead_idx + 1, n)):
            return raw[:lead_idx]
    return raw


def format_sse_frame(cursor: CompositeCursor, event_name: str, data_obj: dict[str, Any]) -> bytes:
    payload = json.dumps(data_obj, ensure_ascii=False, separators=(",", ":"), default=str)
    text = f"id: {cursor.format()}\nevent: {event_name}\ndata: {payload}\n\n"
    return text.encode("utf-8")


def _read_log_chunk(path: Path, offset: int, max_bytes: int) -> tuple[bytes, int, bool]:
    """Read up to `max_bytes` from `path` starting at `offset` (UTF-8 boundary safe).

    Returns `(chunk_bytes, total_file_size, truncated_at_cap)`.
    """
    if not path.is_file():
        return b"", 0, False
    try:
        file_size = path.stat().st_size
    except OSError:
        return b"", 0, False

    if offset >= MAX_RAW_LOG_STREAM_BYTES:
        return b"", file_size, True
    if offset >= file_size:
        return b"", file_size, False

    to_read = min(max_bytes, file_size - offset, MAX_RAW_LOG_STREAM_BYTES - offset)
    if to_read <= 0:
        return b"", file_size, False

    try:
        with open(path, "rb") as f:
            f.seek(offset)
            raw = f.read(to_read)
    except OSError:
        return b"", file_size, False

    if not raw:
        return b"", file_size, False

    complete = trim_incomplete_utf8(raw)
    # If the entire small read was an incomplete multi-byte prefix (e.g. 1 byte of a 3-byte char),
    # wait for the remaining bytes unless EOF won't get more (handled by caller on terminal drain).
    return complete, file_size, False


class SSEStreamProducer:
    """Streams interleaved SQLite audit events + file-backed stdout/stderr with sent-only cursor."""

    def __init__(
        self,
        db: ControlPlaneDB,
        *,
        chunk_bytes: int = DEFAULT_LOG_CHUNK_BYTES,
        heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS,
        poll_interval_seconds: float = 0.12,
    ) -> None:
        self.db = db
        self.chunk_bytes = max(16, int(chunk_bytes))
        self.heartbeat_seconds = float(heartbeat_seconds)
        self.poll_interval = float(poll_interval_seconds)

    def stream_run(
        self,
        run_id: str,
        *,
        start_cursor: CompositeCursor | None,
        write_frame: Callable[[bytes], bool],
        wait_condition: Any | None = None,
        stop_check: Callable[[], bool] | None = None,
        is_finalizing_check: Callable[[], bool] | None = None,
    ) -> CompositeCursor:
        """Stream events for `run_id` until `run.finished` or client disconnect.

        Returns the final CONFIRMED `sent_cursor` (reflecting ONLY successfully sent frames).
        """
        sent = start_cursor or CompositeCursor(0, 0, 0)
        last_activity = time.monotonic()
        trunc_warned = {"stdout": False, "stderr": False}

        while True:
            if stop_check and stop_check():
                return sent

            run = self.db.get_run(run_id)
            if not run:
                return sent

            log_dir = Path(run["log_dir"])
            stdout_path = log_dir / "stdout.log"
            stderr_path = log_dir / "stderr.log"
            is_terminal = run["execution_status"] in TERMINAL_EXECUTION_STATUSES

            progressed = False

            # 1) Emit any new DB audit/lifecycle events (id > sent.db)
            db_events = self.db.list_run_events_after(run_id, after_id=sent.db, limit=100)
            for ev in db_events:
                cand = CompositeCursor(db=int(ev["id"]), out=sent.out, err=sent.err)
                frame = format_sse_frame(
                    cand,
                    ev["event_type"],
                    {
                        "stream": "system",
                        "seq": ev["seq"],
                        "event_type": ev["event_type"],
                        "created_at": ev["created_at"],
                        "cursor": cand.to_dict(),
                        "payload": ev["payload"],
                    },
                )
                try:
                    ok = write_frame(frame)
                except OSError:
                    return sent
                if not ok:
                    return sent
                # Advance cursor ONLY AFTER confirmed send!
                sent = cand
                progressed = True
                last_activity = time.monotonic()

            # 2) Emit available stdout.log chunks from sent.out
            while True:
                raw_chunk, fsize, at_cap = _read_log_chunk(stdout_path, sent.out, self.chunk_bytes)
                if at_cap and not trunc_warned["stdout"]:
                    trunc_warned["stdout"] = True
                    frame = format_sse_frame(
                        sent,
                        "warning",
                        {
                            "stream": "stdout",
                            "cursor": sent.to_dict(),
                            "payload": {"message": f"stdout stream cap reached ({MAX_RAW_LOG_STREAM_BYTES} bytes)"},
                        },
                    )
                    try:
                        if not write_frame(frame):
                            return sent
                    except OSError:
                        return sent
                    break
                if not raw_chunk:
                    # On terminal run, if trailing malformed bytes remain at EOF, flush them safely
                    if is_terminal and fsize > sent.out and sent.out < MAX_RAW_LOG_STREAM_BYTES:
                        try:
                            with open(stdout_path, "rb") as f:
                                f.seek(sent.out)
                                raw_chunk = f.read(min(self.chunk_bytes, fsize - sent.out))
                        except OSError:
                            raw_chunk = b""
                    if not raw_chunk:
                        break

                text_chunk = raw_chunk.decode("utf-8", errors="replace")
                cand = CompositeCursor(db=sent.db, out=sent.out + len(raw_chunk), err=sent.err)
                frame = format_sse_frame(
                    cand,
                    "log",
                    {
                        "stream": "stdout",
                        "offset": sent.out,
                        "bytes": len(raw_chunk),
                        "cursor": cand.to_dict(),
                        "text": text_chunk,
                    },
                )
                try:
                    ok = write_frame(frame)
                except OSError:
                    return sent
                if not ok:
                    return sent
                sent = cand
                progressed = True
                last_activity = time.monotonic()

            # 3) Emit available stderr.log chunks from sent.err
            while True:
                raw_chunk, fsize, at_cap = _read_log_chunk(stderr_path, sent.err, self.chunk_bytes)
                if at_cap and not trunc_warned["stderr"]:
                    trunc_warned["stderr"] = True
                    frame = format_sse_frame(
                        sent,
                        "warning",
                        {
                            "stream": "stderr",
                            "cursor": sent.to_dict(),
                            "payload": {"message": f"stderr stream cap reached ({MAX_RAW_LOG_STREAM_BYTES} bytes)"},
                        },
                    )
                    try:
                        if not write_frame(frame):
                            return sent
                    except OSError:
                        return sent
                    break
                if not raw_chunk:
                    if is_terminal and fsize > sent.err and sent.err < MAX_RAW_LOG_STREAM_BYTES:
                        try:
                            with open(stderr_path, "rb") as f:
                                f.seek(sent.err)
                                raw_chunk = f.read(min(self.chunk_bytes, fsize - sent.err))
                        except OSError:
                            raw_chunk = b""
                    if not raw_chunk:
                        break

                text_chunk = raw_chunk.decode("utf-8", errors="replace")
                cand = CompositeCursor(db=sent.db, out=sent.out, err=sent.err + len(raw_chunk))
                frame = format_sse_frame(
                    cand,
                    "log",
                    {
                        "stream": "stderr",
                        "offset": sent.err,
                        "bytes": len(raw_chunk),
                        "cursor": cand.to_dict(),
                        "text": text_chunk,
                    },
                )
                try:
                    ok = write_frame(frame)
                except OSError:
                    return sent
                if not ok:
                    return sent
                sent = cand
                progressed = True
                last_activity = time.monotonic()

            if is_terminal and not progressed:
                # Wait while RunManager._on_run_finished is actively running H1/H2/H3 verification so events aren't dropped!
                if is_finalizing_check is not None and is_finalizing_check():
                    if wait_condition is not None:
                        with wait_condition:
                            wait_condition.wait(timeout=0.25)
                    else:
                        time.sleep(0.25)
                    continue
                # Re-check one last time in case verification events landed right at exit
                trailing_events = self.db.list_run_events_after(run_id, after_id=sent.db, limit=20)
                if trailing_events:
                    continue
                fresh = self.db.get_run(run_id) or run
                fin_frame = format_sse_frame(
                    sent,
                    "run.finished",
                    {
                        "stream": "system",
                        "cursor": sent.to_dict(),
                        "execution_status": fresh["execution_status"],
                        "verification_status": fresh["verification_status"],
                        "exit_code": fresh["exit_code"],
                        "duration_ms": fresh["duration_ms"],
                    },
                )
                try:
                    write_frame(fin_frame)
                except OSError:
                    pass
                return sent

            if not progressed:
                now = time.monotonic()
                if (now - last_activity) >= self.heartbeat_seconds:
                    try:
                        if not write_frame(b": ping\n\n"):
                            return sent
                    except OSError:
                        return sent
                    last_activity = now

                if wait_condition is not None:
                    # Event-driven wait: RunManager signals wait_condition immediately on state/log growth;
                    # cap wait to remaining heartbeat (max 5s safety ceiling) instead of 120ms blind polling.
                    remaining_hb = max(0.1, self.heartbeat_seconds - (time.monotonic() - last_activity))
                    wait_sec = min(5.0, remaining_hb)
                    with wait_condition:
                        wait_condition.wait(timeout=wait_sec)
                else:
                    time.sleep(self.poll_interval)
