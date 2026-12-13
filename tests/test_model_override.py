"""A role's allocated model must reach the HTTP request, not just the roster.

The adapter used to read one ``CLOUDFLARE_MODEL`` value for every role, so the
auditor and engineering could never use different Cloudflare models.
"""
import unittest
from unittest import mock

from openfooty_agents.providers import http_adapters


class ModelOverrideTests(unittest.TestCase):
    def setUp(self):
        self.captured = []

        def fake_generate(provider, prompt, **kwargs):
            config = kwargs.get("config")
            self.captured.append((provider, config))
            model = config.model if config is not None else "<configured>"
            return http_adapters.ModelResponse(provider=provider, model=model, text="ok")

        patcher = mock.patch.object(http_adapters, "generate", fake_generate)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_override_replaces_the_single_environment_model(self):
        with mock.patch.object(
            http_adapters, "load_provider_config",
            lambda name: http_adapters.ProviderConfig(
                provider=name, api_key="k", model="@cf/zai-org/glm-4.7-flash",
                zero_cost_confirmed=True,
            ),
        ):
            response = http_adapters.generate_with_fallback(
                ("cloudflare",), "prompt",
                model_overrides={"cloudflare": "@cf/google/gemma-4-26b-a4b-it"},
            )

        self.assertEqual(response.model, "@cf/google/gemma-4-26b-a4b-it")
        self.assertEqual(self.captured[0][1].model, "@cf/google/gemma-4-26b-a4b-it")

    def test_without_an_override_the_configured_model_is_used(self):
        with mock.patch.object(
            http_adapters, "load_provider_config",
            lambda name: http_adapters.ProviderConfig(
                provider=name, api_key="k", model="@cf/zai-org/glm-4.7-flash",
                zero_cost_confirmed=True,
            ),
        ):
            http_adapters.generate_with_fallback(("cloudflare",), "prompt")

        # No config is built, so the adapter keeps its normal configured model.
        self.assertIsNone(self.captured[0][1])


if __name__ == "__main__":
    unittest.main()
