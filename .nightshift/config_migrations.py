#!/usr/bin/env python3
"""config_migrations.py — registered, deterministic config schema migrations (SPEC-269).

`Skills/nightshift/SKILL.md` Step 3 ("Plan configuration migrations") requires every
per-install migration worker the release coordinator dispatches to follow "the
registered deterministic migration" for the schema bump it is carrying out. This
module IS that registry: one pure, idempotent, text-in/text-out function per target
`schema_version`, keyed by the version it migrates an install *to*.

Design constraints (SPEC-269 R3 / AC2):
  - **Pure.** No filesystem, network, or other side effects — callers read/write
    ``config.yaml`` themselves (see ``release_coordinator.default_migration_runner``
    for a reference caller).
  - **Idempotent.** ``migrate(migrate(text)) == migrate(text)``.
  - **Untouched at/above target.** A config already at or above the target
    ``schema_version`` is returned byte-identical.
  - **Additive only.** Adds a block only when the corresponding top-level key is
    absent; never rewrites an install's existing customization of a block that's
    already present.

``config.yaml`` is a multi-document YAML stream (``---``-separated); top-level keys
are read with the existing strict YAML contract. Version replacement uses scalar
source locations rather than a YAML round-trip, so unrelated documents and
comments are never reformatted or reordered.
"""

from __future__ import annotations

import json
import re

import yaml

# SPEC-327 R4: shared table. validate_install.py's REQUIRED_CONFIG_SECTIONS
# and the CFG.RUNNER_POLICY invariant's section tuple live HERE, not in
# validate_install.py, and validate_install.py imports them from this module
# (see its `import config_migrations` and the assignments right after it).
# The pure duplicate-aware configuration reader also lives here; the validator
# re-exports its existing loader/error API. This leaf imports no validator runtime,
# release tooling or provenance machinery and performs no configuration I/O.
REQUIRED_CONFIG_SECTIONS = (
    "project", "commands", "review", "runner", "git", "nightshift_state", "release_policy",
)
CFG_RUNNER_POLICY_SECTIONS = (
    "runner", "parallel_admission", "circuit_breaker", "review", "git",
    "nightshift_state", "release_policy", "watcher", "metrics",
)

# The schema version SPEC-269's registered migration brings an install up to.
# Keep in sync with `schema_version:` in canonical/config.yaml (SPEC-269 R1/R3).
TARGET_SCHEMA_VERSION = "3.1.0"

# Newest registered target. SPEC289 adds disabled optional verifier at3.4;
# preserve actual SPEC285 risk3.3 and SPEC327 required-section3.2 targets.
LATEST_SCHEMA_VERSION = "3.5.0"

# Exact starter defaults from canonical/config.yaml — see its `unblock:` and
# `resilience:` blocks. Keep byte-identical to that file's documented defaults.
_UNBLOCK_BLOCK = """\
# Opt-in drive-to-done ladder. The default unblock command does not read these
# values and retains its one bounded repair / blocked-to-ready behavior.
unblock:
  ac_review:
    max_loosened_per_pass: 2
  to_done:
    max_rung: 5
    dry_run: false
"""

_RESILIENCE_BLOCK = """\
# SPEC-266: class-specific recovery budgets are run-id keyed effects.
resilience:
  verifier_fail: {max_rounds: 2}
  premise: {enabled: true}
  evidence_gap: {max_passes: 1}
  transport: {max_rebinds: 2}
"""


def _version_tuple(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in value.split("."))
    except ValueError:
        return ()

class DuplicateKeyLoader(yaml.SafeLoader):
    """The existing strict multi-document configuration loader, shared by both callers."""


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.MappingNode) -> dict:
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate/conflicting key: {key!r}", node.start_mark)
        mapping[key] = loader.construct_object(value_node, deep=True)
    return mapping


DuplicateKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


class ConfigParseError(ValueError):
    """config.yaml cannot be parsed under the shared strict-duplicate-key loader."""


def load_config_documents(text: str) -> list[dict]:
    """Parse in memory with the same structural contract as validate_install."""
    if not text.strip():
        raise ConfigParseError("config.yaml empty")
    try:
        documents = list(yaml.load_all(text, Loader=DuplicateKeyLoader))
    except (yaml.YAMLError, TypeError) as exc:
        raise ConfigParseError(f"config.yaml YAML syntax invalid: {exc.__class__.__name__}") from exc
    documents = [doc for doc in documents if doc is not None]
    if not documents:
        raise ConfigParseError("config.yaml has no documents")
    if any(not isinstance(doc, dict) for doc in documents):
        raise ConfigParseError("config.yaml document is not a mapping")
    return documents


