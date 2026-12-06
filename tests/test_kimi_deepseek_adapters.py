import unittest

from openfooty_agents.providers.http_adapters import (
    ProviderConfig, ProviderError, generate, load_provider_config,
)


class KimiDeepSeekAdapterTests(unittest.TestCase):
    def test_direct_paid_apis_are_disabled_even_with_credentials(self):
        configs = {
            "kimi": {"KIMI_API_KEY": "secret", "KIMI_MODEL": "kimi-test"},
            "deepseek": {"DEEPSEEK_API_KEY": "secret", "DEEPSEEK_MODEL": "deepseek-test"},
        }
        for provider, environ in configs.items():
            with self.subTest(provider=provider), self.assertRaises(ProviderError):
                load_provider_config(provider, environ)

    def test_direct_paid_apis_cannot_be_called_with_manual_config(self):
        configs = (
            ProviderConfig("kimi", "secret", "kimi-test", base_url="https://api.moonshot.ai/v1"),
            ProviderConfig("deepseek", "secret", "deepseek-test", base_url="https://api.deepseek.com"),
        )
        for config in configs:
            with self.subTest(provider=config.provider), self.assertRaises(ProviderError):
                generate(config.provider, "Do not send this request", config=config)

    def test_no_direct_paid_request_is_sent(self):
        from unittest.mock import patch
        config = ProviderConfig("deepseek", "secret", "deepseek-test", base_url="https://api.deepseek.com")
        with patch("openfooty_agents.providers.http_adapters._post") as post:
            with self.assertRaises(ProviderError):
                generate("deepseek", "test", config=config)
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
