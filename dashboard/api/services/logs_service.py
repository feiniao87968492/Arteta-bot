import os
from typing import Dict, List

from plugins.arteta_agent.developer_logs import _directory_fd, controlled_file_stat, read_log_tail, require_local_controlled_path
from plugins.arteta_agent.developer_tools import redact_operational_text


MAX_LOG_TAIL_LINES = 500
MAX_LOG_ENTRIES = 200
MAX_LOG_SCAN_ENTRIES = 1000


class LogsUnavailable(OSError):
    pass

class LogsService:
    def __init__(self, logs_dir: str):
        self.logs_dir = os.path.abspath(logs_dir)

    def _resolve(self, name: str) -> str:
        if not name or name != os.path.basename(name) or any(char in name for char in ("/", "\\", ":")):
            raise ValueError("path not allowed")
        if not name.startswith(("arteta_bot", "dashboard_audit")):
            raise ValueError("path not allowed")
        target = os.path.abspath(os.path.join(self.logs_dir, name))
        if target != self.logs_dir and not target.startswith(self.logs_dir + os.sep):
            raise ValueError("path not allowed")
        return target

    def list_logs(self) -> List[Dict[str, object]]:
        logs = []
        try:
            require_local_controlled_path(self.logs_dir)
        except (OSError, ValueError) as exc:
            raise LogsUnavailable("log storage unavailable") from exc
        try:
            with _directory_fd(self.logs_dir) as descriptor:
                source = self.logs_dir if os.name == "nt" else descriptor
                with os.scandir(source) as entries:
                    names = []
                    for index, entry in enumerate(entries):
                        if entry.name.startswith(("arteta_bot", "dashboard_audit")):
                            names.append(entry.name)
                        if len(names) >= MAX_LOG_ENTRIES:
                            break
                        if index + 1 >= MAX_LOG_SCAN_ENTRIES:
                            break
        except (OSError, ValueError) as exc:
            raise LogsUnavailable("log storage unavailable") from exc
        for name in sorted(names):
            try:
                info = controlled_file_stat(self.logs_dir, name)
            except ValueError:
                continue
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise LogsUnavailable("log storage unavailable") from exc
            logs.append({"name": name, "size": info.st_size, "mtime": info.st_mtime})
        return logs

    def tail(self, name: str, limit: int = 200) -> List[str]:
        self._resolve(name)
        try:
            require_local_controlled_path(self.logs_dir)
        except (OSError, ValueError) as exc:
            raise LogsUnavailable("log storage unavailable") from exc
        if not os.path.isdir(self.logs_dir):
            raise LogsUnavailable("log storage unavailable")
        try:
            lines = read_log_tail(self.logs_dir, name, max(1, min(int(limit or 200), MAX_LOG_TAIL_LINES)))
            return [redact_operational_text(line) for line in lines]
        except FileNotFoundError:
            if not os.path.isdir(self.logs_dir):
                raise LogsUnavailable("log storage unavailable")
            return []
        except ValueError:
            raise
        except OSError as exc:
            raise LogsUnavailable("log storage unavailable") from exc
