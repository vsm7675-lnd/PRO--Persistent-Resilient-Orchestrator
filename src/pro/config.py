"""ProConfig: pydantic-validated configuration loaded from YAML."""

import os
from typing import Optional

import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator

from pro.atomic_fs import safe_read


class LLMConfig(BaseModel):
    """Settings for the LLM provider used by runners."""

    provider: str
    model: str
    api_key_env: str = Field(
        ...,
        description=(
            "Name of the environment variable that holds the API key. "
            "The key itself is never stored in config."
        ),
    )


class SandboxConfig(BaseModel):
    """Settings for the sandbox container that runs each task."""

    image: str
    memory_limit: str
    cpu_limit: str
    timeout: int


class TokenConfig(BaseModel):
    """Settings controlling token usage and budget enforcement."""

    budget: int
    estimate_threshold: int
    hard_threshold: int

    @model_validator(mode="after")
    def check_thresholds(self):
        if self.estimate_threshold >= self.hard_threshold:
            raise ValueError("estimate_threshold must be < hard_threshold")
        if self.hard_threshold > self.budget:
            raise ValueError("hard_threshold must be <= budget")
        return self


class ProConfig(BaseModel):
    """Top-level project configuration loaded from a YAML file."""

    llm: LLMConfig
    sandbox: SandboxConfig
    tokens: TokenConfig


def load_config(path: str) -> ProConfig:
    """Load and validate ProConfig from a YAML file. Fails fast on bad YAML."""
    raw = safe_read(path)
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML in config file {path!r}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"Config file {path!r} did not contain a YAML mapping")
    try:
        return ProConfig(**data)
    except ValidationError as e:
        raise ValueError(f"Config validation failed for {path!r}: {e}") from e
