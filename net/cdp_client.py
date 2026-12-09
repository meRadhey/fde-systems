import json
import subprocess
from typing import Callable, List, Optional


class CdpGatewayConfig:
    def __init__(self, port: int = 9222, host: str = "127.0.0.1"):
        self.port = port
        self.host = host

    @property
    def http_version_url(self) -> str:
        return f"http://{self.host}:{self.port}/json/version"

    @property
    def http_list_url(self) -> str:
        return f"http://{self.host}:{self.port}/json/list"

    def headless_chrome_command(self, user_data_dir: Optional[str] = None) -> List[str]:
        """Return deterministic macOS headless Chrome CLI command for CDP."""
        cmd = [
            "open",
            "-a",
            "Google Chrome",
            "--args",
            "--headless",
            f"--remote-debugging-port={self.port}",
        ]
        if user_data_dir:
            cmd.append(f"--user-data-dir={user_data_dir}")
        return cmd

    def spawn_headless_chrome(
        self,
        user_data_dir: Optional[str] = None,
        runner: Callable[..., object] = subprocess.Popen,
    ) -> object:
        """Spawn headless Chrome via injected runner (hermetic-test friendly)."""
        return runner(self.headless_chrome_command(user_data_dir=user_data_dir))
