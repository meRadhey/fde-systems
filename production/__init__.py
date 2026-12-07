"""production package: SRE daemons, launchd management, and port registry."""


def __getattr__(name: str):
    if name in (
        "evaluate_test_flakiness",
        "calculate_adjacent_flip_rate",
        "auto_quarantine_flaky_tests",
        "QuarantineManifestEntry",
        "TestRunRecord",
    ):
        import production.flake_quarantine as _fq

        return getattr(_fq, name)
    if name in (
        "evaluate_error_budget",
        "calculate_burn_rate",
        "ErrorBudgetReport",
        "WindowTelemetry",
    ):
        import production.error_budget as _eb

        return getattr(_eb, name)
    if name in (
        "evaluate_canary",
        "evaluate_metric",
        "mann_whitney_u_test",
        "CanaryVerdictReport",
        "MetricEvaluation",
    ):
        import production.canary_metrics as _cm

        return getattr(_cm, name)
    if name in (
        "evaluate_postmortem_gate",
        "sign_ledger",
        "verify_ledger_signature",
        "PostmortemGateReport",
        "ActionItem",
    ):
        import production.postmortem_gate as _pg

        return getattr(_pg, name)
    if name in (
        "evaluate_agent_sandbox_gate",
        "generate_approver_token",
        "verify_approver_token",
        "AgentSandboxReport",
        "is_protected_file",
    ):
        import production.agent_sandbox_gate as _asg

        return getattr(_asg, name)
    if name in (
        "calculate_rejection_probability",
        "should_client_throttle",
        "evaluate_server_load_shedding",
        "evaluate_load_shedder",
        "CriticalityTier",
        "ServerUtilization",
        "LoadShedderReport",
    ):
        import production.load_shedder as _ls

        return getattr(_ls, name)
    if name in (
        "evaluate_circuit_breaker",
        "load_state_json",
        "CircuitState",
        "CircuitBreakerConfig",
        "CircuitBreakerSnapshot",
        "CircuitBreakerEvaluation",
    ):
        import production.circuit_breaker as _cb

        return getattr(_cb, name)
    if name in (
        "evaluate_rollback_gate",
        "SchemaMutationType",
        "ReleaseRecord",
        "MigrationStep",
        "RollbackGateReport",
    ):
        import production.rollback_controller as _rc

        return getattr(_rc, name)
    if name in (
        "run_presubmit_pipeline",
        "PresubmitReport",
        "GateResult",
        "compute_gate_integrity_hash",
        "load_cl_bundle",
        "evaluate_gate_pipeline",
        "MasterGateVerdict",
    ):
        import production.gate_runner as _gr

        return getattr(_gr, name)
    if name in (
        "compute_session_cost",
        "record_turn_usage",
        "append_turn_usage",
        "audit_ledger_integrity",
        "resolve_model_tier",
        "SessionCostReport",
        "TurnUsageEntry",
    ):
        import production.session_cost as _sc

        return getattr(_sc, name)
    if name in (
        "dispatch_metascuba_alert",
        "build_metascuba_payload",
        "compute_dedup_key",
        "MetaScubaAlertReceipt",
    ):
        import production.metascuba_alert as _ma

        return getattr(_ma, name)
    if name in (
        "evaluate_golden_suite",
        "evaluate_single_case",
        "validate_trajectory_steps",
        "compute_turn_cost",
        "EvalHarnessReport",
        "EvalCaseResult",
        "TrajectoryValidationResult",
    ):
        import production.eval_harness as _eh

        return getattr(_eh, name)
    if name in (
        "evaluate_queue_capacity",
        "evaluate_deadline_hop",
        "evaluate_lock_ordering",
        "evaluate_metric_labels",
        "evaluate_runtime_guards_suite",
        "QueueCapacitySpec",
        "DeadlineHopSpec",
        "LockOrderSpec",
        "MetricLabelsSpec",
        "RuntimeGuardReceipt",
    ):
        import production.runtime_guards as _rg

        return getattr(_rg, name)
    if name in (
        "run_rto_rpo_drill",
        "compute_sha256",
        "atomic_write",
        "RtoRpoSpec",
        "RtoRpoReceipt",
    ):
        import production.rto_rpo_drill as _rrd

        return getattr(_rrd, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "evaluate_test_flakiness",
    "calculate_adjacent_flip_rate",
    "auto_quarantine_flaky_tests",
    "QuarantineManifestEntry",
    "TestRunRecord",
    "evaluate_error_budget",
    "calculate_burn_rate",
    "ErrorBudgetReport",
    "WindowTelemetry",
    "evaluate_canary",
    "evaluate_metric",
    "mann_whitney_u_test",
    "CanaryVerdictReport",
    "MetricEvaluation",
    "evaluate_postmortem_gate",
    "sign_ledger",
    "verify_ledger_signature",
    "PostmortemGateReport",
    "ActionItem",
    "evaluate_agent_sandbox_gate",
    "generate_approver_token",
    "verify_approver_token",
    "AgentSandboxReport",
    "is_protected_file",
    "calculate_rejection_probability",
    "should_client_throttle",
    "evaluate_server_load_shedding",
    "evaluate_load_shedder",
    "CriticalityTier",
    "ServerUtilization",
    "LoadShedderReport",
    "evaluate_circuit_breaker",
    "load_state_json",
    "CircuitState",
    "CircuitBreakerConfig",
    "CircuitBreakerSnapshot",
    "CircuitBreakerEvaluation",
    "evaluate_rollback_gate",
    "SchemaMutationType",
    "ReleaseRecord",
    "MigrationStep",
    "RollbackGateReport",
    "run_presubmit_pipeline",
    "PresubmitReport",
    "GateResult",
    "compute_gate_integrity_hash",
    "load_cl_bundle",
    "evaluate_gate_pipeline",
    "MasterGateVerdict",
    "compute_session_cost",
    "record_turn_usage",
    "append_turn_usage",
    "audit_ledger_integrity",
    "resolve_model_tier",
    "SessionCostReport",
    "TurnUsageEntry",
    "dispatch_metascuba_alert",
    "build_metascuba_payload",
    "compute_dedup_key",
    "MetaScubaAlertReceipt",
    "evaluate_golden_suite",
    "evaluate_single_case",
    "validate_trajectory_steps",
    "compute_turn_cost",
    "EvalHarnessReport",
    "EvalCaseResult",
    "TrajectoryValidationResult",
    "evaluate_queue_capacity",
    "evaluate_deadline_hop",
    "evaluate_lock_ordering",
    "evaluate_metric_labels",
    "evaluate_runtime_guards_suite",
    "QueueCapacitySpec",
    "DeadlineHopSpec",
    "LockOrderSpec",
    "MetricLabelsSpec",
    "RuntimeGuardReceipt",
    "run_rto_rpo_drill",
    "compute_sha256",
    "atomic_write",
    "RtoRpoSpec",
    "RtoRpoReceipt",
]

