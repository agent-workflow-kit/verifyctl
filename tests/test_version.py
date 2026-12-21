from importlib import metadata

import verifyctl


def test_version_matches_installed_metadata() -> None:
    assert verifyctl.__version__ == metadata.version("verifyctl")
