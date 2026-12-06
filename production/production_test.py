import os
from production.launchd_manager import load_port_registry

def test_load_port_registry():
    dir_path = os.path.dirname(os.path.abspath(__file__))
    reg_path = os.path.join(dir_path, "port_registry.json")
    data = load_port_registry(reg_path)
    assert "ports" in data
    assert "9222" in data["ports"]
    assert data["ports"]["9222"]["service"] == "cdp_chrome_gateway"
