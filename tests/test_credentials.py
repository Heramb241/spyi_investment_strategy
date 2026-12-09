import pytest

from spyi_bot.credentials import CredentialsError, load_credentials

FAKE_KEY = "fake-key-123"
FAKE_SECRET = "fake-secret-456"
ENV_KEYS = ("T212_API_KEY", "T212_API_SECRET", "T212_ENV", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


def write_env(tmp_path, body: str):
    p = tmp_path / ".env"
    p.write_text(body, encoding="utf-8")
    return p


def test_loads_from_env_file_with_inline_comment(tmp_path):
    p = write_env(tmp_path, f"T212_API_KEY={FAKE_KEY}\nT212_API_SECRET={FAKE_SECRET}\nT212_ENV=demo   # note\n")
    c = load_credentials(p)
    assert c.t212_api_key.get_secret_value() == FAKE_KEY
    assert c.t212_env == "demo"
    assert c.t212_base_url == "https://demo.trading212.com/api/v0"
    assert c.telegram_configured is False


def test_defaults_to_live(tmp_path):
    c = load_credentials(write_env(tmp_path, f"T212_API_KEY={FAKE_KEY}\nT212_API_SECRET={FAKE_SECRET}\n"))
    assert c.t212_env == "live"


def test_secrets_never_in_repr_or_str(tmp_path):
    c = load_credentials(write_env(
        tmp_path,
        f"T212_API_KEY={FAKE_KEY}\nT212_API_SECRET={FAKE_SECRET}\nTELEGRAM_BOT_TOKEN=tok-789\n",
    ))
    for text in (repr(c), str(c), c.model_dump_json()):
        assert FAKE_KEY not in text and FAKE_SECRET not in text and "tok-789" not in text


def test_environment_overrides_file(tmp_path, monkeypatch):
    p = write_env(tmp_path, f"T212_API_KEY={FAKE_KEY}\nT212_API_SECRET={FAKE_SECRET}\n")
    monkeypatch.setenv("T212_API_KEY", "from-env")
    assert load_credentials(p).t212_api_key.get_secret_value() == "from-env"


def test_missing_secret_rejected(tmp_path):
    with pytest.raises(CredentialsError, match="T212_API_SECRET"):
        load_credentials(write_env(tmp_path, f"T212_API_KEY={FAKE_KEY}\n"))


def test_missing_file_rejected(tmp_path):
    with pytest.raises(CredentialsError, match="file not found"):
        load_credentials(tmp_path / ".env")


def test_bad_env_value_error_hides_secrets(tmp_path):
    p = write_env(tmp_path, f"T212_API_KEY={FAKE_KEY}\nT212_API_SECRET={FAKE_SECRET}\nT212_ENV=production\n")
    with pytest.raises(CredentialsError) as exc:
        load_credentials(p)
    assert "t212_env" in str(exc.value)
    assert FAKE_KEY not in str(exc.value) and FAKE_SECRET not in str(exc.value)
