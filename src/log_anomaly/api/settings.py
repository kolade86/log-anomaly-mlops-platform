"""The API's settings, from environment variables (pydantic-settings).

MODEL_VERSION is required and must be a version number: the API serves one
explicitly assigned version, never an alias or "latest".
"""

from __future__ import annotations

from pydantic import Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class SettingsError(RuntimeError):
    """The settings are missing or invalid: the process can't start."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", protected_namespaces=())

    model_name: str = "log-anomaly-detector"
    model_version: str = Field(description="The registry version to serve, e.g. 1. Required.")

    # request limits
    max_body_bytes: int = Field(4 * 1024 * 1024, gt=0)
    max_groups: int = Field(500, gt=0)
    max_lines: int = Field(20_000, gt=0)  # per request, all groups together
    max_line_length: int = Field(2_048, gt=0)
    max_group_id_length: int = Field(128, gt=0)

    # loading: every failure is retried in the background, with exponential backoff
    # (load_retry_seconds, doubling, at most load_retry_max_seconds), until the assigned
    # version loads: in a new account the pin can be merged before training has
    # registered it. 0 attempts: no limit (the default); tests set a limit.
    load_attempts: int = Field(0, ge=0)
    load_retry_seconds: float = Field(5.0, ge=0)
    load_retry_max_seconds: float = Field(120.0, ge=0)

    # prediction capture to the object store (see capture.py); credentials come
    # from AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY, like any boto3 client
    capture_enabled: bool = False
    capture_bucket: str = "capture"
    capture_endpoint_url: str | None = None  # e.g. http://objectstore:8333
    capture_buffer_max: int = Field(20_000, gt=0)  # scored groups waiting, at most
    capture_batch_size: int = Field(500, gt=0)  # records per write, at most
    capture_flush_seconds: float = Field(10.0, gt=0)
    # the most CPU capture's feature parsing takes (it shares the GIL with requests)
    capture_cpu_share: float = Field(0.25, gt=0, le=1)

    # where the model is downloaded (a temporary folder below it, removed on exit)
    model_download_dir: str | None = None
    # baked into the image at build time
    git_sha: str = "unknown"

    @field_validator("model_version")
    @classmethod
    def _a_version_number(cls, value: str) -> str:
        value = value.strip()
        if not value.isdigit() or int(value) < 1:
            raise ValueError(
                f"must be a registry version number such as 1, not {value!r} "
                "(aliases and 'latest' are not served)"
            )
        return str(int(value))


def load_settings(**overrides) -> Settings:
    """Settings from the environment; a clear SettingsError if they're missing or invalid."""
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        problems = []
        for err in exc.errors():
            name = ".".join(str(p) for p in err["loc"]).upper()
            message = "is required" if err["type"] == "missing" else err["msg"]
            problems.append(f"{name} {message}")
        raise SettingsError(
            "invalid API settings: " + "; ".join(problems) + ". Set MODEL_VERSION to the "
            "registry version this process serves (e.g. MODEL_VERSION=1)."
        ) from None