def merge_config_documents(documents: list[dict]) -> dict:
    merged = {}
    for doc in documents:
        repeated = merged.keys() & doc.keys()
        if repeated:
            key = sorted(repeated, key=str)[0]
            raise ConfigParseError(f"duplicate/conflicting top-level key across documents: {key!r}")
        merged.update(doc)
    return merged


def _configuration(text: str) -> dict:
    # The pure migration API has always accepted absent source fields/empty text.
    return merge_config_documents(load_config_documents(text)) if text.strip() else {}


def validate_config_structure(text: str) -> dict:
    """Check parsing and present required-section shapes, not project readiness."""
    config = merge_config_documents(load_config_documents(text))
    for section in _ALL_REQUIRED_SECTIONS:
        if section in config and not isinstance(config[section], dict):
            raise ConfigParseError(f"config.yaml {section} must be a mapping")
    from risk_tier import risk_configuration_findings
    findings = risk_configuration_findings(config)
    if findings:
        raise ConfigParseError('; '.join(findings))
    from verify_cli import parse_verifier, VerifyRefusal
    try:
        parse_verifier(config)
    except VerifyRefusal as error:
        raise ConfigParseError(error.code) from error
    return config


def _version_node(text: str, key: str):
    config = _configuration(text)
    if key not in config:
        return None
    value = config[key]
    pattern = r'\d+\.\d+\.\d+' if key == 'schema_version' else r'\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?'
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ConfigParseError(f"config.yaml {key} must be a supported string version")
    for document in yaml.compose_all(text, Loader=DuplicateKeyLoader):
        if document is None:
            continue
        for key_node, node in document.value:
            if key_node.value != key:
                continue
            raw = text[node.start_mark.index:node.end_mark.index]
            if (not isinstance(node, yaml.ScalarNode) or node.style not in (None, '"', "'")
                    or node.start_mark.index < key_node.end_mark.index
                    or node.start_mark.line != key_node.start_mark.line
                    or raw.startswith(('&', '*', '!'))):
                raise ConfigParseError(f"config.yaml {key} has an ambiguous version scalar")
            return node
    raise ConfigParseError(f"config.yaml {key} has an ambiguous version field")


def _replace_version(text: str, key: str, version: str) -> str | None:
    node = _version_node(text, key)
    if node is None:
        return None
    if node.value == version:
        return text
    quote = node.style or ''
    return text[:node.start_mark.index] + quote + version + quote + text[node.end_mark.index:]


def _has_top_level_key(text: str, key: str) -> bool:
    return key in _configuration(text)


def _current_schema_version(text: str) -> str | None:
    node = _version_node(text, "schema_version")
    return node.value if node is not None else None


def _append_block(text: str, block: str) -> str:
    prefix = text if text.endswith("\n") else text + "\n"
    if prefix and not prefix.endswith("\n\n"):
        prefix += "\n"
    return f"{prefix}---\n\n{block}"


def _append_in_mapping_document(text: str, block: str) -> str:
    """Add the3.5 scalar to an existing mapping without adding a YAML document.

    Preserve literal tails, comments, anchors and explicit document boundaries;
    parser marks identify insertion points, never a whole-file dump or regex.
    Older migration targets retain their existing stream serialization.
    """
    nodes = [node for node in yaml.compose_all(text, Loader=DuplicateKeyLoader)
             if isinstance(node, yaml.MappingNode)]
    if not nodes:
        return text + ('' if not text or text.endswith('\n') else '\n') + block
    node = nodes[0]
    if node.flow_style:
        position = node.end_mark.index - 1
        tokens = [token for token in yaml.scan(text)
                  if node.start_mark.index <= token.start_mark.index < position]
        comma = ',' if node.value and not isinstance(tokens[-1], yaml.FlowEntryToken) else ''
        insertion = comma + '\n' + block.rstrip('\n') + '\n'
    else:
        position = node.value[0][0].start_mark.index
        indent = ' ' * node.start_mark.column
        insertion = ('\n' + indent).join(block.rstrip('\n').split('\n')) + '\n' + indent
    return text[:position] + insertion + text[position:]


