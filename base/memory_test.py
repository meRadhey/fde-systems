import os
import tempfile
from base.memory import compute_workspace_hash
from base.locks import file_lock

def test_compute_workspace_hash():
    # Test on current directory
    current_dir = os.path.dirname(os.path.abspath(__file__))
    h = compute_workspace_hash(current_dir)
    assert isinstance(h, str)
    assert len(h) == 8

def test_file_lock():
    with tempfile.NamedTemporaryFile() as tf:
        with file_lock(tf.name):
            assert os.path.exists(tf.name)
