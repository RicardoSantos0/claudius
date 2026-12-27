"""
Audit Logger
Appends structured events to audit.log.
All significant system events are recorded here.
"""

import logging
import os
import sys
import threading
import time

import yaml
from datetime import datetime, timezone
from pathlib import Path

from core.paths import mas_root
ROOT = mas_root()
DEFAULT_LOG = ROOT / "audit.log"
logger = logging.getLogger(__name__)

# Waits between the attempts on a log that another process holds, 0.37 s in all.
_RETRY_WAITS = (0.02, 0.05, 0.1, 0.2)
_rotate_lock = threading.Lock()
_warned = False


def _append(path: Path, data: bytes) -> None:
    """Add data at the end of the file in one operation, so that writers cannot overlap.

    Windows emulates append mode by seeking and then writing, which loses lines when
    several processes write. A handle that may only append does not.
    """
    if os.name == "nt":
        import _winapi

        # FILE_APPEND_DATA; share read and write, as open() does; OPEN_ALWAYS;
        # FILE_ATTRIBUTE_NORMAL.
        handle = _winapi.CreateFile(str(path), 0x4, 0x3, 0, 4, 0x80, 0)
        try:
            _winapi.WriteFile(handle, data)
        finally:
            _winapi.CloseHandle(handle)
    else:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)


class AuditLogger:
    def __init__(self, log_path: Path | None = None):
        self._log_path = log_path

    @property
    def log_path(self) -> Path:
        # MAS_AUDIT_LOG moves the default log; the test suite sets it. Read at each use,
        # because some loggers are built at import time.
        return self._log_path or Path(os.environ.get("MAS_AUDIT_LOG") or DEFAULT_LOG)

    _MAX_LOG_BYTES = 5 * 1024 * 1024  # 5 MB — rotate beyond this

    def _maybe_rotate(self) -> None:
        """Rename a log over _MAX_LOG_BYTES to audit.<UTC time>-<n>-<pid>.log.

        No file is ever overwritten. A rename that fails is tried at the next event.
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
                        return
        except FileNotFoundError:
            pass  # no log yet, or another process has just rotated it
        except OSError as exc:
            logger.debug("audit log not rotated: %s", exc)

    def log(self, event: str, **kwargs) -> None:
        """Append a structured audit event.

        Never raises OSError: a log that stays blocked costs the event, not the
        governed write, and is reported once per process on stderr.
        """
        self._maybe_rotate()
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **kwargs,
        }
        line = yaml.dump(
            [entry],
            default_flow_style=False,
            allow_unicode=True,
            sort_keys=False,
        ).rstrip()
        data = (line + "\n").replace("\n", os.linesep).encode("utf-8", "backslashreplace")
        for wait in (*_RETRY_WAITS, None):
            try:
                _append(self.log_path, data)
                return
            except OSError as exc:
                if wait is not None:
                    time.sleep(wait)
                    continue
                global _warned
                if not _warned:
                    _warned = True
                    print(f"WARNING: audit events were not written to {self.log_path}: {exc}",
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
