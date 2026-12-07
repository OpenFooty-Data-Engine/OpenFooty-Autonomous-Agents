# Disposable agent sandbox repository

Create a **private** repository under the `OpenFooty-Data-Engine` organisation with the exact name:

`OpenFooty-Agent-Sandbox`

This repository is the only target permitted by the current autonomous-agent runtime. It must not contain production football data, credentials, or copied project code.

## Initial files

After the empty private repository is created, add these files on `main`:

`README.md`
```markdown
# OpenFooty Agent Sandbox

Private disposable target for controlled acceptance testing of OpenFooty Autonomous Agents.

Only the file `tests/test_agent_sandbox.py` is writable by the agent pilot.
Do not add secrets, production data, or football application code here.
```

`tests/test_agent_sandbox.py`
```python
import unittest


class AgentSandboxAcceptanceTests(unittest.TestCase):
    def test_sandbox_is_ready_for_controlled_agent_work(self):
        self.assertEqual("openfooty-agent-sandbox", "openfooty-agent-sandbox")


if __name__ == "__main__":
    unittest.main()
```

`.github/workflows/sandbox-tests.yml`
```yaml
name: sandbox-tests

on:
  push:
    branches: [main]
  pull_request:
    branches: [main]

permissions:
  contents: read

jobs:
  sandbox-tests:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Run sandbox tests
        run: python -m unittest discover -s tests -v
```

## Runtime boundaries already committed in the central repository

- Approved target: this exact repository name only.
- Writable path: `tests/test_agent_sandbox.py` only.
- Required check: `sandbox-tests`.
- Trusted command: `python -m unittest discover -s tests -v`.
- Owner sign-off: required from `jacksonader003-ship-it`.
- No access to either paused football repository.

Do not enable production dispatch until the separate publisher and read-only tokens are configured, the provider is verified at $0 or a deterministic offline provider path is used, and the complete acceptance evidence is reviewed.
