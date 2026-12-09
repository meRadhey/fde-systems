from net.cdp_client import CdpGatewayConfig
from net.http_fetch import build_request

def test_cdp_gateway_config():
    cfg = CdpGatewayConfig(port=9222)
    assert cfg.http_version_url == "http://127.0.0.1:9222/json/version"
    assert cfg.http_list_url == "http://127.0.0.1:9222/json/list"

def test_build_request():
    req = build_request("http://localhost:8000/api", {"X-Test": "1"})
    assert req.get_header("X-test") == "1"


def test_cdp_headless_chrome_command_and_spawn():
    cfg = CdpGatewayConfig(port=9222)
    cmd = cfg.headless_chrome_command(user_data_dir="/tmp/cdp_profile")
    assert cmd == [
        "open",
        "-a",
        "Google Chrome",
        "--args",
        "--headless",
        "--remote-debugging-port=9222",
        "--user-data-dir=/tmp/cdp_profile",
    ]
    captured = []
    cfg.spawn_headless_chrome(runner=lambda c: captured.append(c))
    assert captured == [[
        "open",
        "-a",
        "Google Chrome",
        "--args",
        "--headless",
        "--remote-debugging-port=9222",
    ]]
