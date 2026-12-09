from pathlib import Path

from spyi_bot.app import main

REPO_CONFIG = Path(__file__).resolve().parents[1] / "config" / "settings.toml"


def test_config_only_prints_summary(tmp_path, capsys):
    assert main(["--config", str(REPO_CONFIG), "--config-only", "--database", str(tmp_path / "t.db")]) == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out and "SPYId_EQ" in out and "Config hash:" in out
    assert "schema v1" in out


def test_bad_config_exits_nonzero(tmp_path, capsys):
    bad = tmp_path / "settings.toml"
    bad.write_text(REPO_CONFIG.read_text(encoding="utf-8").replace("live_trading = false", "live_trading = true"),
                   encoding="utf-8")
    assert main(["--config", str(bad), "--config-only"]) == 2
    assert "CONFIG ERROR" in capsys.readouterr().err


def test_missing_credentials_exits_nonzero(tmp_path, capsys, monkeypatch):
    for k in ("T212_API_KEY", "T212_API_SECRET"):
        monkeypatch.delenv(k, raising=False)
    args = ["--config", str(REPO_CONFIG), "--env-file", str(tmp_path / ".env"), "--database", str(tmp_path / "t.db")]
    assert main(args) == 2
    assert "CREDENTIALS ERROR" in capsys.readouterr().err
