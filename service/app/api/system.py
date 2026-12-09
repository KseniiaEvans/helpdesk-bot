"""System endpoints: liveness and Prometheus metrics."""
from fastapi import APIRouter, Request, Response

from app.config import APP_VERSION
from app.observability.metrics import CONTENT_TYPE_LATEST, render_metrics

router = APIRouter()

@router.get("/health")
async def health():
    # version shows which build answers (git SHA), e.g. after a deploy or in a canary
    return {"status": "ok", "version": APP_VERSION}

@router.get("/metrics", include_in_schema=False)  # W6: текстовий формат Prometheus
async def metrics(request: Request):
    body = await render_metrics(request.app.state.redis)
    return Response(content=body, media_type=CONTENT_TYPE_LATEST)
