/**
 * Fail-closed sandbox policy primitives for the future Worker coordinator.
 *
 * This module is deliberately pure: no network, filesystem, secrets, model
 * output execution, or side effects. It is a first parity slice, not a port of
 * the Python production coordinator.
 */
export const SANDBOX_REPOSITORY =
  "OpenFooty-Data-Engine/OpenFooty-Agent-Sandbox";
export const SANDBOX_ALLOWED_PATHS = Object.freeze([
  "tests/test_agent_sandbox.py",
]);

const SHA40 = /^[0-9a-f]{40}$/;
const SHA256 = /^[0-9a-f]{64}$/;
const ROOT_POLICY_KEYS = [
  "auditor_logins",
  "repositories",
  "trusted_submitter_logins",
].sort();
const REPOSITORY_POLICY_KEYS = [
  "command_timeout_seconds",
  "owner_logins",
  "owner_signoff_required",
  "required_checks",
  "trusted_test_commands",
].sort();

function isRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function sameKeys(value, expected) {
  return isRecord(value) &&
    JSON.stringify(Object.keys(value).sort()) === JSON.stringify(expected);
}

function validUniqueStrings(value) {
  return Array.isArray(value) && value.length > 0 &&
    value.every((item) => typeof item === "string" && item.trim().length > 0) &&
    new Set(value).size === value.length;
}

/** Validate a runtime policy and require exactly the one sandbox execution target. */
export function assertSandboxOnlyPolicy(policy) {
  if (!sameKeys(policy, ROOT_POLICY_KEYS)) {
    throw new TypeError("runtime_policy_schema_invalid");
  }
  if (!validUniqueStrings(policy.trusted_submitter_logins)) {
    throw new TypeError("trusted_submitter_allowlist_invalid");
  }
  if (!validUniqueStrings(policy.auditor_logins)) {
    throw new TypeError("auditor_allowlist_invalid");
  }
  if (!sameKeys(policy.repositories, [SANDBOX_REPOSITORY])) {
    throw new TypeError("runtime_policy_not_exactly_sandbox");
  }

  const repositoryPolicy = policy.repositories[SANDBOX_REPOSITORY];
  if (!isRecord(repositoryPolicy) ||
      Object.keys(repositoryPolicy).some((key) =>
        !REPOSITORY_POLICY_KEYS.includes(key)) ||
      !["required_checks", "trusted_test_commands", "command_timeout_seconds"]
        .every((key) => Object.hasOwn(repositoryPolicy, key))) {
    throw new TypeError("sandbox_execution_policy_schema_invalid");
  }
  if (!validUniqueStrings(repositoryPolicy.required_checks)) {
    throw new TypeError("sandbox_required_checks_invalid");
  }
  const commands = repositoryPolicy.trusted_test_commands;
  if (!Array.isArray(commands) || commands.length === 0 ||
      commands.some((command) => !Array.isArray(command) ||
        command.length === 0 ||
        command.some((part) => typeof part !== "string" || !part))) {
    throw new TypeError("sandbox_test_commands_invalid");
  }
  const timeout = repositoryPolicy.command_timeout_seconds;
  if (!Number.isInteger(timeout) || timeout < 1 || timeout > 900) {
    throw new TypeError("sandbox_test_timeout_invalid");
  }
  // This controls only the additional human-owner sign-off layer. It never waives
  // exact-head checks, trusted independent auditor approval, or the separate merge gate.
  const ownerRequired = repositoryPolicy.owner_signoff_required ?? false;
  const ownerLogins = repositoryPolicy.owner_logins ?? [];
  if (typeof ownerRequired !== "boolean" ||
      !Array.isArray(ownerLogins) ||
      ownerLogins.some((login) => typeof login !== "string" || !login.trim()) ||
      new Set(ownerLogins).size !== ownerLogins.length ||
      (ownerRequired && ownerLogins.length === 0)) {
    throw new TypeError("sandbox_owner_signoff_policy_invalid");
  }
  return policy;
}

/** Enforce the immutable repository and path policy before reading or writing. */
export function assertSandboxTarget(repository, paths) {
  if (repository !== SANDBOX_REPOSITORY) {
    throw new TypeError("execution_target_not_sandbox");
  }
  if (!Array.isArray(paths) || paths.length === 0 ||
      paths.some((path) => !SANDBOX_ALLOWED_PATHS.includes(path)) ||
      new Set(paths).size !== paths.length) {
    throw new TypeError("sandbox_path_allowlist_violation");
  }
  return true;
}

/**
 * Validate a model-produced patch's *metadata* without interpreting or applying
 * the patch. Trusted code must still verify the resulting Git tree independently.
 */
export function validateSandboxPatchEnvelope(envelope) {
  if (!isRecord(envelope)) throw new TypeError("patch_envelope_invalid");
  const {
    repository, baseSha, allowedPaths, changedPaths,
    patchSha256, resultTreeSha,
  } = envelope;
  assertSandboxTarget(repository, allowedPaths);
  assertSandboxTarget(repository, changedPaths);
  if (typeof baseSha !== "string" || !SHA40.test(baseSha)) {
    throw new TypeError("patch_base_sha_invalid");
  }
  if (typeof patchSha256 !== "string" || !SHA256.test(patchSha256)) {
    throw new TypeError("patch_digest_invalid");
  }
  if (typeof resultTreeSha !== "string" || !SHA40.test(resultTreeSha)) {
    throw new TypeError("patch_result_tree_invalid");
  }
  return Object.freeze({
    repository,
    baseSha,
    allowedPaths: Object.freeze([...allowedPaths]),
    changedPaths: Object.freeze([...changedPaths]),
    patchSha256,
    resultTreeSha,
  });
}

/** Bind test evidence to the still-current PR head and the expected base. */
export function assertExactHeadEvidence(evidence) {
  if (!isRecord(evidence)) throw new TypeError("head_evidence_invalid");
  const {
    repository, pullRequest, testedHeadSha, currentHeadSha, checksHeadSha,
    testedBaseSha, currentBaseSha, checkConclusions,
    requiredChecks, reviewerLogin, reviewState, approvedHeadSha, expectedAuditorLogins,
  } = evidence;
  if (repository !== SANDBOX_REPOSITORY ||
      !Number.isSafeInteger(pullRequest) || pullRequest < 1) {
    throw new TypeError("head_evidence_target_invalid");
  }
  for (const sha of [testedHeadSha, currentHeadSha, checksHeadSha, testedBaseSha, currentBaseSha]) {
    if (typeof sha !== "string" || !SHA40.test(sha)) {
      throw new TypeError("head_evidence_sha_invalid");
    }
  }
  if (testedHeadSha !== currentHeadSha || checksHeadSha !== currentHeadSha ||
      testedBaseSha !== currentBaseSha) {
    throw new TypeError("head_evidence_stale");
  }
  if (!validUniqueStrings(requiredChecks) || !isRecord(checkConclusions)) {
    throw new TypeError("head_evidence_checks_invalid");
  }
  for (const check of requiredChecks) {
    if (checkConclusions[check] !== "success") {
      throw new TypeError("required_check_not_successful");
    }
  }
  if (!validUniqueStrings(expectedAuditorLogins) ||
      typeof reviewerLogin !== "string" ||
      !expectedAuditorLogins.includes(reviewerLogin) ||
      reviewState !== "APPROVED" ||
      approvedHeadSha !== currentHeadSha) {
    throw new TypeError("independent_review_not_bound_to_current_head");
  }
  return true;
}
