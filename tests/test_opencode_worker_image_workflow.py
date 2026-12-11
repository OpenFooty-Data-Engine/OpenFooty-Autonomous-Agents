from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class OpenCodeImageBuildWorkflowTests(unittest.TestCase):
    def test_image_build_is_manual_and_requires_both_confirmations(self):
        workflow = (ROOT / ".github/workflows/build-opencode-v251-image.yml").read_text()
        self.assertIn("workflow_dispatch:", workflow)
        self.assertNotIn("\n  push:", workflow)
        self.assertNotIn("\n  pull_request:", workflow)
        self.assertIn("confirm_artifact_build", workflow)
        self.assertIn("confirm_no_provider_calls", workflow)
        self.assertIn("inputs.confirm_artifact_build == true && inputs.confirm_no_provider_calls == true", workflow)

    def test_image_build_authenticates_pinned_release_before_build(self):
        workflow = (ROOT / ".github/workflows/build-opencode-v251-image.yml").read_text()
        self.assertIn("44fb9fb3de611c98ea42a1f5b5fc016952044f69afafd392b86f867b64291def", workflow)
        self.assertIn("gh attestation verify", workflow)
        self.assertIn("--deny-self-hosted-runners", workflow)
        self.assertLess(workflow.index("gh attestation verify"), workflow.index("docker buildx build"))

    def test_image_build_only_exports_local_oci_and_never_executes_or_publishes(self):
        workflow = (ROOT / ".github/workflows/build-opencode-v251-image.yml").read_text()
        self.assertIn("--output \"type=oci", workflow)
        self.assertNotIn("docker push", workflow)
        self.assertNotIn("docker run", workflow)
        self.assertIn("Execution: NOT RUN", workflow)
        self.assertIn("retention-days: 90", workflow)
        self.assertIn("Hosted inference/provider calls: NONE", workflow)

    def test_dedicated_image_is_digest_pinned_and_unprivileged(self):
        dockerfile = (ROOT / ".github/opencode-worker.Dockerfile").read_text()
        self.assertIn("python:3.12.16-slim-bookworm@sha256:1475c4f5b6bcb7d35e57661d6f5d7429ec4041275633c15f2b49350ac898276d", dockerfile)
        self.assertIn("USER 65532:65532", dockerfile)
        self.assertIn('ENTRYPOINT ["/usr/local/bin/opencode"]', dockerfile)
        self.assertNotIn("apt-get", dockerfile)
        self.assertNotIn("curl ", dockerfile)


if __name__ == "__main__":
    unittest.main()
