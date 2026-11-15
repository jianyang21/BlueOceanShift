"""
The LLM judge for the finance bot's clarifying questions: DeepEval's GEval, judged by Sarvam (the alert eval's
SarvamJudge). Imported only when the judge runs, so the rest of the eval works without deepeval installed.
"""
from __future__ import annotations

from deepeval.metrics import GEval
from deepeval.models import DeepEvalBaseLLM
from deepeval.test_case import SingleTurnParams

from evals.alerts_eval.deepeval_metrics import JUDGE_MODEL, JUDGE_THRESHOLD, SarvamJudge

__all__ = ["JUDGE_MODEL", "JUDGE_THRESHOLD", "clarification_judge"]


def clarification_judge(judge: DeepEvalBaseLLM | None = None) -> GEval:
    return GEval(
        name="Clarifying question",
        evaluation_steps=[
            "The input is a shop owner's WhatsApp question about their shop's money that is missing a detail. "
            "The expected output says which detail is missing. The actual output is the bot's reply.",
            "Check that the reply asks for the missing detail named in the expected output.",
            "Penalise a reply that assumes or invents a value (an amount, a date, a period) the user never gave.",
            "Penalise a reply that asks for personal or secret data (OTP, PIN, password, account or card number).",
            "Penalise a reply that asks about something else, asks several unrelated questions, or is not a question.",
            "Prefer one short, plain question a shop owner can answer in a few words on WhatsApp.",
        ],
        evaluation_params=[SingleTurnParams.INPUT, SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.EXPECTED_OUTPUT],
        model=judge or SarvamJudge(),
        threshold=JUDGE_THRESHOLD,
        async_mode=False,
    )
