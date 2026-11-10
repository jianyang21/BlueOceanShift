"""
Workflows - one sub-package per orchestrator category.

    workflows/alerts/     Alerts-workflow     (implemented)
    workflows/finance/    Financial-workflow  (to do)
    workflows/inventory/  Inventory-workflow  (to do)

Every workflow must call rbac.authorize(...) before acting. See rbac/__init__.py.
"""
