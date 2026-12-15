"""Shared test setup.

The environment must be set before ``keepstack`` is first imported, because
``keepstack.config`` reads it at import time. test_core.py does the same for
itself; setting it here as well keeps the API tests independent of module
collection order.
"""
import os
import tempfile

os.environ.setdefault("KEEPSTACK_DATA_DIR", tempfile.mkdtemp(prefix="keepstack-test-"))
os.environ["KEEPSTACK_AI_ENABLED"] = "false"
