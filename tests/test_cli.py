from merge_coordinator.cli import main


def test_no_command_prints_help_and_fails(capsys) -> None:
    assert main([]) == 1
    assert "mergecoord" in capsys.readouterr().out
