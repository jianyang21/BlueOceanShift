"""
Inventory workflow (to do).

Gate every action first:
    from rbac import authorize, Permission
    d = authorize(phone, Permission.INVENTORY_WRITE)
    if not d:
        return d.reason
"""


def handle(text: str, phone: str) -> str:
    """Text entry point used by whatsapp/server.py for "Inventory-workflow" messages (see chat.py)."""
    from workflows.inventory.chat import handle as _handle  # imported here: keeps `import workflows.inventory` light
    return _handle(text, phone)
