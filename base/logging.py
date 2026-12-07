import json
import sys
import time

def log_event(event_type: str, data: dict):
    """Outputs a single-line deterministic JSON telemetry event."""
    payload = {
        "timestamp_unix": time.time(),
        "type": event_type,
        "data": data,
    }
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()
