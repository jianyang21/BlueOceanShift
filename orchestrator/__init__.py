"""Routes an incoming message to one of the workflows (Financial / Inventory / Alerts / Fallback)."""
from orchestrator.classifier import CATEGORY_CRITERIA, classify

__all__ = ["classify", "CATEGORY_CRITERIA"]
