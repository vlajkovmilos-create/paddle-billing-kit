from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from fastapi import Depends, HTTPException, status

if TYPE_CHECKING:
    from paddle_billing_kit.service import PaddleBilling


def make_require_plan(billing: "PaddleBilling", min_plan: str) -> Callable[..., Awaitable[str]]:
    settings = billing.settings
    # Fail at import/startup time on a typo, not on the first request.
    required_rank = settings.plan_rank(min_plan)
    if billing._current_user_id is None:
        raise RuntimeError("PaddleBilling(current_user_id=...) is required to use require_plan()")

    async def require_plan_dependency(user_id: Any = Depends(billing._current_user_id)) -> str:
        if user_id is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
        plan = await billing.get_active_plan(user_id)
        if settings.plan_rank(plan) < required_rank:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail={"error": "plan_required", "required_plan": min_plan, "current_plan": plan},
            )
        return plan

    return require_plan_dependency
