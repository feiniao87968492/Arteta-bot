import os
from typing import Dict, List

from plugins.arteta_agent.developer_logs import read_log_tail


MAX_LOG_TAIL_LINES = 500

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
        if not os.path.isdir(self.logs_dir):
            return []
        logs = []
        for name in sorted(os.listdir(self.logs_dir)):
            if not name.startswith("arteta_bot") and not name.startswith("dashboard_audit"):
                continue
            full = os.path.join(self.logs_dir, name)
            if os.path.isfile(full):
                logs.append({"name": name, "size": os.path.getsize(full), "mtime": os.path.getmtime(full)})
        return logs

    def tail(self, name: str, limit: int = 200) -> List[str]:
        self._resolve(name)
        try:
            return read_log_tail(self.logs_dir, name, max(1, min(int(limit or 200), MAX_LOG_TAIL_LINES)))
        except FileNotFoundError:
            return []
        except OSError:
            raise ValueError("log file unavailable")