def _set_schema_version(text: str, version: str) -> str:
    replaced = _replace_version(text, "schema_version", version)
    if replaced is not None:
        return replaced
    prefix = f'schema_version: "{version}"\n'
    if text and not text.startswith("\n"):
        prefix += "\n"
    return prefix + text


def add_resilience_and_unblock_blocks(text: str) -> str:
    """Migrate a project ``config.yaml`` to ``TARGET_SCHEMA_VERSION`` (SPEC-269).

    Adds the ``unblock.*`` and ``resilience.*`` blocks (documented starter
    defaults) only when each is absent, then sets ``schema_version`` to
    ``TARGET_SCHEMA_VERSION``. A config already at or above that schema version
    is returned unchanged. Pure and idempotent — see module docstring.
    """
    current = _current_schema_version(text)
    if current is not None and _version_tuple(current) >= _version_tuple(
        TARGET_SCHEMA_VERSION
    ):
        return text

    migrated = text
    if not _has_top_level_key(migrated, "unblock"):
        migrated = _append_block(migrated, _UNBLOCK_BLOCK)
    if not _has_top_level_key(migrated, "resilience"):
        migrated = _append_block(migrated, _RESILIENCE_BLOCK)
    return _set_schema_version(migrated, TARGET_SCHEMA_VERSION)


# --- SPEC-327: append every REQUIRED_CONFIG_SECTIONS/CFG_RUNNER_POLICY_SECTIONS
# section that is absent, so CFG.RUNNER_POLICY can no longer DENY a config
# that was bootstrapped before the section was required. Every block below is
# copied byte-identical from canonical/config.yaml's own starter defaults
# (which match config-reference.yaml's per-field `Default:` annotations) —
# never a project's filled-in value, and never config-reference.yaml's
# illustrative example values (some of which, e.g. `project.name:
# "multi-stack-example"`, are themselves placeholders validate_install.py
# would flag). A migration must never invent policy for a project.

_PROJECT_BLOCK = """\
project:
  name: ""                                # Short name, no spaces (e.g., "my-app", "tram-tracker")
  description: ""                         # One-line description of what this project does
  language: []                            # Primary languages: python, typescript, swift, rust, go, java, kotlin, etc.
"""

_COMMANDS_BLOCK = """\
commands:
  build: ""                         # REQUIRED — compile/build the project
  test: ""                          # REQUIRED — run the full test suite
  test_timeout_s: 300               # OPTIONAL — timeout for test execution in seconds (0 = no timeout, not recommended)
  lint: ""                          # REQUIRED — static analysis; configure to fail on warnings
  type_check: ""                    # REQUIRED for typed languages (tsc, mypy, pyright); "" if untyped
  format: ""                        # OPTIONAL — check formatting without changing files
  format_fix: ""                    # OPTIONAL — auto-fix formatting (agent uses this if format fails)
"""

_REVIEW_BLOCK = """\
review:
  mode: "self"                            # self | subagent | hybrid
  enabled: [architect, security, performance, domain, quality, user]
  extra_criteria: []
"""

_RUNNER_BLOCK = """\
runner:
  mode: "inline"                  # inline | orchestrator
  domain: "code"                  # code | research | analysis
  model_selection: "auto"         # auto | fixed
  harness: "claude-code"          # Logged in metrics for traceability
  tiers:
    tier-1:                              # Bugfix, simple features (<=3 ACs)
      model: ""                          # Fill in: e.g., "claude-haiku-4-5-20251001"
      harness: "claude-code"
    tier-2:                              # Features (4-8 ACs), complex bugfixes
      model: ""                          # Fill in: e.g., "claude-sonnet-4-6"
      harness: "claude-code"
    tier-3:                              # Architectural changes (9+ ACs, layer 3)
      model: ""                          # Fill in: e.g., "claude-opus-4-6"
      harness: "claude-code"
"""

