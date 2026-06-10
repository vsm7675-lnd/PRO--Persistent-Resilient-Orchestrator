"""Tests for pro.config."""

import os

import pytest

from pro.config import LLMConfig, ProConfig, SandboxConfig, TokenConfig, load_config


VALID_YAML = """
llm:
  provider: openai
  model: gpt-4o-mini
  api_key_env: OPENAI_API_KEY
sandbox:
  image: python:3.11-slim
  memory_limit: 512m
  cpu_limit: "1.0"
  timeout: 300
tokens:
  budget: 1000000
  estimate_threshold: 200000
  hard_threshold: 900000
"""


def _write(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def test_load_valid_config(tmp_path):
    """A valid YAML file should load into a fully validated ProConfig."""
    path = str(tmp_path / "config.yaml")
    _write(path, VALID_YAML)

    cfg = load_config(path)
    assert isinstance(cfg, ProConfig)
    assert isinstance(cfg.llm, LLMConfig)
    assert cfg.llm.provider == "openai"
    assert cfg.llm.model == "gpt-4o-mini"
    assert cfg.llm.api_key_env == "OPENAI_API_KEY"
    assert isinstance(cfg.sandbox, SandboxConfig)
    assert cfg.sandbox.image == "python:3.11-slim"
    assert cfg.sandbox.timeout == 300
    assert isinstance(cfg.tokens, TokenConfig)
    assert cfg.tokens.budget == 1000000


def test_api_key_is_never_the_actual_key(tmp_path):
    """api_key_env must hold the env var NAME, not the key value itself."""
    path = str(tmp_path / "config.yaml")
    _write(path, VALID_YAML)

    cfg = load_config(path)
    # The literal API key must not appear in the model's repr
    assert "sk-" not in repr(cfg)
    # And the api_key_env field is a short identifier, not a long opaque string
    assert len(cfg.llm.api_key_env) < 64
    assert cfg.llm.api_key_env.isupper() or "_" in cfg.llm.api_key_env


def test_invalid_yaml_raises(tmp_path):
    """Malformed YAML must raise a clear error from load_config."""
    path = str(tmp_path / "bad.yaml")
    _write(path, "llm: : :\n  not: valid: yaml: [unterminated")
    with pytest.raises(Exception):
        load_config(path)


def test_missing_required_field_raises(tmp_path):
    """Required nested fields must be present; otherwise validation fails."""
    # Missing the entire 'tokens' block
    path = str(tmp_path / "no_tokens.yaml")
    _write(
        path,
        """
llm:
  provider: openai
  model: gpt-4o-mini
  api_key_env: OPENAI_API_KEY
sandbox:
  image: python:3.11-slim
  memory_limit: 512m
  cpu_limit: "1.0"
  timeout: 300
""",
    )
    with pytest.raises(Exception):
        load_config(path)

    # Missing api_key_env specifically
    path = str(tmp_path / "no_key.yaml")
    _write(
        path,
        """
llm:
  provider: openai
  model: gpt-4o-mini
sandbox:
  image: python:3.11-slim
  memory_limit: 512m
  cpu_limit: "1.0"
  timeout: 300
tokens:
  budget: 1
  estimate_threshold: 1
  hard_threshold: 1
""",
    )
    with pytest.raises(Exception):
        load_config(path)
