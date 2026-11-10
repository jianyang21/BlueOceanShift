"""
Financial workflow (to do).

Gate every action first:
    from rbac import authorize, Permission
    d = authorize(phone, Permission.FINANCE_WRITE)
    if not d:
        return d.reason
"""
