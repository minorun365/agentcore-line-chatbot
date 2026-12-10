"""Claude API 優先の切り替え（agent/fallback.py）を、偽のモデルで確かめる。"""

import asyncio
import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
os.environ.setdefault("AWS_DEFAULT_REGION", "ap-northeast-1")

import anthropic  # noqa: E402
import httpx  # noqa: E402

import fallback  # noqa: E402


class Fake:
    def __init__(self, name, error=None):
        self.name, self.error, self.calls = name, error, 0

    async def stream(self, *args, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        yield {"from": self.name}

    def get_config(self):
        return {"model_id": self.name}


def run(model):
    async def go():
        return [e async for e in model.stream([], None, None)]
    return asyncio.run(go())


def status_error(cls, code, message):
    req = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return cls(message, response=httpx.Response(code, request=req), body=None)


class FallbackTest(unittest.TestCase):
    def setUp(self):
        fallback._State.disabled_reason = None
        fallback._State.busy_until = 0.0
        self.orig = fallback.credentials
        fallback.credentials = lambda: "creds"

    def tearDown(self):
        fallback.credentials = self.orig

    def test_primary_answers_first(self):
        primary, bedrock = Fake("api"), Fake("bedrock")
        self.assertEqual(run(fallback.FallbackModel(lambda c: primary, bedrock)), [{"from": "api"}])
        self.assertEqual(bedrock.calls, 0)

    def test_credit_exhausted_switches_for_good(self):
        err = status_error(anthropic.BadRequestError, 400, "Your credit balance is too low")
        primary, bedrock = Fake("api", err), Fake("bedrock")
        model = fallback.FallbackModel(lambda c: primary, bedrock)
        self.assertEqual(run(model), [{"from": "bedrock"}])
        run(model)
        self.assertEqual(primary.calls, 1)  # 2回目は Claude API を呼ばない

    def test_busy_goes_to_bedrock_once(self):
        err = status_error(anthropic.RateLimitError, 429, "rate limited")
        primary, bedrock = Fake("api", err), Fake("bedrock")
        self.assertEqual(run(fallback.FallbackModel(lambda c: primary, bedrock)), [{"from": "bedrock"}])
        self.assertGreater(fallback._State.busy_until, 0)
        self.assertIsNone(fallback._State.disabled_reason)

    def test_switched_off_uses_bedrock_only(self):
        fallback._State.disabled_reason = "switched_off"
        primary, bedrock = Fake("api"), Fake("bedrock")
        self.assertEqual(run(fallback.FallbackModel(lambda c: primary, bedrock)), [{"from": "bedrock"}])
        self.assertEqual(primary.calls, 0)

    def test_config_shows_bedrock_side(self):
        self.assertEqual(fallback.FallbackModel(lambda c: None, Fake("bedrock")).get_config(), {"model_id": "bedrock"})


if __name__ == "__main__":
    unittest.main()


class UsageRecordTests(unittest.TestCase):
    """モデル呼び出しごとの使用量が、道とモデルを付けて EMF の1行で出ること（agent/usage.py）"""

    def setUp(self):
        import io
        import contextlib
        import json
        import usage
        self.usage, self.json = usage, json
        self.out = io.StringIO()
        self.redirect = contextlib.redirect_stdout(self.out)

    def meta_model(self, name):
        u = {"inputTokens": 1_000_000, "outputTokens": 100_000, "cacheReadInputTokens": 1_000_000,
             "cacheWriteInputTokens": 0}

        class M(Fake):
            async def stream(self, *a, **k):
                self.calls += 1
                yield {"contentBlockDelta": {"delta": {"text": "答え"}}}
                yield {"metadata": {"usage": u, "metrics": {"latencyMs": 1}}}
        return M(name)

    def lines(self):
        return [self.json.loads(x) for x in self.out.getvalue().splitlines() if x.startswith("{")]

    def test_bedrock_call_is_recorded_with_cost(self):
        model = fallback.FallbackModel(lambda creds: None, self.meta_model("global.anthropic.claude-sonnet-5-5"))
        with unittest.mock.patch.object(fallback._State, "disabled_reason", "switched_off"), self.redirect:
            events = run(model)
        self.assertEqual(len(events), 2)  # 出来事はそのまま流れる
        (line,) = self.lines()
        self.assertEqual(line["Route"], "bedrock")
        self.assertEqual(line["Model"], "global.anthropic.claude-sonnet-5-5")
        self.assertEqual(line["InputTokens"], 1_000_000)
        self.assertAlmostEqual(line["CostUSD"], 2.0 + 1.0 + 0.1)
        self.assertEqual(line["_aws"]["CloudWatchMetrics"][0]["Namespace"], "AgentCoreLineChatbot")
        self.assertNotIn("答え", self.out.getvalue())  # 会話の中身は出さない

    def test_claude_api_call_is_recorded_as_claude_api(self):
        primary = self.meta_model("claude-sonnet-5-5")
        model = fallback.FallbackModel(lambda creds: primary, Fake("bedrock"))
        with unittest.mock.patch.object(fallback._State, "disabled_reason", None), \
                unittest.mock.patch.object(fallback._State, "busy_until", 0.0), \
                unittest.mock.patch.object(fallback, "credentials", return_value=object()), self.redirect:
            run(model)
        (line,) = self.lines()
        self.assertEqual(line["Route"], "claude_api")
        self.assertEqual(line["Model"], "claude-sonnet-5-5")

    def test_unknown_model_costs_zero(self):
        self.assertEqual(self.usage.usd("something-else", {"inputTokens": 10}), 0.0)
