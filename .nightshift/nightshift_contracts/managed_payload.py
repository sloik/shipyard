"""One immutable declaration of managed protocol and first-install seed files.

Consumers receive fresh lists; manifests and callers cannot narrow this scope.
The sync script retains its existing list exports. Configuration stays project-owned.
"""
from __future__ import annotations

_PROTOCOL_FILES = (
    "nightshift_contracts/__init__.py",
    "nightshift_contracts/managed_payload.py",
    "nightshift_contracts/payload_validation.py",
    "nightshift_verification/domain_producer.py",
    "nightshift_verification/completion_policy.py",
    "nightshift_verification/native_capture.py",
    "nightshift_verification/native_ledger.py",
    "nightshift_verification/native_evidence.py",
    "nightshift_verification/native_context.py",
    "nightshift_verification/native_backend.py",
    "nightshift_verification/native_timing.py",
    "nightshift_verification/producer_observation.py",
    "native_verification.py",
    "domain-dependencies.json",  # SPEC326 explicit project qualification inventory
    "nightshift_verification/__init__.py",  # SPEC326 input/dependency facts; no acceptance authority
    "nightshift_verification/domain_catalog.py",
    "nightshift_verification/domain_commands.py",
    "nightshift_verification/domain_inventory.py",
    "nightshift_verification/domain_runs.py",
    "nightshift_verification/domain_runtime.py",
    "nightshift_verification/domain_resolution.py",
    "nightshift_verification/domain_qualification.py",
    "nightshift_verification/domain_state.py",
    "nightshift_verification/platform_dispatch.py",  # SPEC-NS-KIT-340: integration_broker imports it
    "nightshift_verification/platform_dispatch_worker.py",  # SPEC-NS-KIT-340: shipped in each queue job
    "guides/verification-domains.md",
    "nightshift_board/__init__.py",  # SPEC326 HTTP-independent application service
    "nightshift_board/spec_service.py",
    "nightshift_viewer/__init__.py",  # SPEC326 explicit stateless presentation closure
    "nightshift_viewer/presentation.py",
    "first_time_user.py",  # SPEC293 explicit optional role payload
    "hooks/code-blind-read-guard.sh",  # SPEC293 explicit optional role payload
    "agents/first-time-user.md",  # SPEC293 explicit optional role payload
    "experiments/EXP-NS-KIT-250-RELEASE-01.yaml",  # SPEC250009 inactive prospective definition
    "eval/verifier_calibration.py",
    "eval/verifier_corpus/catalog.json",
    "eval/verifier_corpus/README.md",
    "guides/verifier-calibration.md",
    "eval/__init__.py", "eval/judge.py", "eval/advisory_judge.py", "llm_client.py",  # SPEC292 actual runtime closure
    "ac_literal_pins.py",
    "known_flaky.py",  # SPEC300 trusted-ref policy; never enroll project known-flaky.yaml.
    "guides/known-flaky.md",
    "known_limitations.py", "known_limitations_ctl.py",  # SPEC-NS-KIT-271 trusted-ref catalog policy + CLI
    "guides/known-limitations.md",
    "project_spec_rules.py",  # SPEC320 shared pure classifier
    "kickoff_preflight.py", "owner_status.py", "nightshift.py",
    "risk_tier.py", "persona_review.py",  # Actual imported policy sources must ship.
    "confidence_gate.py",  # Parent risk admission imports this existing typed gate.
    "suite_lanes.py",  # SPEC306 shared suite authority
    ".gitignore",
    "CHANGELOG.md",
    "config-reference.yaml",
    "GIT.md",
    "LOOP.md",
    "BOOTSTRAP.md",
    "ORCHESTRATOR.md",
    "REVIEW.md",
    "WATCHER.md",
    "HUMAN-REVIEW.md",
    "LOOP-DOMAIN-MAP.md",
    "SPEC-GUIDE.md",
    "VOCABULARY.md",
    # BUG-015: LOOP.md Steps 7/9.5/10 dispatch against these three by fixed
    # path, so a board that does not receive them cannot run `review.mode`
    # `subagent` or `hybrid`. Only these three are managed — the rest of
    # `prompts/` is the A/B variant registry, whose `_registry.yaml` carries
    # per-board stats the sync must not overwrite.
    "prompts/spec-reviewer.md",
    "prompts/quality-reviewer.md",
    "prompts/completion-checklist.md",
    "nightshift-dag.py",
    "dispatch.py",
    "execution_history.py",
    "handler_registry.py",
    "loop_events.py",
    "extension_protocol.py",
    "extension_package.py",
    "extension_registry.py",
    "extension_sandbox.py",
    "extension_runtime.py",
    "extension_checkpoint.py",
    "extension_checkpoint.sh",
    "EXTENSIONS.md",
    # SPEC-230: canonical source for coordinator-owned active-skill delivery.
    "Skills/nightshift/SKILL.md",
    # BUG-NS-KIT-242: both board and Control require this immutable shipped seed.
    "Skills/nightshift/prompts/prebuilt.json",
    "skill_tutorial.py",
    # SPEC-417-001: on-demand guides the SKILL.md router names; installed next to
    # the tools they describe (release skill delivery stays single-file).
    "guides/board-and-api.md",
    "guides/board-prompt-library.md",
    "guides/pinned-baselines.md",
    "guides/worker-local-config.md",
    "guides/board-search-benchmarks.md",
    "guides/board-performance-comparisons.md",
    # SPEC-417-004: where each rule lives, and the `rules check` pre-flight.
    "guides/rules.md",
    "references/formal-coherence-reference.md",
    # SPEC-417-005: command bodies moved out of SKILL.md.
    "guides/release.md",
    "guides/unblock.md",
    "guides/kickoff.md",
    "guides/run.md",
    "guides/run-2.md",
    "guides/run-3.md",
    "guides/run-4.md",
    "guides/external-evidence.md",
    "guides/run-5.md",
    "guides/run-6.md",
    "guides/run-7.md",
    "guides/run-8.md",
    # SPEC-NS-KIT-101: pinned verifier blocks and four more command bodies.
    "guides/pinned-briefs.md",
    "guides/pinned-checks.md",
    "guides/pinned-validator.md",
    "guides/doctor.md",
    "guides/validate.md",
    "guides/knowledge.md",
    "guides/address-issues.md",
    # SPEC-NS-KIT-108: small-spec lane worker guide.
    "guides/worker-small.md",
    # SPEC-417-002: read-only board client (FastAPI-free; also the port formula board.py imports).
    "board_ctl.py",
    # SPEC-417-003: the FastAPI-free status-write gate board.py and board_ctl.py share.
    "status_transition.py",
    # SPEC-NS-KIT-003: pure reduced-dependency-graph helper; board.py's JS mirrors it.
    "dependency_graph_view.py",
    "resilience_ladder.py",
    "metrics_fidelity.py",
    "metric-ranges.yaml",
    "model_stylesheet.py",
    "dependency_registry.py",
    "parallel_executor.py",
    "private_state.py",
    "worktree_paths.py",
    "spec_frontmatter.py",
    "validate_specs.py",
    "formal_coherence_check.py",
    # SPEC-416: the one shared spec-ID grammar/parser every ID consumer imports.
    "spec_id.py",
    # SPEC-416 R5: frozen per-project legacy-ID lists (generated by
    # validate_specs.py --generate-legacy-ids); installed validators read their own.
    "spec-id-legacy/ACHAT.json",
    "spec-id-legacy/ARGO.json",
    "spec-id-legacy/BENCH.json",
    "spec-id-legacy/COJEZD.json",
    "spec-id-legacy/CTX-API.json",
    "spec-id-legacy/CTX-CORE.json",
    "spec-id-legacy/CTX-MCP.json",
    "spec-id-legacy/CTX-TOOLS.json",
    "spec-id-legacy/FART-APP.json",
    "spec-id-legacy/FART-BE.json",
    "spec-id-legacy/FCAST.json",
    "spec-id-legacy/FOCUS.json",
    "spec-id-legacy/GRAPHY.json",
    "spec-id-legacy/HEARME.json",
    "spec-id-legacy/INWEST-HUB.json",
    "spec-id-legacy/INWEST-MCP.json",
    "spec-id-legacy/LMACRN.json",
    "spec-id-legacy/LMSTUD.json",
    "spec-id-legacy/NS-CTL.json",
    "spec-id-legacy/NS-KIT.json",
    "spec-id-legacy/SFCAST.json",
    "spec-id-legacy/SHIPYD.json",
    "spec-id-legacy/XLSXTK.json",
    "spec-id-legacy/CJQ.json",
    "spec-id-legacy/GNL.json",
    "spec-id-legacy/WFS.json",
    "spec-id-legacy/CSK.json",
    "spec-id-legacy/CTB.json",
    "spec-id-legacy/MODS.json",
    # SPEC-300-001: template v10 (scope: block, ## Scope Amendments) and the
    # shared write/read scope resolver every SPEC-300 enforcement point calls.
    "specs/_TEMPLATE.md",
    "scope_guard.py",
    # SPEC-300-003: the git pre-commit write-scope guard and its installer.
    "hooks/protect-write-scope.sh",
    "hooks/install-write-scope-guard.sh",
    "hooks/write-scope-hook.sh",
    "hooks/install-write-scope-hook.sh",
    # BUG-NS-KIT-103: the advisory main-freeze probe (SPEC-NS-KIT-001) pre-commit calls.
    "hooks/main-freeze.sh",
    # SPEC-272: validate_specs.py imports this for the reports/runs
    # reachability sweep.
    "artifact_reachability.py",
    # SPEC-291: board.py/validate_specs.py/nightshift-instructions.py import
    # this for the per-spec typed artifact index; spec_promotion.py is the
    # documented promotion entrypoint deployed alongside it.
    "spec_artifacts.py",
    "run_tooling.py",  # SPEC-NS-KIT-168: metadata-only capture/review, no execution.
    "spec_promotion.py",
    # SPEC-NS-KIT-184: owner-approved obligation-preserving replacement CLI.
    "spec_replacement.py",
    "lifecycle.py",
    # SPEC-366: spec_artifacts.py imports the heartbeat-only classifier for the detail explanation.
    "liveness_classifier.py",
    # SPEC-294: parallel_executor.py/board.py/nightshift_coordinator.py/
    # validate_specs.py import this for the deployment-environment autonomy
    # tier resolver, authorization-artifact helpers, and the merge-gate
    # policy check.
    "deployment_tiers.py",
    "unblock_spec.py",
    "unblock_ladder.py",
    "ac_review.py",
    "goal_gate.py",
    "scanner.py",
    "managed_payload_provenance.py",
    "analyze_metrics.py",
    "validate_metrics.py",
    "record_metrics.py",
    "harness_sessions.py",
    "insight_harvest.py",
    "guides/insight-harvest.md",
    "hooks/harness-session-capture.sh",
    "hooks/guard-registry.yaml",
    "guides/harness-sessions.md",
    "telemetry_state.py",  # SPEC307: optional run telemetry and publication settings.
    "timing_observations.py",  # BUG311: observational interval and native sample metadata.
    "source_fix_trigger.py",
    "guides/source-fix-proposals.md",
    "findings_ledger.py",  # SPEC284: shared append-only finding and terminal guard kernel.
    # SPEC-298: analyze_metrics.py/loop_events.py/record_metrics.py import
    # this for the token-usage telemetry adapter/aggregation/report/forecast
    # surface.
    "token_usage.py",
    "metrics/_SCHEMA.md",
    "metrics-schema.md",
    "failure_persistence.py",
    "argo_home.py",
    "reflexion_producer.py",
    "trace_export.py",
    "propagate_scores.py",
    "board.py",
    "board_search.py",  # BUG-NS-KIT-225 shared read-only search contract.
    "prompt_snippets.py",
    "prompt_snippets_ui.py",
    "worktree_local_config.py",  # SPEC-NS-KIT-231 local configuration mirror.
    "board_performance_snapshot.py",
    "status_store.py",
    "loop_observability.py",
    "observability_enroll.py",
    "observability_store.py",
    "release_effectiveness.py",
    "experiment_protocol.py",
    "experiment_evidence.py",
    "fleet_metrics.py",
    "board.sh",
    "nightshift-instructions.py",
    "verification_report.py",
    "verification_economics.py",
    "red_proof.py",
    "terminal_outcomes.py",
    "hooks/commit-msg",
    "hooks/pre-commit",
    "source_fingerprints.py",
    "replay.py",
    "check_followup_spec.py",
    "followup_decisions.py",
    "followup_processor.py",
    "followup_metrics.py",
    "audit_nfr.py",
    "path_vars.py",
    # SPEC-129: scripts referenced by the synced protocol docs must sync too
    "worktree_janitor.py",
    "run_validation.py",
    "checkpoint.py",
    "circuit_breaker.py",
    "migrate_paths.py",
    "preflight.py",
    "execution_context.py",
    "retry_loop.py",
    "synthesis_gate.py",
    "outcome_router.py",  # kit-local import of retry_loop.py (SPEC-129 AC3)
    "release.py",
    "release_coordinator.py",
    "release_handoff.py",
    'verify_cli.py',
    'guides/verify-cli.md',
    'references/verify-cli/features/README.md',
    'references/verify-cli/features/feature.md',
    "handoff_coverage.py",
    "le_contract.py",
    "source_compliance.py",
    "config_migrations.py",  # SPEC-269: registered deterministic config schema migration
    "release-manifest-unretained.json",
    "vocabulary.py",
    "vocabulary-registry.yaml",
    "watchdog_cleanup.py",
    "kickoff_reconciliation.py",
    "recovery_convergence.py",
    "verifier_feedback.py",
    "nightshift_coordinator.py",
    "integration_broker.py",
    "validate_install.py",  # SPEC-229: fail-closed installation admission gate
)

_SEED_FILES = ('README.md',)


def protocol_files() -> list[str]:
    return list(_PROTOCOL_FILES)


def seed_files() -> list[str]:
    return list(_SEED_FILES)