_GIT_BLOCK = """\
git:
  main_branch: "main"             # main, develop, master — match your repo
  branch_prefix: "nightshift"     # Spec branches: nightshift/SPEC-001, etc.
  commit_style: "conventional"    # conventional (feat/fix/test/docs) | simple
  commit_prefix: "spec-id"        # spec-id: [SPEC-123] prefix | none: no prefix
  worktrees: "auto"               # auto: mandatory on concurrent paths; optional for single-agent inline
  merge_strategy: "no-ff"         # no-ff | squash | rebase
  merge_on_pass: true             # Merge to main_branch when tests pass and review approves
  diff_risk_threshold: 500         # Staged added-line count requiring explicit sign-off
  token_cost_threshold: 8000       # Approximate staged token-cost requiring explicit sign-off
  escalation_signoff_env: "NIGHTSHIFT_ESCALATION_SIGNOFF"
"""

_NIGHTSHIFT_STATE_BLOCK = """\
nightshift_state:
  policy: commit-backed                    # commit-backed | private-local
  private_paths: [".nightshift"]           # privacy-gated paths in private-local mode
"""

_RELEASE_POLICY_BLOCK = """\
release_policy:
  committed_kit: allow                    # allow | opt_out
"""

_PARALLEL_ADMISSION_BLOCK = """\
parallel_admission:
  worker_limit: 1                 # Maximum active worktree workers
  missing_touches_policy: "exclusive"  # exclusive | allow
"""

_CIRCUIT_BREAKER_BLOCK = """\
circuit_breaker:
  max_same_error: 3               # Consecutive identical build/test errors
  max_review_cycles: 5            # Review rounds per spec
  max_spec_duration_min: 120      # Hard ceiling per spec (minutes). Increase for slow builds.
  phase_duration_multiplier: 3    # Stall if phase takes Nx the running average
"""

_WATCHER_BLOCK = """\
watcher:
  enabled: false
  poll_interval_min: 5            # How often to check for new commits
  idle_timeout_min: 30            # Stop if no new commits for this long
  review_file: "WATCHER-REVIEW.md"
  lens: "general"                 # general | code | security | ux | legal | performance
"""

_METRICS_BLOCK = """\
metrics:
  enabled: true
  track: [duration, test_results, review_cycles, build_errors, files_changed]
"""

# Section name -> its documented safe-default block, appended only when the
# section's top-level key is absent from the config being migrated.
_REQUIRED_SECTION_BLOCKS: dict[str, str] = {
    "project": _PROJECT_BLOCK,
    "commands": _COMMANDS_BLOCK,
    "review": _REVIEW_BLOCK,
    "runner": _RUNNER_BLOCK,
    "git": _GIT_BLOCK,
    "nightshift_state": _NIGHTSHIFT_STATE_BLOCK,
    "release_policy": _RELEASE_POLICY_BLOCK,
    "parallel_admission": _PARALLEL_ADMISSION_BLOCK,
    "circuit_breaker": _CIRCUIT_BREAKER_BLOCK,
    "watcher": _WATCHER_BLOCK,
    "metrics": _METRICS_BLOCK,
}

# Ordered union of REQUIRED_CONFIG_SECTIONS and CFG_RUNNER_POLICY_SECTIONS —
# the exact set validate_install.py's CFG.RUNNER_POLICY invariant (plus its
# plain required-sections check) can fail an install on. Order preserved,
# duplicates dropped.
_ALL_REQUIRED_SECTIONS: tuple[str, ...] = tuple(
    dict.fromkeys(REQUIRED_CONFIG_SECTIONS + CFG_RUNNER_POLICY_SECTIONS)
)


def add_required_config_sections(text: str) -> str:
    """Migrate a project ``config.yaml`` to schema ``3.2.0`` (SPEC-327).

    Appends every section in ``_ALL_REQUIRED_SECTIONS`` that is absent, using
    its documented safe default (see the block constants above), then sets
    ``schema_version`` to ``"3.2.0"``. Additive only — an already-present
    section (even a project-customized one) is left byte-for-byte untouched.
    A config already at or above schema 3.2.0 is returned unchanged. Pure and
    idempotent, same contract as ``add_resilience_and_unblock_blocks``.
    """
    current = _current_schema_version(text)
    if current is not None and _version_tuple(current) >= _version_tuple("3.2.0"):
        return text

    migrated = text
    for section in _ALL_REQUIRED_SECTIONS:
        if not _has_top_level_key(migrated, section):
            migrated = _append_block(migrated, _REQUIRED_SECTION_BLOCKS[section])
    return _set_schema_version(migrated, "3.2.0")


