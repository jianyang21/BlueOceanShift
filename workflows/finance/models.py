"""What the LLM fills from a money question. The source of truth; the extractor validates against it."""
from __future__ import annotations

from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

Metric = Literal["sales", "collections", "compare", "failed_payments", "top_customers", "settlement", "balance"]
Period = Literal["today", "yesterday", "this_week", "last_week", "this_month", "last_month", "custom"]


class FinanceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: Optional[Metric] = Field(
        None, description="sales/collections = money received; compare = sales vs an earlier period; "
                          "failed_payments; top_customers; settlement = money sent to the bank; "
                          "balance = 'how much do I have'. Null if it isn't a money question.")
    period: Period = Field("today", description="The time asked about; 'today' if not said.")
    start: Optional[date] = Field(None, description="Only for period=custom (YYYY-MM-DD).")
    end: Optional[date] = Field(None, description="Only for period=custom (YYYY-MM-DD), inclusive.")
    compare_to: Optional[Literal["previous_period", "same_day_last_week"]] = Field(
        None, description="Only when the user asks to compare; 'vs last week' for a week = previous_period.")
    clarification: Optional[str] = Field(None, description="One short question if the request is unclear.")

    @model_validator(mode="after")
    def _check(self) -> "FinanceQuery":
        if self.metric is None:
            # Not a money question, or a clarifying question ("Which day do you mean?"): nothing is looked up,
            # so the period is irrelevant. The model often says "custom" with no dates here; don't reject that.
            self.period, self.start, self.end, self.compare_to = "today", None, None, None
            return self
        if self.period == "custom":
            if not (self.start and self.end):
                raise ValueError("period 'custom' needs start and end")
            if self.start > self.end:
                raise ValueError("start must be on or before end")
        if self.metric == "compare" and self.compare_to is None:
            self.compare_to = "previous_period"
        return self
