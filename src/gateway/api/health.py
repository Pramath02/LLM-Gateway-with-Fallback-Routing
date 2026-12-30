"""Health endpoints for orchestrators and load balancers."""

from fastapi import APIRouter, Request, Response, status

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    """Report that the process is alive.

    Checks no dependencies: restarting the gateway would not fix a broken Redis.
    """
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request, response: Response) -> dict[str, str]:
    """Report whether this replica should receive traffic."""
    if getattr(request.app.state, "ready", False):
        return {"status": "ready"}
    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "not_ready"}
