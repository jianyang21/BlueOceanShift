"""
The DeepEval side of the alert eval: one metric per pipeline stage, and an LLM judge for clarifying questions.

    StageMetric(stage)   deterministic: the stage's expected fields against the answer (scoring.check)
    clarification_judge  DeepEval's GEval, judged by Sarvam: is the question we send back a good one?

DeepEval runs them (evaluate) and gives a score, pass/fail and reason per case and metric; scoring.py turns
that into the report. Telemetry is turned off before deepeval is imported.
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")
os.environ.setdefault("DEEPEVAL_DISABLE_DOTENV", "1")  # our .env is loaded by the project, not by deepeval

from deepeval.metrics import BaseMetric, GEval  # noqa: E402
from deepeval.models import DeepEvalBaseLLM  # noqa: E402
from deepeval.test_case import LLMTestCase, SingleTurnParams  # noqa: E402

from evals.alerts_eval.scoring import STAGE_TEXT, check  # noqa: E402
from evals.retry import on_rate_limit  # noqa: E402
from llm import chat_json, client  # noqa: E402

JUDGE_MODEL = os.getenv("EVAL_JUDGE_MODEL", "sarvam-105b")
JUDGE_REASONING = os.getenv("EVAL_JUDGE_REASONING", "low")  # without thinking, scores for one answer swing 0.3-1.0
JUDGE_MAX_TOKENS = 8192
JUDGE_TIMEOUT_SECONDS = 180  # thinking takes 10-60 s; the bot's own 30 s limit is for people waiting
JUDGE_THRESHOLD = 0.7


class StageMetric(BaseMetric):
    """Pass only if every expected field of this stage matches. Score = share of its fields that match."""

    def __init__(self, stage: str):
        self.stage, self.threshold = stage, 1.0
        self.async_mode, self.verbose_mode, self.include_reason = False, False, True

    def measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        meta = test_case.metadata or {}
        if meta.get("error"):
            self.score, self.success, self.reason = 0.0, False, f"error: {meta['error']}"
            return self.score
        checks = [c for c in check(meta["expected"], json.loads(test_case.actual_output or "{}"))
                  if c.stage == self.stage]
        wrong = [c for c in checks if not c.ok]
        self.score = (len(checks) - len(wrong)) / len(checks) if checks else 1.0
        self.success = not wrong
        self.reason = "; ".join(f"{c.field}: got {c.got!r}, expected {c.expected!r}" for c in wrong) or "all right"
        return self.score

    async def a_measure(self, test_case: LLMTestCase, *args, **kwargs) -> float:
        return self.measure(test_case)

    def is_successful(self) -> bool:
        return bool(self.success)

    @property
    def __name__(self):
        return STAGE_TEXT[self.stage][0]


class SarvamJudge(DeepEvalBaseLLM):
    """DeepEval's judge model, served by Sarvam through llm/ (same key, rate limit and JSON mode)."""

    def __init__(self, model: str = JUDGE_MODEL, reasoning: str = JUDGE_REASONING):
        self.model_name, self.reasoning = model, reasoning
        super().__init__(model)

    def _ask(self, messages: list[dict]) -> str:
        return on_rate_limit(chat_json, messages, model=self.model_name, reasoning=self.reasoning, max_tokens=JUDGE_MAX_TOKENS,
                         timeout=JUDGE_TIMEOUT_SECONDS)

    def load_model(self):
        return client()

    def generate(self, prompt: str, schema=None, **kwargs):
        messages = [{"role": "system", "content": "Answer with one JSON object only."},
                    {"role": "user", "content": prompt}]
        raw = self._ask(messages)
        if schema is None:
            return raw
        try:
            return schema.model_validate_json(raw)
        except ValueError as e:  # one repair round, like the extractors
            messages += [{"role": "assistant", "content": raw},
                         {"role": "user", "content": f"That JSON failed validation:\n{e}\nReturn the corrected JSON only."}]
            return schema.model_validate_json(self._ask(messages))

    async def a_generate(self, prompt: str, schema=None, **kwargs):
        return self.generate(prompt, schema=schema)

    def get_model_name(self, *args, **kwargs) -> str:
        return f"Sarvam {self.model_name}"


def clarification_judge(judge: DeepEvalBaseLLM | None = None) -> GEval:
    return GEval(
        name="Clarifying question",
        evaluation_steps=[
            "The input is a shop owner's WhatsApp request for an alert or reminder that is missing a detail. "
            "The expected output says which detail is missing. The actual output is the bot's reply.",
            "Check that the reply asks for the missing detail named in the expected output.",
            "Penalise a reply that assumes or invents a value (a number, time, day or item) the user never gave.",
            "Penalise a reply that asks about something else, asks several unrelated questions, or is not a question.",
            "Prefer one short, plain question a shop owner can answer in a few words on WhatsApp.",
            "Asking the user to send the whole request again with the detail, and giving an example of how, is "
            "correct and should not be penalised: the bot does not remember the previous message.",
        ],
        evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT],
        model=judge or SarvamJudge(),
        threshold=JUDGE_THRESHOLD,
        async_mode=False,
    )
