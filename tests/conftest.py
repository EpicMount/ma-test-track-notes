"""
Enable the server's test fixture.

`mass` gives a started server in dev mode, with this repository and the stand-ins for real
services in `fakes` as its local provider folders.
"""

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest

from music_assistant.mass import MusicAssistant
from music_assistant.testing import full_mass_context
from tests import REPOSITORY

pytest_plugins = ["music_assistant.testing"]


@pytest.fixture
async def mass(tmp_path: Path) -> AsyncGenerator[MusicAssistant]:
    """Start a server with the plugin and the stand-ins."""
    paths = [REPOSITORY, REPOSITORY / "tests" / "fakes"]
    async with full_mass_context(tmp_path, dev_providers_paths=paths) as server:
        yield server
