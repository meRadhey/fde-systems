"""Headless Chrome CDP auto-spawn bridge for services/life_ops."""

import subprocess
from typing import Callable, Optional

from net.cdp_client import CdpGatewayConfig


def ensure_headless_cdp(
    port: int = 9222,
    user_data_dir: Optional[str] = ".citc/cdp_life_ops",
    runner: Callable[..., object] = subprocess.Popen,
) -> object:
    """Spawn deterministic macOS headless Chrome on CDP port for life_ops."""
    return CdpGatewayConfig(port=port).spawn_headless_chrome(
        user_data_dir=user_data_dir,
        runner=runner,
    )
