"""Request and response bodies.

A request carries groups of raw log lines; each group is scored as one unit
(for HDFS a group is a block; for Kubernetes logs, a time window). The limits
that depend on settings (counts, lengths) are checked in the app.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Source = Literal["hdfs_replay", "k8s_live"]


class Group(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, description="The group's ID; for HDFS, the block ID.")
    lines: list[str] = Field(min_length=1, description="Raw log lines, in order.")


class DetectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Source = Field(description="Where the traffic comes from.")
    groups: list[Group] = Field(min_length=1)


class GroupResult(BaseModel):
    id: str
    score: float = Field(description="Higher is more anomalous.")
    is_anomaly: bool = Field(description="score above the model's threshold")
    unknown_lines: int = Field(description="lines that matched no known template")
    n_lines: int


class DetectResponse(BaseModel):
    model_name: str
    model_version: str
    request_id: str
    groups: list[GroupResult]

    model_config = ConfigDict(protected_namespaces=())