# SPEC285: schema3.3 adds a disabled optional risk policy, never owner consent/N.
_RISK_TIERS_BLOCK = '# Change-derived risk is additive to every existing structural gate.\n# Low is disabled unless the owner explicitly enables it and supplies a positive\n# clean_runs_required count. No numeric threshold is inferred or invented.\n# Sensitive defaults always remain active; this list only adds owner paths.\nrisk_tiers:\n  enable_low: false\n  sensitive_paths: []\n  # clean_runs_required: <owner-selected positive integer; required for enable_low>\n'


def add_risk_tiers_block(text: str) -> str:
    """Add safe absent risk defaults at3.3; preserve every existing block verbatim.

    Malformed existing policy is not repaired or silently replaced by migration;
    normal authoring/install validation and runtime classification handle it.
    """
    current = _current_schema_version(text)
    if current is not None and _version_tuple(current) >= _version_tuple('3.3.0'):
        return text
    migrated = text if _has_top_level_key(text, 'risk_tiers') else _append_block(text, _RISK_TIERS_BLOCK)
    return _set_schema_version(migrated, '3.3.0')


def add_disabled_verifier_block(text: str) -> str:
    """Schema3.4 adds only null (disabled); never invent project commands.

    Present custom or malformed blocks are preserved byte for byte. Validation
    remains separate, so a migration never silently repairs an unsafe contract.
    """
    current = _current_schema_version(text)
    if current is not None and _version_tuple(current) >= _version_tuple('3.4.0'):
        return text
    migrated = text if _has_top_level_key(text, 'verifier') else _append_block(
        text, '# Optional project verification is disabled until configured by its owner.\nverifier: null\n')
    return _set_schema_version(migrated, '3.4.0')


def add_disabled_project_spec_rules(text: str) -> str:
    """Schema3.5 adds only null; declarations stay project-owned and unedited."""
    current = _current_schema_version(text)
    if current is not None and _version_tuple(current) >= _version_tuple('3.5.0'):
        return text
    migrated = text if _has_top_level_key(text, 'project_spec_rules') else _append_in_mapping_document(
        text, '# Optional bounded project rule files are disabled until declared.\nproject_spec_rules: null\n')
    return _set_schema_version(migrated, '3.5.0')


# Registry: target schema_version -> pure migration function. A worker (or
# release_coordinator.default_migration_runner) looks up the manifest's
# required `schema_version` here to find the one registered, deterministic
# transformation it must apply — never a freeform edit. `migrate()` below
# chains every registered step up to and including the requested target, in
# ascending version order, so an install several schema versions behind
# receives each intermediate step in order (SPEC-327 R2).
MIGRATIONS: dict[str, "callable[[str], str]"] = {
    TARGET_SCHEMA_VERSION: add_resilience_and_unblock_blocks,
    '3.2.0': add_required_config_sections,
    '3.3.0': add_risk_tiers_block,
    '3.4.0': add_disabled_verifier_block,
    LATEST_SCHEMA_VERSION: add_disabled_project_spec_rules,
}

# Legacy3.0 needs no migration; every newer supported schema has a registered
# transformation. Admission imports this finite authority, never a version range.
SUPPORTED_SCHEMA_VERSIONS = frozenset({"3.0.0", *MIGRATIONS})


def opt_in_spec_metadata_version(
    text: str, *, required: bool = False, allowed_values: list[str] | None = None,
) -> str:
    """SPEC-419 R5: the explicit, opt-in way to add a ``spec_metadata`` version policy to a config.

    NOT part of ``MIGRATIONS``: the registered schema chain never adds, rewrites or removes
    ``spec_metadata`` (it is project-owned policy), and nothing here touches a spec. A config
    that already has a top-level ``spec_metadata:`` is returned byte-identical, so a project's
    chosen policy survives and the call is idempotent. Raises ``ValueError`` for an empty,
    blank, padded, duplicate or non-string allowlist, mirroring the policy reader's rules.
    """
    if _has_top_level_key(text, "spec_metadata"):
        return text
    if not isinstance(required, bool):
        raise ValueError("required must be a boolean")
    if allowed_values is not None:
        if not isinstance(allowed_values, list) or not allowed_values:
            raise ValueError("allowed_values must be null or a non-empty list")
        if any(not isinstance(item, str) or not item.strip() or item != item.strip() for item in allowed_values):
            raise ValueError("allowed_values entries must be nonblank, unpadded strings")
        if len(set(allowed_values)) != len(allowed_values):
            raise ValueError("allowed_values must not contain duplicates")
    allowed = "null" if allowed_values is None else "[" + ", ".join(json.dumps(item) for item in allowed_values) + "]"
    block = (
        "spec_metadata:\n  fields:\n    version:\n"
        f"      required: {'true' if required else 'false'}\n      allowed_values: {allowed}\n"
    )
    return _append_block(text, block)


