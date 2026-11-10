import os
import sys
from dotenv import load_dotenv
from typesafe_sdk import TypeSafeClient, Choice

load_dotenv()

CATEGORY_CRITERIA = {
    "Financial-workflow": {
        "description": "Processes transactional, monetary, billing, and purchasing activities.",
        "scope": [
            "Payments and payment scheduling",
            "Invoices, billing, and receipts",
            "Purchase orders (PO) and procurement data",
            "Account balances, expense tracking, and financial statements",
            "Associated digital assets (PDFs, images of invoices/receipts)",
        ],
    },
    "Inventory-workflow": {
        "description": "Processes stock management, logistics, warehousing, and physical goods tracking.",
        "scope": [
            "Stock quantities, item counts, and volume updates (e.g., 'cartons', 'number of goods')",
            "Storage, put-away instructions, and warehouse location tracking",
            "Consignments, shipments, and supply chain updates",
            "Associated documents (PDFs, images of packing lists, bills of lading, manifestos)",
        ],
    },
    "Alerts-workflow": {
        "description": "Processes scheduling, reminders, notifications, and time-sensitive triggers.",
        "scope": [
            "Time-specific reminder creation (e.g., 'remind me tomorrow', 'at 3 P.M.')",
            "Event-driven alerts linked to operations (e.g., 'alert me when the consignment arrives')",
            "Task follow-ups and operational notification triggers",
        ],
    },
    "Fallback": {
        "description": "Triggered when a query does not fit the structured definitions.",
        "value": None,
    },
}


def classify(text: str) -> str:
    """Route a message to one of the workflow categories."""
    client = TypeSafeClient(
        api_key=os.getenv("JEV_API_KEY"),  # OpenRouter key
        base_url="https://openrouter.ai/api",
        model="typesafe/jev-1.13",
    )
    with client:
        response = client.system_one(
            state={"document": text},
            questions={
                "category": Choice(
                    instructions="What is this ticket about?",
                    criteria=CATEGORY_CRITERIA,
                )
            },
        )
    return response.choices["category"].choice


if __name__ == "__main__":
    msg = " ".join(sys.argv[1:]) or "I was charged twice. Please fix this ASAP."
    print(classify(msg))
