import json
import unittest
from pathlib import Path

from openfooty_agents.providers.readiness import PROVIDER_REQUIREMENTS


class ProviderManifestTests(unittest.TestCase):
    def test_manifest_matches_the_runtime_requirements(self):
        manifest = json.loads(
            Path("config/provider_manifest.json").read_text(encoding="utf-8")
        )
        for provider, required in PROVIDER_REQUIREMENTS.items():
            self.assertIn(provider, manifest)
            self.assertEqual(manifest[provider]["required"], list(required))
            self.assertEqual(
                manifest[provider]["keyless"],
                not any(name.endswith(("_API_KEY", "_API_TOKEN", "_TOKEN")) for name in required),
            )


if __name__ == "__main__":
    unittest.main()
