Model-backed patch proposal generation

`generate_code_patch_proposal` joins the configured provider fallback with the strict patch validator. The caller must supply file contents from a trusted isolated checkout and an explicit task path allowlist. Inputs are bounded and must exactly match the allowlist. The model receives task criteria and source data marked as untrusted.

The helper returns a validated proposal only. It does not apply patches, run tests, publish branches or pull requests, access repository credentials, or settle ledger tasks. Production execution remains disabled until a separately reviewed sandbox runner implements those operations.