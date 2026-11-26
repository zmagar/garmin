"""The Ollama call: the prompt, the request, the refusals, and the failures.

Every HTTP case runs against a real socket (``tests.support.StubServer``), so what
is asserted is the request that would leave the container -- not a mock's idea of
it.
"""

from __future__ import annotations

import time
import unittest

from collector.briefing import llm
from collector.config import BriefingSettings, ConfigError
from tests.support import StubServer

BODY = "Sleep 7.5 h (106% of usual), deep+REM 91%."


def answer(text: str) -> bytes:
    import json

    return json.dumps({"response": text, "done": True}).encode("utf-8")


class PromptTests(unittest.TestCase):
    def test_the_system_prompt_is_the_documented_text(self):
        self.assertIn("You are rewording a personal health summary", llm.SYSTEM_PROMPT)
        self.assertIn("Keep every number exactly as it is written", llm.SYSTEM_PROMPT)
        self.assertIn("Do not add advice, causes, diagnoses, or medical claims.",
                      llm.SYSTEM_PROMPT)
        self.assertIn("Your first line is the verdict word on its own", llm.SYSTEM_PROMPT)
        self.assertIn("at most 4 lines, each under 70 characters", llm.SYSTEM_PROMPT)
        self.assertIn("If something is missing in the summary, say that it is missing.",
                      llm.SYSTEM_PROMPT)

    def test_the_prompt_carries_the_word_and_the_summary(self):
        prompt = llm.build_prompt("Caution", BODY)
        self.assertTrue(prompt.startswith("Verdict word: Caution\n"))
        self.assertIn(BODY, prompt)
        self.assertIn("warmer but equally plain words", prompt)

    def test_the_default_model_is_local_and_named(self):
        self.assertEqual(llm.DEFAULT_MODEL, "hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q4_K_XL")
        llm.assert_local_model(llm.DEFAULT_MODEL)


class ModelRefusalTests(unittest.TestCase):
    def test_a_cloud_model_is_refused(self):
        for name in ("gpt-oss:120b-cloud", "qwen3:235b:cloud", "SomethingCLOUD:latest"):
            with self.subTest(name):
                with self.assertRaises(llm.Refusal):
                    llm.assert_local_model(name)

    def test_a_local_model_is_fine(self):
        for name in ("llama3.2:3b-instruct-q8_0", llm.DEFAULT_MODEL):
            with self.subTest(name):
                llm.assert_local_model(name)

    def test_a_public_host_is_refused(self):
        for url in ("https://api.openai.com", "http://8.8.8.8:11434",
                    "http://example.com/ollama", "http://1.1.1.1:11434"):
            with self.subTest(url):
                with self.assertRaises(llm.Refusal):
                    llm.assert_local_url(url)

    def test_a_lan_host_is_fine(self):
        for url in ("http://192.168.0.227:11434", "http://127.0.0.1:11434",
                    "http://10.0.0.5:11434", "http://172.16.4.9:11434",
                    "http://ollama:11434", "http://ollama.local:11434"):
            with self.subTest(url):
                llm.assert_local_url(url)

    def test_the_settings_refuse_at_load(self):
        with self.assertRaises(llm.Refusal):
            BriefingSettings.from_env({"BRIEFING_LLM_MODEL": "gpt-oss:120b-cloud"})
        with self.assertRaises(llm.Refusal):
            BriefingSettings.from_env({"BRIEFING_LLM_URL": "https://api.openai.com"})

    def test_an_empty_model_is_allowed_and_means_template_only(self):
        settings = BriefingSettings.from_env({"BRIEFING_LLM_MODEL": ""})
        self.assertFalse(settings.llm_enabled)

    def test_a_bad_clock_setting_is_a_config_error(self):
        with self.assertRaises(ConfigError):
            BriefingSettings.from_env({"BRIEFING_WINDOW_START": "six"})


class RewordTests(unittest.TestCase):
    def settings(self):
        return BriefingSettings.from_env({})

    def test_a_good_answer_comes_back_with_the_model_and_a_duration(self):
        with StubServer(lambda request: (200, answer("Caution\nSleep 7.5 h."))) as stub:
            result = llm.reword(
                body=BODY, light_word="Caution", model=llm.DEFAULT_MODEL,
                url=stub.url, timeout_s=5, keep_alive="5m",
            )
            request = stub.requests[0]
        self.assertEqual(result.text, "Caution\nSleep 7.5 h.")
        self.assertEqual(result.model, llm.DEFAULT_MODEL)
        self.assertGreaterEqual(result.ms, 0)
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.path, "/api/generate")
        payload = request.json()
        self.assertEqual(payload["model"], llm.DEFAULT_MODEL)
        self.assertEqual(payload["system"], llm.SYSTEM_PROMPT)
        self.assertIn(BODY, payload["prompt"])
        self.assertIs(payload["stream"], False)
        self.assertIs(payload["think"], False)
        self.assertEqual(payload["keep_alive"], "5m")
        self.assertEqual(payload["options"]["seed"], 42)
        self.assertLessEqual(payload["options"]["temperature"], 0.5)
        self.assertEqual(request.headers["content-type"], "application/json")

    def test_an_http_error_is_an_llm_error_with_the_code(self):
        with StubServer(lambda request: (500, b"{}")) as stub:
            with self.assertRaises(llm.LlmError) as caught:
                llm.reword(body=BODY, light_word="Caution", model=llm.DEFAULT_MODEL,
                           url=stub.url, timeout_s=5, keep_alive="5m")
        self.assertEqual(caught.exception.reason, "http")
        self.assertEqual(caught.exception.detail, "500")

    def test_a_slow_answer_times_out(self):
        def slow(_request):
            time.sleep(0.5)
            return 200, answer("late")

        with StubServer(slow) as stub:
            with self.assertRaises(llm.LlmError) as caught:
                llm.reword(body=BODY, light_word="Caution", model=llm.DEFAULT_MODEL,
                           url=stub.url, timeout_s=0.15, keep_alive="5m")
        self.assertEqual(caught.exception.reason, "timeout")

    def test_an_empty_response_field_is_an_error(self):
        with StubServer(lambda request: (200, answer("   "))) as stub:
            with self.assertRaises(llm.LlmError) as caught:
                llm.reword(body=BODY, light_word="Caution", model=llm.DEFAULT_MODEL,
                           url=stub.url, timeout_s=5, keep_alive="5m")
        self.assertEqual(caught.exception.reason, "empty")

    def test_a_body_without_json_is_a_parse_error(self):
        with StubServer(lambda request: (200, b"not json")) as stub:
            with self.assertRaises(llm.LlmError) as caught:
                llm.reword(body=BODY, light_word="Caution", model=llm.DEFAULT_MODEL,
                           url=stub.url, timeout_s=5, keep_alive="5m")
        self.assertEqual(caught.exception.reason, "parse")

    def test_a_cloud_model_is_refused_before_the_request(self):
        with StubServer(lambda request: (200, answer("x"))) as stub:
            with self.assertRaises(llm.Refusal):
                llm.reword(body=BODY, light_word="Caution", model="qwen3:235b:cloud",
                           url=stub.url, timeout_s=5, keep_alive="5m")
            self.assertEqual(stub.requests, [])

    def test_an_external_host_is_refused_before_the_request(self):
        with StubServer(lambda request: (200, answer("x"))) as stub:
            with self.assertRaises(llm.Refusal):
                llm.reword(body=BODY, light_word="Caution", model=llm.DEFAULT_MODEL,
                           url="https://api.openai.com", timeout_s=5, keep_alive="5m")
            self.assertEqual(stub.requests, [])


if __name__ == "__main__":
    unittest.main()
