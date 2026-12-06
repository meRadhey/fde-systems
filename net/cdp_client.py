import json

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
