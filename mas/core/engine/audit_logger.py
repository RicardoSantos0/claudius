"""
Audit Logger
Appends structured events to audit.log.
All significant system events are recorded here.
"""

import logging
import os
import re
import sys
import threading
import time

import yaml
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.paths import mas_root
ROOT = mas_root()
DEFAULT_LOG = ROOT / "audit.log"
logger = logging.getLogger(__name__)

# Waits between the attempts on a log that another process holds, 0.37 s in all.
_RETRY_WAITS = (0.02, 0.05, 0.1, 0.2)
_rotate_lock = threading.Lock()
# How long a rotated file is kept, from the time in its name.
_KEEP_ROTATED = timedelta(days=365)
# Events lost per log since this process last wrote to it.
_lost: dict[Path, int] = {}
_down: set[Path] = set()  # logs whose last write failed
_lost_lock = threading.Lock()


def _blank(length: int) -> bytes:
    """A YAML comment line of exactly this many bytes, to put over a fragment."""
    return (b"#" + b" " * length)[:length - 1] + b"\n"


def _append(path: Path, data: bytes) -> None:
    """Add data at the end of the file in one operation, so that writers cannot overlap.

    Windows emulates append mode by seeking and then writing, which loses lines when
    several processes write. A handle that may only append does not.

    A write cut short, as on a full disk, would leave a fragment that spoils the YAML
    around it. The fragment is turned into a comment where it lies, which needs no new
    space and moves nothing that other writers added, and OSError is raised.
    """
    if os.name == "nt":
        import _winapi
        import msvcrt

        # FILE_APPEND_DATA; share read and write, as open() does; OPEN_ALWAYS;
        # FILE_ATTRIBUTE_NORMAL.
        handle = _winapi.CreateFile(str(path), 0x4, 0x3, 0, 4, 0x80, 0)
        fd = msvcrt.open_osfhandle(handle, 0)  # closing fd closes the handle
        try:
            written, _error = _winapi.WriteFile(handle, data)
            if 0 < written < len(data):
                # The position is the end of our own bytes. The handle above can only
                # append, and while it is open the file cannot be renamed.
                start = os.lseek(fd, 0, os.SEEK_CUR) - written
                with open(path, "r+b", buffering=0) as log:
                    log.seek(start)
                    log.write(_blank(written))
        finally:
            os.close(fd)
    else:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
        try:
            written = os.write(fd, data)
            if 0 < written < len(data):
                import fcntl

                start = os.lseek(fd, 0, os.SEEK_CUR) - written
                fcntl.fcntl(fd, fcntl.F_SETFL, 0)  # Linux pwrite appends under O_APPEND
                os.pwrite(fd, _blank(written), start)
        finally:
            os.close(fd)
    if written < len(data):
        raise OSError(f"only {written} of {len(data)} bytes written")


