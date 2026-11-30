"""Keep pytest's temp root out of any Hermes home.

Importing a core entry module (``agent.conversation_loop`` pulls in ``hermes_bootstrap``) points TMPDIR at
``<HERMES_HOME>/cache/scratch`` when no temp variable is set, as on GitHub's Linux runners. A ``tmp_path`` inside
``~/.hermes`` then reads as a profile of the real install, so tests that build their own install root see the
wrong one. Core's own test conftest strips the same export. Pin the system default before collection instead.
"""
import os
import tempfile

if not any(os.environ.get(name, "").strip() for name in ("TMPDIR", "TMP", "TEMP")):
    os.environ["TMPDIR"] = tempfile.gettempdir()
