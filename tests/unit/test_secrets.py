"""Tests for pro.secrets."""

import os

import pytest

from pro import secrets as secrets_mod
from pro.secrets import (
    ALLOWED_SECRET_KEYS,
    SecretsError,
    load,
    mask,
    scrub_dict,
)


SAMPLE_KEY = "sk-THIS-IS-A-SECRET-VALUE-12345"
SAMPLE_OTHER = "tkn-ANOTHER-SECRET-67890"


@pytest.fixture
def env_with_secrets(monkeypatch):
    """Put two well-known secrets into the env for the duration of a test."""
    monkeypatch.setenv("OPENAI_API_KEY", SAMPLE_KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SAMPLE_OTHER)
    yield monkeypatch


def test_load_secret_from_env(env_with_secrets):
    """load() must return the env value for an allowed key."""
    assert load("OPENAI_API_KEY") == SAMPLE_KEY
    assert load("ANTHROPIC_API_KEY") == SAMPLE_OTHER


def test_load_rejects_unknown_key(env_with_secrets, monkeypatch):
    """load() must refuse any key that isn't in ALLOWED_SECRET_KEYS."""
    monkeypatch.setenv("MY_RANDOM_KEY", "leak-me")
    with pytest.raises(SecretsError):
        load("MY_RANDOM_KEY")


def test_load_rejects_missing_secret(env_with_secrets, monkeypatch):
    """load() must raise if an allowed key isn't set in the environment."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(SecretsError):
        load("GOOGLE_API_KEY")


def test_mask_in_string(env_with_secrets):
    """mask() must replace any loaded secret with *** when it appears in text."""
    text = f"using {SAMPLE_KEY} for the run"
    out = mask(text)
    assert SAMPLE_KEY not in out
    assert "***" in out
    # Non-secret text is preserved
    assert "for the run" in out


def test_mask_handles_multiple_secrets(env_with_secrets):
    """mask() must scrub every loaded secret, not just the first one."""
    text = f"openai={SAMPLE_KEY} anthropic={SAMPLE_OTHER}"
    out = mask(text)
    assert SAMPLE_KEY not in out
    assert SAMPLE_OTHER not in out


def test_mask_does_not_touch_non_secret_strings(env_with_secrets):
    """mask() should leave ordinary text alone."""
    text = "nothing sensitive here, just numbers 1234"
    assert mask(text) == text


def test_scrub_dict_masks_top_level_secrets(env_with_secrets):
    """scrub_dict masks values for keys that look like secrets."""
    data = {
        "api_key": SAMPLE_KEY,
        "status": "EXECUTING",
    }
    out = scrub_dict(data)
    assert out["api_key"] == "***"
    assert out["status"] == "EXECUTING"


def test_scrub_dict_recurses(env_with_secrets):
    """scrub_dict walks nested dicts and lists."""
    data = {
        "status": "EXECUTING",
        "child": {
            "token": SAMPLE_KEY,
            "safe": "ok",
        },
        "items": [
            {"password": SAMPLE_OTHER, "id": 1},
            {"name": "plain"},
        ],
    }
    out = scrub_dict(data)
    assert out["status"] == "EXECUTING"
    assert out["child"]["token"] == "***"
    assert out["child"]["safe"] == "ok"
    assert out["items"][0]["password"] == "***"
    assert out["items"][0]["id"] == 1
    assert out["items"][1]["name"] == "plain"


def test_scrub_dict_never_returns_raw_secrets(env_with_secrets):
    """No matter the input shape, scrub_dict output must never contain a raw secret."""
    data = {
        "api_key": SAMPLE_KEY,
        "child": {"bearer": SAMPLE_OTHER, "client_secret": SAMPLE_KEY},
        "log": f"connecting with {SAMPLE_KEY}",
    }
    out = scrub_dict(data)
    serialized = repr(out)
    assert SAMPLE_KEY not in serialized
    assert SAMPLE_OTHER not in serialized


def test_scrub_dict_rejects_non_dict():
    """scrub_dict should refuse non-dict input to avoid accidental misuse."""
    with pytest.raises(TypeError):
        scrub_dict(["not", "a", "dict"])  # type: ignore[arg-type]


def test_secrets_never_persisted_to_disk(env_with_secrets, tmp_path):
    """Reading secrets via load() must not write anything to disk."""
    import os
    import glob

    store_dir = tmp_path / "scratch"
    store_dir.mkdir()
    cwd = os.getcwd()
    os.chdir(str(store_dir))
    try:
        _ = load("OPENAI_API_KEY")
        _ = mask(f"prefix {SAMPLE_KEY} suffix")
        _ = scrub_dict({"api_key": SAMPLE_KEY, "ok": 1})
        files = glob.glob(str(store_dir / "**" / "*"), recursive=True)
        # No new files should have been created in our scratch dir.
        for f in files:
            assert not os.path.isfile(f) or os.path.getsize(f) == 0
    finally:
        os.chdir(cwd)
