import assert from "node:assert/strict";
import test from "node:test";

import {
  SANDBOX_REPOSITORY,
  assertExactHeadEvidence,
  assertSandboxOnlyPolicy,
  assertSandboxTarget,
  validateSandboxPatchEnvelope,
} from "./policy.js";

const validPolicy = () => ({
  trusted_submitter_logins: ["trusted-submit"],
  auditor_logins: ["trusted-auditor"],
  repositories: {
    [SANDBOX_REPOSITORY]: {
      required_checks: ["sandbox-tests"],
      trusted_test_commands: [["python", "-m", "unittest", "discover", "-s", "tests", "-v"]],
      command_timeout_seconds: 300,
      owner_signoff_required: false,
      owner_logins: [],
    },
  },
});

test("accepts only a complete policy with exactly the sandbox execution repository", () => {
  const accepted = validPolicy();
  assert.equal(assertSandboxOnlyPolicy(accepted), accepted);
  const expanded = validPolicy();
  expanded.repositories["OpenFooty-Data-Engine/OpenFooty-Autonomous-Agents"] = {
    required_checks: ["checks"],
    trusted_test_commands: [["true"]],
    command_timeout_seconds: 10,
  };
  assert.throws(() => assertSandboxOnlyPolicy(expanded), /runtime_policy_not_exactly_sandbox/);
});

test("rejects missing, duplicate, malformed and empty trusted identity lists", () => {
  const missing = validPolicy();
  missing.auditor_logins = [];
  assert.throws(() => assertSandboxOnlyPolicy(missing), /auditor_allowlist_invalid/);
  const duplicate = validPolicy();
  duplicate.trusted_submitter_logins = ["same", "same"];
  assert.throws(() => assertSandboxOnlyPolicy(duplicate), /trusted_submitter_allowlist_invalid/);
});

test("rejects model-controlled or out-of-sandbox repository and path targets", () => {
  assert.throws(() => assertSandboxTarget("owner/other", ["tests/test_agent_sandbox.py"]), /execution_target_not_sandbox/);
  assert.throws(() => assertSandboxTarget(SANDBOX_REPOSITORY, ["README.md"]), /sandbox_path_allowlist_violation/);
  assert.throws(() => assertSandboxTarget(SANDBOX_REPOSITORY, ["tests/test_agent_sandbox.py", "tests/test_agent_sandbox.py"]), /sandbox_path_allowlist_violation/);
  assert.throws(() => assertSandboxTarget(SANDBOX_REPOSITORY, ["../secrets.txt"]), /sandbox_path_allowlist_violation/);
});

test("accepts a well-formed patch envelope only for the fixed sandbox path", () => {
  const envelope = validateSandboxPatchEnvelope({
    repository: SANDBOX_REPOSITORY,
    baseSha: "a".repeat(40),
    allowedPaths: ["tests/test_agent_sandbox.py"],
    changedPaths: ["tests/test_agent_sandbox.py"],
    patchSha256: "b".repeat(64),
    resultTreeSha: "c".repeat(40),
  });
  assert.equal(envelope.baseSha, "a".repeat(40));
  assert.equal(Object.isFrozen(envelope), true);
});

test("rejects patch envelope path expansion and malformed digests", () => {
  const base = {
    repository: SANDBOX_REPOSITORY,
    baseSha: "a".repeat(40),
    allowedPaths: ["tests/test_agent_sandbox.py"],
    changedPaths: ["tests/test_agent_sandbox.py"],
    patchSha256: "b".repeat(64),
    resultTreeSha: "c".repeat(40),
  };
  assert.throws(() => validateSandboxPatchEnvelope({
    ...base, changedPaths: ["tests/test_agent_sandbox.py", "README.md"],
  }), /sandbox_path_allowlist_violation/);
  assert.throws(() => validateSandboxPatchEnvelope({
    ...base, patchSha256: "bad",
  }), /patch_digest_invalid/);
});

const validEvidence = () => ({
  repository: SANDBOX_REPOSITORY,
  pullRequest: 42,
  testedHeadSha: "a".repeat(40),
  currentHeadSha: "a".repeat(40),
  checksHeadSha: "a".repeat(40),
  testedBaseSha: "b".repeat(40),
  currentBaseSha: "b".repeat(40),
  checkConclusions: { "sandbox-tests": "success" },
  requiredChecks: ["sandbox-tests"],
  reviewerLogin: "trusted-auditor",
  reviewState: "APPROVED",
  expectedAuditorLogins: ["trusted-auditor"],
  approvedHeadSha: "a".repeat(40),
});

test("accepts CI and independent review evidence bound to the exact current PR head", () => {
  assert.equal(assertExactHeadEvidence(validEvidence()), true);
});

test("rejects stale head, changed base, failed checks, and stale reviewer approval", () => {
  assert.throws(() => assertExactHeadEvidence({
    ...validEvidence(), currentHeadSha: "d".repeat(40),
  }), /head_evidence_stale/);
  assert.throws(() => assertExactHeadEvidence({
    ...validEvidence(), currentBaseSha: "e".repeat(40),
  }), /head_evidence_stale/);
  assert.throws(() => assertExactHeadEvidence({
    ...validEvidence(), checksHeadSha: "d".repeat(40),
  }), /head_evidence_stale/);
  assert.throws(() => assertExactHeadEvidence({
    ...validEvidence(), checkConclusions: { "sandbox-tests": "failure" },
  }), /required_check_not_successful/);
  assert.throws(() => assertExactHeadEvidence({
    ...validEvidence(), approvedHeadSha: "f".repeat(40),
  }), /independent_review_not_bound_to_current_head/);
  assert.throws(() => assertExactHeadEvidence({
    ...validEvidence(), reviewerLogin: "untrusted-model",
  }), /independent_review_not_bound_to_current_head/);
  assert.throws(() => assertExactHeadEvidence({
    ...validEvidence(), reviewState: "CHANGES_REQUESTED",
  }), /independent_review_not_bound_to_current_head/);
});


test("owner sign-off is an additional gate and cannot replace independent auditor approval", () => {
  const requiredWithoutOwner = validPolicy();
  requiredWithoutOwner.repositories[SANDBOX_REPOSITORY].owner_signoff_required = true;
  requiredWithoutOwner.repositories[SANDBOX_REPOSITORY].owner_logins = [];
  assert.throws(() => assertSandboxOnlyPolicy(requiredWithoutOwner), /sandbox_owner_signoff_policy_invalid/);

  const requiredWithOwner = validPolicy();
  requiredWithOwner.repositories[SANDBOX_REPOSITORY].owner_signoff_required = true;
  requiredWithOwner.repositories[SANDBOX_REPOSITORY].owner_logins = ["trusted-owner"];
  assert.doesNotThrow(() => assertSandboxOnlyPolicy(requiredWithOwner));

  const optionalOwner = validPolicy();
  optionalOwner.repositories[SANDBOX_REPOSITORY].owner_signoff_required = false;
  optionalOwner.repositories[SANDBOX_REPOSITORY].owner_logins = [];
  assert.doesNotThrow(() => assertSandboxOnlyPolicy(optionalOwner));

  const evidence = validEvidence();
  evidence.reviewerLogin = "trusted-owner";
  evidence.expectedAuditorLogins = ["trusted-auditor"];
  assert.throws(() => assertExactHeadEvidence(evidence), /independent_review_not_bound_to_current_head/);
});
