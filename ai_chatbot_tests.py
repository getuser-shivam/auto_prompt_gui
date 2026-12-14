import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ai_chatbot import AIChatbot


class AIChatbotProviderTests(unittest.TestCase):
    def make_chatbot(self, provider=AIChatbot.PROVIDER_GROQ):
        with patch("ai_chatbot.load_provider_keys", return_value={}):
            return AIChatbot(provider=provider)

    def test_provider_keys_are_isolated_and_legacy_provider_name_migrates(self):
        chatbot = self.make_chatbot()
        chatbot.set_api_key("test-groq-key", AIChatbot.PROVIDER_GROQ)
        chatbot.set_provider("Pollinations (No Signup)")

        self.assertEqual(chatbot.provider, AIChatbot.PROVIDER_POLLINATIONS)
        self.assertEqual(chatbot.get_api_key(AIChatbot.PROVIDER_POLLINATIONS), "")
        self.assertEqual(chatbot.get_api_key(AIChatbot.PROVIDER_GROQ), "test-groq-key")
        with self.assertRaisesRegex(RuntimeError, "Pollinations API key is required"):
            chatbot._authorization_headers()

    def test_groq_uses_active_catalog_and_excludes_audio_only_models(self):
        chatbot = self.make_chatbot()
        response = SimpleNamespace(
            status_code=200,
            json=lambda: {"data": [
                {"id": "openai/gpt-oss-120b"},
                {"id": "openai/gpt-oss-20b"},
                {"id": "whisper-large-v3"},
            ]},
        )
        with patch("ai_chatbot.requests.get", return_value=response) as get:
            models = chatbot.fetch_available_models(AIChatbot.PROVIDER_GROQ, "test-groq-key")

        self.assertEqual(models, ["openai/gpt-oss-120b", "openai/gpt-oss-20b"])
        self.assertEqual(get.call_args.args[0], "https://api.groq.com/openai/v1/models")
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer test-groq-key")

    def test_pollinations_catalog_keeps_only_live_chat_text_models(self):
        chatbot = self.make_chatbot(AIChatbot.PROVIDER_POLLINATIONS)
        response = SimpleNamespace(
            status_code=200,
            json=lambda: {"data": [
                {
                    "id": "openai/gpt-5.4-nano", "category": "text",
                    "supported_endpoints": ["/v1/chat/completions"],
                    "health": {"status": "healthy"},
                },
                {
                    "id": "community/down", "category": "text",
                    "supported_endpoints": ["/v1/chat/completions"],
                    "health": {"status": "down"},
                },
                {
                    "id": "image/only", "category": "image",
                    "supported_endpoints": ["/v1/images/generations"],
                    "health": {"status": "healthy"},
                },
            ]},
        )
        with patch("ai_chatbot.requests.get", return_value=response) as get:
            models = chatbot.fetch_available_models(AIChatbot.PROVIDER_POLLINATIONS)

        self.assertEqual(models, ["openai/gpt-5.4-nano"])
        self.assertEqual(get.call_args.args[0], "https://gen.pollinations.ai/v1/models")

    def test_pollinations_request_uses_its_endpoint_and_its_own_key(self):
        chatbot = self.make_chatbot(AIChatbot.PROVIDER_POLLINATIONS)
        chatbot.set_api_key("test-pollinations-key")
        response = SimpleNamespace(
            status_code=200,
            json=lambda: {"choices": [{"message": {"content": "hello"}}]},
        )
        with patch("ai_chatbot.requests.post", return_value=response) as post:
            reply = chatbot._request_completion([{"role": "user", "content": "hello"}])

        self.assertEqual(reply, "hello")
        self.assertEqual(post.call_args.args[0], "https://gen.pollinations.ai/v1/chat/completions")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer test-pollinations-key")
        self.assertEqual(post.call_args.kwargs["json"]["model"], "openai/gpt-5.4-nano")

    def test_pollinations_402_is_clear_and_not_retried(self):
        chatbot = self.make_chatbot(AIChatbot.PROVIDER_POLLINATIONS)
        chatbot.set_api_key("test-pollinations-key")
        response = SimpleNamespace(
            status_code=402,
            json=lambda: {"error": {"message": "Insufficient pollen balance"}},
            text="",
        )
        with patch("ai_chatbot.requests.post", return_value=response) as post:
            with self.assertRaisesRegex(RuntimeError, "Pollen balance or this key's budget"):
                chatbot.send_message_blocking("test")

        self.assertEqual(post.call_count, 1)

    def test_groq_401_is_not_retried_and_does_not_echo_key(self):
        chatbot = self.make_chatbot()
        secret = "test-groq-key"
        chatbot.set_api_key(secret)
        response = SimpleNamespace(
            status_code=401,
            json=lambda: {"error": {"message": "Invalid API Key"}},
            text="Invalid API Key",
        )
        with patch("ai_chatbot.requests.post", return_value=response) as post:
            with self.assertRaises(RuntimeError) as raised:
                chatbot.send_message_blocking("test")

        self.assertEqual(post.call_count, 1)
        self.assertIn("enter a valid Groq key", str(raised.exception))
        self.assertNotIn(secret, str(raised.exception))

    def test_pollinations_credential_check_does_not_send_a_billable_completion(self):
        chatbot = self.make_chatbot(AIChatbot.PROVIDER_POLLINATIONS)
        key_response = SimpleNamespace(status_code=200, json=lambda: {"valid": True})
        models_response = SimpleNamespace(
            status_code=200,
            json=lambda: {"data": [{
                "id": "openai/gpt-5.4-nano", "category": "text",
                "supported_endpoints": ["/v1/chat/completions"],
                "health": {"status": "healthy"},
            }]},
        )
        with patch("ai_chatbot.requests.get", side_effect=[key_response, models_response]), \
             patch("ai_chatbot.requests.post") as post:
            status = chatbot.verify_connection(AIChatbot.PROVIDER_POLLINATIONS, "test-pollinations-key")

        self.assertIn("Pollinations key accepted", status)
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
