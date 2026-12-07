import hashlib
import subprocess
import os

def compute_workspace_hash(workspace_dir: str) -> str:
    """Computes a deterministic hash of git-tracked files in the workspace."""
    try:
        res = subprocess.run(
            ["git", "-C", workspace_dir, "ls-files", "-s"],
            capture_output=True,
            text=True,
            check=True
        )
        return hashlib.sha256(res.stdout.encode("utf-8")).hexdigest()[:8]
    except Exception:
        # Fallback for non-git or error state
        return "00000000"
