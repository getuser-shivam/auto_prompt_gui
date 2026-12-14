#!/usr/bin/env python3
"""
AI Chatbot Module for Auto-Prompt Workflow GUI
Provides AI-powered chat using Pollinations or Groq with provider-specific credentials.
Can help generate, refine, and explain workflow prompts.
"""

import os
import json
import threading
import requests
from pathlib import Path
from typing import Optional, List, Dict, Callable
import logging

from secure_credentials import load_provider_keys, save_provider_keys

logger = logging.getLogger(__name__)


class ProviderAPIError(RuntimeError):
    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class AIChatbot:
    """AI Chatbot with multiple provider support (Pollinations, Groq, etc.)"""

    SYSTEM_PROMPT = """You are an AI assistant embedded in an Auto-Prompt Workflow Runner.
You help users create, refine, and optimize prompts for AI coding editors (Antigravity/Gemini, Windsurf, Cursor).
When the user asks to 'Generate Workflow', output a JSON list of prompts.
Format: ["Prompt 1", "Prompt 2", ...]
When generating workflow steps, number them and keep each prompt focused on one task."""

    PROVIDER_POLLINATIONS = "Pollinations (API Key Required)"
    PROVIDER_GROQ = "Groq (Fast/Key Required)"
    PROVIDERS = [PROVIDER_POLLINATIONS, PROVIDER_GROQ]
    PROVIDER_ALIASES = {
        "Pollinations (No Signup)": PROVIDER_POLLINATIONS,
        "Pollinations": PROVIDER_POLLINATIONS,
        "Groq": PROVIDER_GROQ,
    }
    PROVIDER_ENV = {
        PROVIDER_POLLINATIONS: "POLLINATIONS_API_KEY",
        PROVIDER_GROQ: "GROQ_API_KEY",
    }
    API_URLS = {
        PROVIDER_POLLINATIONS: "https://gen.pollinations.ai/v1/chat/completions",
        PROVIDER_GROQ: "https://api.groq.com/openai/v1/chat/completions",
    }
    MODELS = {
        PROVIDER_POLLINATIONS: ["openai/gpt-5.4-nano"],
        PROVIDER_GROQ: ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"],
    }

    def __init__(self, api_key: str = "", provider: str = "Pollinations (No Signup)", model: str = ""):
        self.MODELS = {name: list(models) for name, models in type(self).MODELS.items()}
        self._provider = self._normalize_provider(provider)
        stored_keys = load_provider_keys()
        self._api_keys = {
            name: stored_keys.get(name) or os.environ.get(self.PROVIDER_ENV[name], "")
            for name in self.PROVIDERS
        }
        if api_key:
            self._api_keys[self._provider] = api_key.strip()
        self._api_key = self._api_keys.get(self._provider, "")
        provider_models = self.MODELS[self._provider]
        self._model_name = model if model in provider_models else provider_models[0]
        self._chat_history: List[Dict[str, str]] = [{"role": "system", "content": self.SYSTEM_PROMPT}]
        self._is_ready = True
        self.on_response: Optional[Callable[[str], None]] = None
        self.on_error: Optional[Callable[[str], None]] = None
        self.on_status: Optional[Callable[[str], None]] = None
        self._project_context: str = ""

    def _initialize(self):
        self._is_ready = True

    @classmethod
    def _normalize_provider(cls, provider: str) -> str:
        provider = cls.PROVIDER_ALIASES.get(provider, provider)
        return provider if provider in cls.PROVIDERS else cls.PROVIDER_POLLINATIONS

    @staticmethod
    def _is_groq(provider: str) -> bool:
        return "Groq" in provider

    def get_api_key(self, provider: Optional[str] = None) -> str:
        return self._api_keys.get(self._normalize_provider(provider or self._provider), "")

    def set_api_key(self, key: str, provider: Optional[str] = None):
        provider = self._normalize_provider(provider or self._provider)
        self._api_keys[provider] = (key or "").strip()
        if provider == self._provider:
            self._api_key = self._api_keys[provider]
        return True

    def persist_api_key(self, provider: Optional[str] = None) -> bool:
        provider = self._normalize_provider(provider or self._provider)
        stored = load_provider_keys()
        key = self._api_keys.get(provider, "")
        if key:
            stored[provider] = key
        else:
            stored.pop(provider, None)
        return save_provider_keys(stored)

    def _authorization_headers(self, provider: Optional[str] = None) -> Dict[str, str]:
        provider = self._normalize_provider(provider or self._provider)
        key = self._api_keys.get(provider, "")
        if not key:
            label = "Groq" if self._is_groq(provider) else "Pollinations"
            raise RuntimeError(f"A {label} API key is required. Enter it in Settings.")
        return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    @staticmethod
    def _response_detail(response) -> str:
        try:
            payload = response.json()
            if isinstance(payload, dict):
                error = payload.get("error", payload)
                if isinstance(error, dict):
                    detail = error.get("message") or error.get("detail") or error.get("code")
                    if detail:
                        return str(detail)[:500]
        except Exception:
            pass
        return (getattr(response, "text", "") or "").strip()[:500]

    def _provider_error(self, provider: str, response) -> str:
        status = response.status_code
        detail = self._response_detail(response)
        secret = self._api_keys.get(provider, "")
        if secret:
            detail = detail.replace(secret, "[redacted]")
        if self._is_groq(provider):
            if status == 401:
                return "Groq rejected this API key (401). Check that it is active and enter a valid Groq key in Settings."
            if status == 404:
                return f"Groq does not offer the selected model (404). Refresh the model list in Settings. {detail}".strip()
            if status == 429:
                return f"Groq rate limit reached (429). Wait and retry. {detail}".strip()
            return f"Groq API Error ({status}): {detail or 'No error details returned.'}"

        if status == 401:
            return "Pollinations rejected this API key (401). Use a Pollinations key; a Groq key cannot authenticate here."
        if status == 402:
            return (
                "Pollinations returned 402: its Pollen balance or this key's budget is exhausted, "
                "or the selected model requires a higher tier. Check the Pollinations account balance and model access."
            )
        if status == 403:
            return f"Pollinations denied this key's permissions (403). {detail}".strip()
        if status == 404:
            return f"Pollinations does not offer the selected model (404). Refresh its model list in Settings. {detail}".strip()
        if status == 429:
            return f"Pollinations rate limit reached (429). Wait and retry. {detail}".strip()
        return f"Pollinations API Error ({status}): {detail or 'No error details returned.'}"

    def fetch_available_models(self, provider: Optional[str] = None, api_key: Optional[str] = None) -> List[str]:
        """Fetch live chat models; authenticate Groq's list, and use Pollinations' public catalog."""
        provider = self._normalize_provider(provider or self._provider)
        if self._is_groq(provider):
            key = (api_key or self._api_keys.get(provider, "")).strip()
            if not key:
                raise RuntimeError("Enter a Groq API key before loading its active model list.")
            response = requests.get(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                timeout=15,
            )
        else:
            response = requests.get("https://gen.pollinations.ai/v1/models", timeout=20)

        if response.status_code != 200:
            raise RuntimeError(self._provider_error(provider, response))
        try:
            payload = response.json()
        except Exception as exc:
            raise RuntimeError(f"{provider} returned an invalid model catalogue: {exc}") from exc

        if self._is_groq(provider):
            raw_models = payload.get("data", []) if isinstance(payload, dict) else []
            models = [
                item.get("id", "") for item in raw_models
                if isinstance(item, dict)
                and item.get("id")
                and not any(token in item.get("id", "").casefold() for token in ("whisper", "orpheus", "playai"))
            ]
        else:
            raw_models = payload.get("data", []) if isinstance(payload, dict) else payload
            models = []
            for item in raw_models if isinstance(raw_models, list) else []:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                endpoints = item.get("supported_endpoints", [])
                health = item.get("health", {}) or {}
                if item.get("category") == "text" and "/v1/chat/completions" in endpoints and health.get("status") != "down":
                    models.append(item["id"])

        models = list(dict.fromkeys(str(model) for model in models if model))
        if not models:
            raise RuntimeError(f"{provider} returned no available chat models.")

        preferred = type(self).MODELS[provider][0]
        if preferred in models:
            models.remove(preferred)
            models.insert(0, preferred)
        self.MODELS[provider] = models
        if provider == self._provider and self._model_name not in models:
            self._model_name = models[0]
        return models

    def verify_connection(self, provider: Optional[str] = None, api_key: Optional[str] = None) -> str:
        """Validate credentials without sending a billable chat completion."""
        provider = self._normalize_provider(provider or self._provider)
        key = (api_key or self._api_keys.get(provider, "")).strip()
        if not key:
            name = "Groq" if self._is_groq(provider) else "Pollinations"
            raise RuntimeError(f"Enter a {name} API key in Settings.")
        if self._is_groq(provider):
            models = self.fetch_available_models(provider, key)
            return f"Groq key accepted; {len(models)} active chat models found."

        response = requests.get(
            "https://gen.pollinations.ai/account/key",
            headers={"Authorization": f"Bearer {key}"},
            timeout=15,
        )
        if response.status_code == 401:
            raise RuntimeError(self._provider_error(provider, response))
        if response.status_code not in (200, 402, 403):
            raise RuntimeError(self._provider_error(provider, response))
        models = self.fetch_available_models(provider)
        if response.status_code == 402:
            return f"Pollinations key authenticated; {len(models)} chat models found, but no Pollen budget is currently available."
        if response.status_code == 403:
            return f"Pollinations key reached account verification, but lacks account details permission; {len(models)} chat models found."
        return f"Pollinations key accepted; {len(models)} chat models found."

    def _request_completion(self, messages: List[Dict[str, str]]) -> str:
        provider = self._provider
        response = requests.post(
            self.API_URLS[provider],
            json={"messages": messages, "model": self._model_name},
            headers=self._authorization_headers(provider),
            timeout=90,
        )
        if response.status_code != 200:
            raise ProviderAPIError(self._provider_error(provider, response), response.status_code)
        try:
            content = response.json()["choices"][0]["message"]["content"]
        except Exception as exc:
            raise RuntimeError(f"{provider} returned an unexpected chat response: {exc}") from exc
        if isinstance(content, list):
            content = "".join(
                str(part.get("text", "")) if isinstance(part, dict) else str(part)
                for part in content
            )
        content = str(content or "").strip()
        if not content:
            raise RuntimeError(f"{provider} returned an empty response.")
        return content

    def set_provider(self, provider: str):
        provider = self._normalize_provider(provider)
        changed = provider != self._provider
        self._provider = provider
        self._api_key = self._api_keys.get(provider, "")
        if changed or self._model_name not in self.MODELS.get(provider, []):
            self._model_name = self.MODELS[provider][0]
        return True

    def set_model(self, model_name: str):
        if model_name in self.MODELS.get(self._provider, []):
            self._model_name = model_name
            return True
        return False

    @property
    def model(self) -> str:
        return self._model_name

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def is_ready(self) -> bool:
        return self._is_ready

    @property
    def status_text(self) -> str:
        icon = "🟢" if self._is_ready else "🔴"
        return f"{icon} {self._provider}"

    def send_message(self, message: str, context: str = "", callback: Callable[[str], None] = None, trigger_on_response: bool = True):
        """Send a message to the chatbot (async — runs in background thread)"""
        thread = threading.Thread(
            target=self._send_message_sync,
            args=(message, context, callback, trigger_on_response),
            daemon=True
        )
        thread.start()

    def _send_message_sync(self, message: str, context: str = "", callback: Callable[[str], None] = None, trigger_on_response: bool = True):
        """Synchronous message send (called from background thread)"""
        try:
            if self.on_status:
                self.on_status("🤔 Thinking...")

            full_message = message
            if context:
                full_message = f"[Current workflow context:\n{context}]\n\nUser: {message}"

            # Prepare messages for API
            current_messages = self._chat_history.copy()
            current_messages.append({"role": "user", "content": full_message})

            reply = ""
            last_err = None
            for attempt in range(3):
                try:
                    reply = self._request_completion(current_messages)
                    break
                except ProviderAPIError as exc:
                    last_err = str(exc)
                    if exc.status_code not in (408, 429, 500, 502, 503, 504):
                        break
                except requests.exceptions.RequestException as exc:
                    last_err = f"Network/Timeout Error: {exc}"
                except Exception as exc:
                    last_err = str(exc)
                    break

                if attempt < 2 and self.on_status:
                    self.on_status(f"🤔 Temporary provider error; retrying ({attempt + 1}/3)...")

            if not reply:
                raise RuntimeError(last_err or "Max retries reached")

            # Update history
            self._chat_history.append({"role": "user", "content": message})
            self._chat_history.append({"role": "assistant", "content": reply})

            if trigger_on_response and self.on_response:
                self.on_response(reply)
            
            if callback:
                callback(reply)

            if self.on_status:
                self.on_status("Ready")

        except Exception as e:
            logger.error(f"Chatbot error: {e}")
            if self.on_error:
                self.on_error(f"Error: {str(e)}")
            if self.on_status:
                self.on_status("❌ Error")

    def send_message_blocking(self, message: str, context: str = "") -> str:
        """Synchronous, blocking message send. Returns the reply text or raises an exception."""
        try:
            if self.on_status:
                self.on_status("🤔 Thinking...")

            full_message = message
            if context:
                full_message = f"[Current workflow context:\n{context}]\n\nUser: {message}"

            current_messages = self._chat_history.copy()
            current_messages.append({"role": "user", "content": full_message})

            reply = ""
            last_err = None
            for attempt in range(3):
                try:
                    reply = self._request_completion(current_messages)
                    break
                except ProviderAPIError as exc:
                    last_err = str(exc)
                    if exc.status_code not in (408, 429, 500, 502, 503, 504):
                        break
                except requests.exceptions.RequestException as exc:
                    last_err = f"Network/Timeout Error: {exc}"
                except Exception as exc:
                    last_err = str(exc)
                    break

                if attempt < 2 and self.on_status:
                    self.on_status(f"🤔 Temporary provider error; retrying ({attempt + 1}/3)...")

            if not reply:
                raise RuntimeError(last_err or "Max retries reached")

            self._chat_history.append({"role": "user", "content": message})
            self._chat_history.append({"role": "assistant", "content": reply})

            if self.on_response:
                self.on_response(reply)
            
            return reply

        except Exception as e:
            logger.error(f"Chatbot blocking error: {e}")
            if self.on_error:
                self.on_error(f"Error: {str(e)}")
            if self.on_status:
                self.on_status("❌ Error")
            raise RuntimeError(str(e))

    def add_history(self, role: str, content: str):
        """Manually add an entry to history (e.g. for logging external editor prompts)"""
        self._chat_history.append({"role": role, "content": content})
        if self.on_response and role == "assistant":
            self.on_response(content)

    def generate_workflow_prompts(self, task_description: str, callback: Optional[Callable[[str], None]] = None) -> None:
        """Ask AI to generate a set of workflow prompts for a task"""
        context_str = f"\n\nPROJECT CONTEXT:\n{self._project_context}" if self._project_context else ""
        prompt = (
            f"Task: {task_description}{context_str}\n\n"
            "Based on the project context above (if any), generate a JSON list of workflow prompts "
            "for the next steps in continuous development.\n"
            "IMPORTANT: Output ONLY the raw JSON list, no markdown, no context. "
            "Example: [\"Step 1\", \"Step 2\", ...]"
        )
        self.send_message(prompt, callback=callback)

    def refine_prompt(self, current_prompt: str, callback: Optional[Callable[[str], None]] = None) -> None:
        """Ask AI to refine a single prompt"""
        prompt = f"Refine this prompt for better AI results: '{current_prompt}'. Return ONLY the refined prompt text."
        self.send_message(prompt, callback=callback, trigger_on_response=False)

    def clear_history(self):
        """Reset the conversation"""
        self._chat_history = [{"role": "system", "content": self.SYSTEM_PROMPT}]

    def get_history(self) -> List[Dict[str, str]]:
        return self._chat_history.copy()

    def set_project_context(self, context: str):
        """Set project-specific knowledge (e.g. README/TODO contents)"""
        self._project_context = context

    def get_project_context(self) -> str:
        return self._project_context


if __name__ == "__main__":
    # Test stub
    pass
