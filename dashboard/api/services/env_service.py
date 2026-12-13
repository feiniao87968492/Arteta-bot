import os
import re
import stat
import tempfile
from typing import Dict, List

from plugins.arteta_agent.developer_logs import read_controlled_file


MAX_ENV_FILE_BYTES = 1024 * 1024


class EnvService:
    def __init__(self, env_file: str, whitelist: List[str], allow_linked: bool = True):
        self.env_file = env_file
        self.whitelist = list(whitelist)
        self.allow_linked = allow_linked

    def _read_lines(self) -> List[str]:
        text = self.read_text()
        return text.splitlines()

    def read_text(self) -> str:
        if not self.allow_linked:
            try:
                return read_controlled_file(self.env_file, MAX_ENV_FILE_BYTES).decode("utf-8")
            except FileNotFoundError:
                return ""
        path = os.path.realpath(self.env_file) if self.allow_linked else self.env_file
        try:
            expected = os.lstat(path)
        except FileNotFoundError:
            return ""
        if not stat.S_ISREG(expected.st_mode) or getattr(expected, "st_file_attributes", 0) & 0x400:
            raise ValueError("environment file must be a regular file")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode) or getattr(opened, "st_file_attributes", 0) & 0x400:
                raise ValueError("environment file must be a regular file")
            if expected.st_dev != opened.st_dev or expected.st_ino != opened.st_ino:
                raise ValueError("environment file changed while opening")
            if opened.st_size > MAX_ENV_FILE_BYTES:
                raise ValueError("environment file exceeds size limit")
            chunks = []
            remaining = MAX_ENV_FILE_BYTES + 1
            while remaining:
                chunk = os.read(descriptor, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            if len(data) > MAX_ENV_FILE_BYTES:
                raise ValueError("environment file exceeds size limit")
            return data.decode("utf-8")
        finally:
            os.close(descriptor)

    def _parse(self) -> Dict[str, str]:
        values = {}
        for line in self._read_lines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
        return values

    def _mask(self, value: str) -> str:
        if not value:
            return ""
        if len(value) <= 8:
            return value[:2] + "****"
        return value[:3] + "****" + value[-4:]

    def _should_mask(self, key: str) -> bool:
        upper_key = key.upper()
        return any(secret_part in upper_key for secret_part in ["KEY", "TOKEN", "SECRET", "PASSWORD"])

    def _display_value(self, key: str, value: str) -> str:
        if self._should_mask(key):
            return self._mask(value)
        return value

    def get(self, key: str) -> str:
        if key not in self.whitelist:
            raise ValueError("key not allowed")
        return self._parse().get(key, "")

    def check_effective(self, key: str) -> Dict[str, object]:
        if key not in self.whitelist:
            raise ValueError("key not allowed")
        file_value = self._parse().get(key, "")
        runtime_value = os.environ.get(key, "")
        return {
            "name": key,
            "exists": bool(file_value),
            "file_value": self._display_value(key, file_value),
            "runtime_value": self._display_value(key, runtime_value),
            "runtime_exists": bool(runtime_value),
            "effective": file_value == runtime_value,
            "requires_bot_restart": True,
            "note": "Dashboard API runtime is synced immediately; the QQ bot process reads this setting on restart.",
        }

    def list_masked(self) -> List[Dict[str, object]]:
        values = self._parse()
        return [
            {"name": key, "exists": bool(values.get(key)), "masked": self._display_value(key, values.get(key, ""))}
            for key in self.whitelist
        ]

    def update(self, key: str, value: str) -> None:
        if key not in self.whitelist:
            raise ValueError("key not allowed")
        lines = self._read_lines()
        new_line = key + "=" + value
        replaced = False
        output = []
        for line in lines:
            if line.strip().startswith(key + "="):
                output.append(new_line)
                replaced = True
            else:
                output.append(line)
        if not replaced:
            output.append(new_line)
        parent = os.path.dirname(self.env_file)
        if parent and not os.path.exists(parent):
            os.makedirs(parent)
        with open(self.env_file, "w", encoding="utf-8") as f:
            f.write("\n".join(output) + "\n")
        os.environ[key] = value

    def write_text_atomic(self, content: str) -> None:
        """Replace the environment file without exposing a partial configuration."""
        parent = os.path.dirname(os.path.abspath(self.env_file))
        if not os.path.exists(parent):
            os.makedirs(parent)
        temp_path = ""
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                newline="",
                dir=parent,
                prefix=".env.",
                suffix=".tmp",
                delete=False,
            ) as f:
                temp_path = f.name
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, self.env_file)
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)

    def replace_values_atomic(self, values: Dict[str, str]) -> None:
        """Replace exact environment assignments while preserving other lines."""
        ordered_values = {str(key): str(value) for key, value in values.items()}
        if not ordered_values:
            return
        pattern = re.compile(r"^(\s*)([A-Za-z_][A-Za-z0-9_]*)\s*=")
        output = []
        replaced = set()
        for line in self.read_text().splitlines(True):
            match = pattern.match(line)
            key = match.group(2) if match else ""
            if key in ordered_values:
                remainder = line[match.end():]
                comment = re.search(r"(\s+#.*?)(?:\r?\n)?$", remainder)
                suffix = comment.group(1) if comment else ""
                newline = "\r\n" if line.endswith("\r\n") else "\n"
                output.append(key + "=" + ordered_values[key] + suffix + newline)
                replaced.add(key)
            else:
                output.append(line)
        for key, value in ordered_values.items():
            if key not in replaced:
                if output and not output[-1].endswith("\n"):
                    output[-1] += "\n"
                output.append(key + "=" + value + "\n")
        self.write_text_atomic("".join(output))