class AuditLogger:
    def __init__(self, log_path: Path | str | None = None):
        self._log_path = Path(log_path) if log_path else None

    @property
    def log_path(self) -> Path:
        # MAS_AUDIT_LOG moves the default log; the test suite sets it. Read at each use,
        # because some loggers are built at import time.
        return self._log_path or Path(os.environ.get("MAS_AUDIT_LOG") or DEFAULT_LOG)

    _MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB — rotate beyond this

    def _maybe_rotate(self) -> None:
        """Rename a log over _MAX_LOG_BYTES to audit.<UTC time>-<n>-<pid>.log.

        No file is ever overwritten. A rename that fails is tried at the next event.
        A rotation also deletes the rotated files that are older than _KEEP_ROTATED.
        """
        try:
            with _rotate_lock:
                if self.log_path.stat().st_size <= self._MAX_LOG_BYTES:
                    return
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                for n in range(1000):
                    target = self.log_path.with_name(
                        f"{self.log_path.stem}.{stamp}-{n:03d}-{os.getpid()}"
                        f"{self.log_path.suffix}")
                    if not target.exists():  # POSIX rename would replace it
                        self.log_path.rename(target)
                        self._delete_old_rotated()
                        return
        except FileNotFoundError:
            pass  # no log yet, or another process has just rotated it
        except OSError as exc:
            logger.debug("audit log not rotated: %s", exc)

    def _delete_old_rotated(self) -> None:
        """Delete this log's rotated files whose name is older than _KEEP_ROTATED.

        Only the exact name that _maybe_rotate gives, in the log's own folder. A file
        that cannot be deleted is left for the next rotation.
        """
        log = self.log_path
        rotated = re.compile(re.escape(log.stem) + r"\.([0-9]{8}T[0-9]{12}Z)-[0-9]{3}-[0-9]+"
                             + re.escape(log.suffix))
        oldest = datetime.now(timezone.utc) - _KEEP_ROTATED
        for path in log.parent.iterdir():
            match = rotated.fullmatch(path.name)
            if not match:
                continue
            try:
                stamp = datetime.strptime(match[1], "%Y%m%dT%H%M%S%fZ")
                if stamp.replace(tzinfo=timezone.utc) < oldest:
                    path.unlink()
            except (ValueError, OSError) as exc:  # no date, held, or already gone
                logger.debug("rotated audit log kept: %s", exc)

    def log(self, event: str, **kwargs) -> None:
        """Append a structured audit event.

        Never raises OSError: a log that stays blocked costs the event, not the
        governed write, and is reported on stderr once per outage. Until a write
        succeeds again each event is tried once, without waiting; that write also
        records how many events this process lost.
        """
        self._maybe_rotate()
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **kwargs,
        }
        path = self.log_path

        def block(item: dict) -> str:
            return yaml.dump(
                [item],
                default_flow_style=False,
                allow_unicode=True,
                sort_keys=False,
            )

        # Before the count is claimed: an event that YAML cannot represent raises here.
        line = block(entry)
        with _lost_lock:
            lost = _lost.pop(path, 0)
            down = path in _down
        if lost:
            line = block({"timestamp": entry["timestamp"],
                          "event": "audit_events_lost", "count": lost}) + line
        data = (line.rstrip() + "\n").replace("\n", os.linesep).encode(
            "utf-8", "backslashreplace")
        for wait in (*(() if down else _RETRY_WAITS), None):
            try:
                _append(path, data)
                with _lost_lock:
                    _down.discard(path)
                return
            except OSError as exc:
                if wait is not None:
                    time.sleep(wait)
                    continue
                with _lost_lock:
                    first = path not in _down
                    _down.add(path)
                    _lost[path] = _lost.get(path, 0) + lost + 1
                if first:
                    print(f"WARNING: audit events were not written to {path}: {exc}",
                          file=sys.stderr)

    def log_write(self, agent_id: str, field_path: str, project_id: str,
                  success: bool, reason: str = "") -> None:
        self.log(
            "state_write",
            agent_id=agent_id,
            field_path=field_path,
            project_id=project_id,
            success=success,
            reason=reason or None,
        )

    def log_violation(self, agent_id: str, field_path: str,
                      project_id: str, reason: str) -> None:
        self.log(
            "governance_violation",
            agent_id=agent_id,
            field_path=field_path,
            project_id=project_id,
            reason=reason,
        )

    def log_handoff(self, event: str, handoff_id: str, project_id: str,
                    from_agent: str, to_agent: str, **kwargs) -> None:
        self.log(
            event,
            handoff_id=handoff_id,
            project_id=project_id,
            from_agent=from_agent,
            to_agent=to_agent,
            **kwargs,
        )

    def log_phase_transition(self, project_id: str, from_phase: str,
                             to_phase: str) -> None:
        self.log(
            "phase_transition",
            project_id=project_id,
            from_phase=from_phase,
            to_phase=to_phase,
        )

    def log_error(self, project_id: str, error_type: str,
                  description: str, **kwargs) -> None:
        self.log(
            "error",
            project_id=project_id,
            error_type=error_type,
            description=description,
            **kwargs,
        )

    def log_human_escalation(self, project_id: str, reason: str) -> None:
        self.log(
            "human_escalation",
            project_id=project_id,
            reason=reason,
        )


# Module-level default logger
_default_logger: AuditLogger | None = None


def get_logger() -> AuditLogger:
    global _default_logger
    if _default_logger is None:
        _default_logger = AuditLogger()
    return _default_logger
