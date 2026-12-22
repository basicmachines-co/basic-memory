"""No test may reach the developer's own Basic Memory configuration."""

import os
import sys
from pathlib import Path

import pytest

from basic_memory.config import ConfigManager


@pytest.mark.skipif(sys.platform == "win32", reason="pwd is POSIX-only")
def test_default_config_is_not_the_real_users():
    """Uses no config fixture on purpose: that is how a test reached a real database."""
    import pwd

    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    manager = ConfigManager()

    assert manager.config_dir != real_home / ".basic-memory"
    assert not manager.config_file.exists()
    assert manager.config.database_url is None
