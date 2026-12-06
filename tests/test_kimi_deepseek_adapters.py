import unittest
from unittest.mock import patch

from openfooty_agents.providers.http_adapters import (
    ProviderConfig, generate, load_provider_config,
)


class KimiDeepSeekAdapterTests(unittest.TestCase):
    def test_provider_configs_use_documented_defaults(self):
        kimi = load_provider_config("kimi", {
            "KIMI_API_KEY": "secret", "KIMI_MODEL": "kimi-test"
        })
        deepseek = load_provider_config("deepseek", {
            "DEEPSEEK_API_KEY": "secret", "DEEPSEEK_MODEL": "deepseek-test"
        })
        self.assertEqual(kimi.base_url, "https://api.moonshot.ai/v1")
        self.assertEqual(deepseek.base_url, "https://api.deepseek.com")

    def test_base_urls_can_be_overridden(self):
        kimi = load_provider_config("kimi", {
            "KIMI_API_KEY": "secret", "KIMI_MODEL": "kimi-test",
            "KIMI_BASE_URL": "https://proxy.example/v1",
        })
        deepseek = load_provider_config("deepseek", {
            "DEEPSEEK_API_KEY": "secret", "DEEPSEEK_MODEL": "deepseek-test",
            "DEEPSEEK_BASE_URL": "https://proxy.example/deepseek",
        })
        self.assertEqual(kimi.base_url, "https://proxy.example/v1")
        self.assertEqual(deepseek.base_url, "https://proxy.example/deepseek")

    def test_kimi_chat_completion_request(self):
        cfg = ProviderConfig("kimi", "secret", "kimi-test", base_url="https://api.moonshot.ai/v1")
        with patch("openfooty_agents.providers.http_adapters._post", return_value={
            "choices": [{"message": {"content": "Kimi response"}}]
        }) as post:
            result = generate("kimi", "Review this evidence", config=cfg)
        self.assertEqual(result.provider, "kimi")
        self.assertEqual(result.text, "Kimi response")
        self.assertEqual(post.call_args.args[0], "https://api.moonshot.ai/v1/chat/completions")
        self.assertEqual(post.call_args.args[2]["Authorization"], "Bearer secret")

    def test_deepseek_chat_completion_request(self):
        cfg = ProviderConfig("deepseek", "secret", "deepseek-test", base_url="https://api.deepseek.com")
        with patch("openfooty_agents.providers.http_adapters._post", return_value={
            "choices": [{"message": {"content": "DeepSeek response"}}]
        }) as post:
            result = generate("deepseek", "Implement this task", config=cfg)
        self.assertEqual(result.provider, "deepseek")
        self.assertEqual(result.text, "DeepSeek response")
        self.assertEqual(post.call_args.args[0], "https://api.deepseek.com/chat/completions")
        self.assertEqual(post.call_args.args[2]["Authorization"], "Bearer secret")

    def test_missing_credentials_fail_closed(self):
        for provider in ("kimi", "deepseek"):
            with self.subTest(provider=provider), self.assertRaises(Exception):
                load_provider_config(provider, {})


if __name__ == "__main__":
    unittest.main()
