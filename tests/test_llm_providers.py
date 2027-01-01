from __future__ import annotations

import io
import json
import os
import urllib.error
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock
from unittest.mock import patch

from group_insight import cli
from group_insight.models import StructuredMessage
from group_insight.llm import (
    GeminiClient,
    llm_cache_identity,
    normalize_gemini_api_url,
    normalize_gemini_model,
    normalize_gemini_thinking_level,
    normalize_provider_api_url,
    structured_stage_max_tokens_for_client,
    DeepSeekClient,
    OpenAICompatibleClient,
    OutputTruncatedError,
    build_deepseek_balance_url,
    normalize_chat_completions_url,
)


class GeminiTests(unittest.TestCase):
    @staticmethod
    def response(**fields):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(fields).encode("utf-8")
        return response

    def test_versioned_base_urls_and_credentials(self):
        official = "https://generativelanguage.googleapis.com"
        proxy = "http://proxy.example:8123/gemini"
        for raw, expected in [
            (official, official + "/v1beta"),
            (official + "/v1beta/", official + "/v1beta"),
            (official + "/v1", official + "/v1"),
            (proxy, proxy + "/v1beta"),
            (proxy + "/models", proxy + "/v1beta"),
            (proxy + "/v1/models/old:generateContent?region=x", proxy + "/v1?region=x"),
            (official + "/v1beta/models/abc:generateContent", official + "/v1beta"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_provider_api_url(raw, "gemini"), expected)
        for raw in ("", "ftp://host", "https://:80", "https://a b", "https://host:bad",
                    "https://u:p@host", "https://@host", official + "?key=secret"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                normalize_gemini_api_url(raw)

    def test_model_and_thinking_normalization_and_budget(self):
        self.assertEqual(normalize_gemini_model(" Models/ New/XYZ "), "New/XYZ")
        for model in (" ", "models/  "):
            with self.assertRaisesRegex(ValueError, "模型名称不能为空"):
                GeminiClient("secret", model=model)
        with self.assertRaises(ValueError):
            GeminiClient(" ")
        for level in (None, "", " Auto ", "DEFAULT"):
            self.assertEqual(normalize_gemini_thinking_level(level), "")
        with self.assertRaisesRegex(ValueError, "思考深度"):
            GeminiClient("secret", thinking_level="max")
        identities = set()
        for level in ("", "minimal", "low", "medium", "high", "xhigh"):
            client = GeminiClient("secret", thinking_level=level.upper())
            identities.add(llm_cache_identity(client))
            budget = 32768 if level in ("minimal", "low") else 65536
            self.assertEqual(structured_stage_max_tokens_for_client(client, 32768), budget)
            self.assertEqual(structured_stage_max_tokens_for_client(client, 70000), 70000)
        self.assertEqual(len(identities), 6)

    def test_native_request_and_non_thought_parts(self):
        client = GeminiClient("private-key", model="models/New/ABC +", thinking_level=" High ",
                              api_url="https://proxy.example/gemini?region=a%2Fb")
        response = self.response(modelVersion="models/New/ABC-001", candidates=[{
            "finishReason": "STOP", "content": {"parts": [
                {"thought": True, "text": "hidden"}, {"text": '{"ok":'},
                {"inlineData": {}}, {"text": "true}"},
            ]},
        }])
        with patch("group_insight.llm.urllib.request.urlopen", return_value=response) as send:
            self.assertEqual(client.chat_json("系统", "用户", 1024, 0.1), {"ok": True})
        self.assertEqual(client.last_response_model, "New/ABC-001")
        request = send.call_args.args[0]
        self.assertEqual(request.full_url,
                         "https://proxy.example/gemini/v1beta/models/New%2FABC%20%2B:generateContent?region=a%2Fb")
        self.assertNotIn("private-key", request.full_url)
        headers = {k.lower(): v for k, v in request.header_items()}
        self.assertEqual(headers["x-goog-api-key"], "private-key")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertNotIn("authorization", headers)
        self.assertEqual(json.loads(request.data), {
            "systemInstruction": {"parts": [{"text": "系统"}]},
            "contents": [{"role": "user", "parts": [{"text": "用户"}]}],
            "generationConfig": {
                "temperature": 0.1, "responseMimeType": "application/json", "maxOutputTokens": 1024,
                "thinkingConfig": {"thinkingLevel": "HIGH"},
            },
        })
        config = GeminiClient("secret")._build_payload("s", "u", 0, 0)["generationConfig"]
        self.assertEqual(config, {"temperature": 0, "responseMimeType": "application/json"})

    def test_truncation_stops_even_for_valid_json_or_during_repair(self):
        client = GeminiClient("secret", allow_json_repair=True)
        truncated = self.response(candidates=[{
            "finishReason": "max_tokens", "content": {"parts": [{"text": '{"ok":true}'}]},
        }])
        with patch("group_insight.llm.urllib.request.urlopen", return_value=truncated) as send, \
                patch.object(client, "_repair_json") as repair:
            with self.assertRaisesRegex(OutputTruncatedError, "MAX_TOKENS"):
                client.chat_json("s", "u")
            send.assert_called_once()
            repair.assert_not_called()
        broken = self.response(candidates=[{"content": {"parts": [{"text": '{"ok":'}]}}])
        with patch("group_insight.llm.urllib.request.urlopen", side_effect=[broken, truncated]) as send:
            with self.assertRaises(OutputTruncatedError):
                client.chat_json("s", "u")
            self.assertEqual(send.call_count, 2)

    def test_blocked_and_empty_results_are_not_reports(self):
        client = GeminiClient("secret", max_retries=1)
        for fields, reason in [
            ({"candidates": [], "promptFeedback": {"blockReason": "BLOCKLIST"}}, "BLOCKLIST"),
            ({"candidates": [{"finishReason": "SAFETY", "finishMessage": "blocked"}]}, "SAFETY.*blocked"),
            ({"candidates": [{"content": {"parts": [{"text": "{}", "thought": True}]}}]}, "非思考文本"),
        ]:
            with self.subTest(reason=reason), patch(
                "group_insight.llm.urllib.request.urlopen", return_value=self.response(**fields)
            ), self.assertRaisesRegex(RuntimeError, reason):
                client.chat_json("s", "u")

    @patch("group_insight.llm.time.sleep")
    def test_http_and_runtime_errors_are_redacted_and_retried(self, sleep):
        client = GeminiClient("private-key", max_retries=2)
        for error in (
            urllib.error.HTTPError(client.api_url, 403, "private-key", {}, io.BytesIO(b"private-key")),
            RuntimeError("upstream private-key"),
        ):
            with patch("group_insight.llm.urllib.request.urlopen", side_effect=error) as send:
                with self.assertRaises(RuntimeError) as raised:
                    client.chat_json("s", "u")
                self.assertNotIn("private-key", str(raised.exception))
                self.assertIn("[REDACTED]", str(raised.exception))
                self.assertEqual(send.call_count, 2)

    def test_cli_thinking_precedence_signature_and_truncation_before_archive(self):
        ctx = {"display_name": "测试群", "username": "room@chatroom"}
        message = StructuredMessage(
            "m1", 1, 1798761600, "2027-01-01 08:00:00", "member", "测试成员",
            "测试内容", "text", "room@chatroom", "测试群", "test", {},
        )
        env = {
            "GEMINI_API_KEY": "test-secret", "GEMINI_API_URL": "https://proxy.example/gemini",
            "GEMINI_MODEL": "models/Next", "GEMINI_THINKING_LEVEL": "medium",
        }
        for options, expected in (([], "medium"), (["--gemini-thinking-level", "default"], "")):
            with self.subTest(options=options), TemporaryDirectory() as root:
                args = ["cli", "--provider", "gemini", "--chat", "room@chatroom",
                        "--output-dir", root, "--no-image", "--no-send-after-run", *options]
                truncated = self.response(candidates=[{"finishReason": "MAX_TOKENS"}])
                with patch.dict(os.environ, env), patch("sys.argv", args), \
                        patch.object(cli, "fetch_structured_messages", return_value=(ctx, [message])), \
                        patch.object(cli, "HistoryStore") as history, redirect_stdout(io.StringIO()) as logs, \
                        patch("group_insight.llm.urllib.request.urlopen", return_value=truncated) as send:
                    with self.assertRaises(OutputTruncatedError):
                        cli.main()
                    send.assert_called_once()
                    history.assert_not_called()
                request = send.call_args.args[0]
                self.assertEqual(request.full_url, "https://proxy.example/gemini/v1beta/models/Next:generateContent")
                config = json.loads(request.data)["generationConfig"]
                self.assertEqual(config.get("thinkingConfig"), {"thinkingLevel": "MEDIUM"} if expected else None)
                self.assertIn(f"thinking_level={expected or 'default'}", logs.getvalue())
                self.assertNotIn("test-secret", logs.getvalue())
                signature = json.loads(Path(root, "snapshot", "run_signature.json").read_text(encoding="utf-8"))
                self.assertEqual(signature["llm_provider"], "gemini")
                self.assertEqual(signature["llm_gemini_thinking_level"], expected)
                self.assertFalse(list(Path(root).glob("*.html")))

    def test_cli_uses_only_gemini_credentials_and_model(self):
        with patch.dict(os.environ, {"THINKING": "invalid", "AI_API_KEY": "other"}, clear=True), \
                patch("sys.argv", ["cli", "--provider", "gemini", "--gemini-thinking-level", "low"]):
            args = cli.parse_args()
            self.assertEqual(cli.resolve_llm_runtime_config(args)[:2], ("", "gemini-helium"))
            os.environ.update(GEMINI_API_KEY="gem-key", GEMINI_MODEL="models/Future")
            key, model, thinking, effort = cli.resolve_llm_runtime_config(args)
            client = cli.create_llm_client(key, model, "https://proxy.example", False, thinking, effort,
                                           args.provider, args.gemini_thinking_level)
            self.assertIsInstance(client, GeminiClient)
            self.assertEqual((client.api_key, client.model, client.thinking_level), ("gem-key", "Future", "low"))


class LLMProviderTests(unittest.TestCase):
    def test_length_finish_reason_fails_without_retry_or_repair_even_with_valid_json(self):
        client = OpenAICompatibleClient(
            api_key="secret", model="vendor-model", api_url="https://vendor.example/v1",
            max_retries=3, allow_json_repair=True,
        )
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "choices": [{"finish_reason": "length", "message": {"content": '{"ok": true}'}}],
        }).encode("utf-8")
        with patch("group_insight.llm.urllib.request.urlopen", return_value=response) as request:
            with patch.object(client, "_repair_json") as repair:
                with self.assertRaisesRegex(OutputTruncatedError, "不会保存为完整报告或自动重试"):
                    client.chat_json("system", "user")
        self.assertEqual(request.call_count, 1)
        repair.assert_not_called()

    def test_generic_payload_contains_only_standard_fields(self):
        client = OpenAICompatibleClient(
            api_key="generic-secret",
            model="vendor-model",
            api_url="https://vendor.example/v1",
        )
        payload = client._build_payload("system", "user", 512, 0.1)
        self.assertEqual(client.api_url, "https://vendor.example/v1/chat/completions")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["max_tokens"], 512)
        self.assertNotIn("thinking", payload)
        self.assertNotIn("reasoning_effort", payload)

    def test_deepseek_payload_adds_only_deepseek_capabilities(self):
        client = DeepSeekClient(
            api_key="deepseek-secret",
            model="deepseek-v4-pro",
            api_url="https://api.deepseek.com",
            thinking_enabled=True,
            reasoning_effort="max",
        )
        payload = client._build_payload("system", "user", None, 0.2)
        self.assertEqual(client.api_url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(payload["thinking"], {"type": "enabled"})
        self.assertEqual(payload["reasoning_effort"], "max")
        self.assertEqual(build_deepseek_balance_url(client.api_url), "https://api.deepseek.com/user/balance")

    def test_provider_model_names_accept_new_values_and_reject_blank_values(self):
        deepseek_client = DeepSeekClient(api_key="secret", model="DeepSeek-V5-Preview")
        generic_client = OpenAICompatibleClient(
            api_key="secret", model="vendor-model", api_url="https://vendor.example/v1"
        )
        self.assertEqual(deepseek_client.model, "DeepSeek-V5-Preview")
        self.assertEqual(generic_client.model, "vendor-model")
        with self.assertRaises(ValueError):
            DeepSeekClient(api_key="secret", model="  ")
        with self.assertRaises(ValueError):
            OpenAICompatibleClient(api_key="secret", model="", api_url="https://vendor.example/v1")

    def test_url_normalization_accepts_base_or_full_endpoint(self):
        self.assertEqual(
            normalize_chat_completions_url("https://vendor.example", "openai-compatible"),
            "https://vendor.example/v1/chat/completions",
        )
        self.assertEqual(
            normalize_chat_completions_url(
                "https://vendor.example/openai/v1/chat/completions/", "openai-compatible"
            ),
            "https://vendor.example/openai/v1/chat/completions",
        )
        with self.assertRaises(ValueError):
            normalize_chat_completions_url("https://user:password@vendor.example/v1", "openai-compatible")

    @patch("group_insight.llm.time.sleep", return_value=None)
    def test_json_parse_failure_retries_then_returns_object(self, _sleep):
        client = OpenAICompatibleClient(
            api_key="secret",
            model="vendor-model",
            api_url="https://vendor.example/v1",
            max_retries=2,
        )
        with patch.object(client, "_request_content", side_effect=["not-json", '{"ok": true}']) as request:
            self.assertEqual(client.chat_json("system", "user"), {"ok": True})
        self.assertEqual(request.call_count, 2)

    @patch("group_insight.llm.time.sleep", return_value=None)
    def test_final_error_redacts_api_key(self, _sleep):
        client = OpenAICompatibleClient(
            api_key="must-not-leak",
            model="vendor-model",
            api_url="https://vendor.example/v1",
            max_retries=2,
        )
        with patch.object(client, "_request_content", side_effect=RuntimeError("upstream must-not-leak")):
            with self.assertRaises(RuntimeError) as raised:
                client.chat_json("system", "user")
        self.assertNotIn("must-not-leak", str(raised.exception))
        self.assertIn("[REDACTED]", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
