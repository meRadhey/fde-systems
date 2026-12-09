"""Deterministic Cloud Run free-tier deploy & revision rollback gate."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class CloudRunFreeTierSpec(BaseModel):
    """Enforces GCP Always Free Cloud Run limits (min=0, max=1)."""

    model_config = ConfigDict(extra="forbid")

    service: str = Field(..., min_length=1)
    project: str = Field(..., min_length=1)
    region: str = Field(default="asia-south1", min_length=1)
    min_instances: int = Field(default=0, ge=0, le=0)
    max_instances: int = Field(default=1, ge=1, le=1)
    cpu: str = Field(default="1")
    memory: str = Field(default="512Mi")


def build_free_tier_deploy_cmd(spec: CloudRunFreeTierSpec, image_uri: str) -> list[str]:
    """Builds a deterministic gcloud run deploy command capped to free-tier limits."""
    return [
        "gcloud",
        "run",
        "deploy",
        spec.service,
        f"--project={spec.project}",
        f"--region={spec.region}",
        f"--image={image_uri}",
        f"--min-instances={spec.min_instances}",
        f"--max-instances={spec.max_instances}",
        f"--cpu={spec.cpu}",
        f"--memory={spec.memory}",
        "--quiet",
    ]


def build_revision_rollback_cmd(spec: CloudRunFreeTierSpec, target_revision: str) -> list[str]:
    """Builds a 0-second Cloud Run traffic-split rollback command."""
    return [
        "gcloud",
        "run",
        "services",
        "update-traffic",
        spec.service,
        f"--project={spec.project}",
        f"--region={spec.region}",
        f"--to-revisions={target_revision}=100",
        "--quiet",
    ]
