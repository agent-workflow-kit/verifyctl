import os
import sys

import pytest

from verifyctl.cli import main
from verifyctl.gateway import SubprocessGateway


def test_nothing_is_implemented_and_that_is_not_success(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no command is implemented" in captured.err


def test_module_is_runnable() -> None:
    done = SubprocessGateway().run((sys.executable, "-m", "verifyctl"), env=os.environ, timeout=60)
    assert done.returncode == 2
