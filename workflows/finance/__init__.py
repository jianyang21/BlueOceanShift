"""
Finance workflow: answers about UPI sales and collections from fixed, parameterised queries.

    from workflows.finance import handle
    reply = handle(text, phone)      # authorize(FINANCE_VIEW) -> Groq -> FinanceQuery -> queries -> reply

    python -m workflows.finance --as 919800000001 "innaiku sales evlo?"
"""
from workflows.finance.handler import handle

__all__ = ["handle"]
