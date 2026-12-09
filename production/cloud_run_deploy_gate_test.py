"""Hermetic unit tests for production.cloud_run_deploy_gate."""

import pytest
from pydantic import ValidationError

from production.cloud_run_deploy_gate import (
    CloudRunFreeTierSpec,
    build_free_tier_deploy_cmd,
    build_revision_rollback_cmd,
)


def test_free_tier_spec_rejects_paid_scaling() -> None:
    with pytest.raises(ValidationError):
        CloudRunFreeTierSpec(service="botmart-fixer", project="p1", min_instances=1)
    with pytest.raises(ValidationError):
        CloudRunFreeTierSpec(service="botmart-fixer", project="p1", max_instances=5)


def test_build_free_tier_deploy_and_rollback_cmds() -> None:
    spec = CloudRunFreeTierSpec(service="botmart-fixer", project="gen-lang-client-0538492463")
    deploy_cmd = build_free_tier_deploy_cmd(spec, "gcr.io/p1/botmart-fixer:v1")
    assert "--min-instances=0" in deploy_cmd
    assert "--max-instances=1" in deploy_cmd

    rb_cmd = build_revision_rollback_cmd(spec, "botmart-fixer-00001-abc")
    assert "--to-revisions=botmart-fixer-00001-abc=100" in rb_cmd
