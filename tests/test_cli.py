import pytest

from nix_apify import __version__, cli
from nix_apify.errors import EXIT_COST, HarnessError


def test_version_flag(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_harness_error_maps_to_its_exit_code(monkeypatch, capsys):
    def boom(_argv=None):
        raise HarnessError(EXIT_COST, "over the cap")

    monkeypatch.setattr(cli, "build_parser", lambda *_: type("P", (), {"parse_args": staticmethod(boom)})())
    assert cli.main([]) == EXIT_COST
    assert "over the cap" in capsys.readouterr().err
