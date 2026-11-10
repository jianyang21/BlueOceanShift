"""
Inventory workflow (to do).

Gate every action first:
    from rbac import authorize, Permission
    d = authorize(phone, Permission.INVENTORY_WRITE)
    if not d:
        return d.reason
"""
