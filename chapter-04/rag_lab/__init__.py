"""LlamaIndex hybrid-retrieval lab for the login_demo session materials."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# On Windows, CPython ignores the libc permission bits passed to os.mkdir.
# This Windows sandbox turns those bits into a deny-write ACL, which makes
# tempfile.mkdtemp(..., mode=0o700) unusable for model downloads.  Stripping
# the ignored mode argument restores normal Windows semantics.
if os.name == "nt":
    _original_mkdir = os.mkdir

    def _windows_mkdir(path, mode=0o777, *, dir_fd=None):
        if dir_fd is None:
            return _original_mkdir(path)
        return _original_mkdir(path, mode, dir_fd=dir_fd)

    os.mkdir = _windows_mkdir

CHAPTER_DIR = Path(__file__).resolve().parents[1]
DEPS_DIR = CHAPTER_DIR / ".deps"
if DEPS_DIR.is_dir() and str(DEPS_DIR) not in sys.path:
    # Local dependencies win over older global packages in this workspace.
    sys.path.insert(0, str(DEPS_DIR))

# The host can reach the Hugging Face mirror in this environment.  A caller
# with direct Hugging Face access can simply set HF_ENDPOINT itself.
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_VERBOSITY", "error")
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