def opt_in_spec_metadata_tags(
    text: str, *, required: bool = False, allowed_values: list[str] | None = None,
) -> str:
    """SPEC-420 R5: the explicit, opt-in way to add a ``spec_metadata`` tags policy to a config.

    Like the version helper it is NOT part of ``MIGRATIONS``: the registered chain never adds,
    rewrites or removes project policy and nothing here touches a spec. A config that already
    declares ``spec_metadata.fields.tags`` is returned byte-identical (idempotent, project policy
    wins). A config with a ``spec_metadata.fields:`` block (for example the version policy) gets the
    tags entry inserted beside it; one without any ``spec_metadata`` gets a new block. Raises
    ``ValueError`` for an invalid allowlist (mirrors the policy reader) or a layout it cannot extend safely.
    """
    import yaml  # noqa: PLC0415 - only the opt-in path needs a real parse

    if not isinstance(required, bool):
        raise ValueError("required must be a boolean")
    if allowed_values is not None:
        if not isinstance(allowed_values, list) or not allowed_values:
            raise ValueError("allowed_values must be null or a non-empty list")
        if any(not isinstance(item, str) or not item.strip() or item != item.strip() for item in allowed_values):
            raise ValueError("allowed_values entries must be nonblank, unpadded strings")
        if len(set(allowed_values)) != len(allowed_values):
            raise ValueError("allowed_values must not contain duplicates")
    merged: dict = {}
    for document in yaml.safe_load_all(text):
        if isinstance(document, dict):
            merged.update(document)
    existing = merged.get("spec_metadata")
    if isinstance(existing, dict) and isinstance(existing.get("fields"), dict) and "tags" in existing["fields"]:
        return text
    allowed = "null" if allowed_values is None else "[" + ", ".join(json.dumps(item) for item in allowed_values) + "]"
    entry = f"    tags:\n      required: {'true' if required else 'false'}\n      allowed_values: {allowed}\n"
    if not _has_top_level_key(text, "spec_metadata"):
        return _append_block(text, "spec_metadata:\n  fields:\n" + entry)
    match = re.search(r"^  fields:[ \t]*\n", text, re.MULTILINE)
    if match is None:
        raise ValueError("spec_metadata has no `  fields:` block to extend; add the tags policy by hand")
    result = text[: match.end()] + entry + text[match.end():]
    check: dict = {}
    for document in yaml.safe_load_all(result):
        if isinstance(document, dict):
            check.update(document)
    if "tags" not in ((check.get("spec_metadata") or {}).get("fields") or {}):
        raise ValueError("could not extend spec_metadata safely; add the tags policy by hand")
    return result


KIT_VERSION_LINE = re.compile(r'^(kit_version:\s*")[^"]*(")', re.MULTILINE)


def set_kit_version(text: str, version: str) -> str:
    """Reconcile only the supported existing kit scalar; preserve all surrounding bytes."""
    replaced = _replace_version(text, "kit_version", version)
    return text if replaced is None else replaced


def migrate(text: str, *, target: str = LATEST_SCHEMA_VERSION) -> str:
    """Apply every registered migration up to and including ``target``.

    Raises ``ValueError`` if ``target`` itself is not a registered schema
    version — a worker must never invent an ad hoc transformation for an
    unregistered schema version. Otherwise, walks the registered targets in
    ascending version order and applies each one's function in turn (SPEC-327
    R2): a config several schema versions behind receives every intermediate
    step, in order, in one call. Each registered function already no-ops once
    a config is at or above its own target, so this is idempotent and
    monotone — calling it twice, or calling it once instead of stepwise, is
    byte-identical.
    """
    if target not in MIGRATIONS:
        raise ValueError(f"no registered config migration for schema {target!r}")
    result = text
    for version in sorted(MIGRATIONS, key=_version_tuple):
        if _version_tuple(version) > _version_tuple(target):
            break
        result = MIGRATIONS[version](result)
    return result
