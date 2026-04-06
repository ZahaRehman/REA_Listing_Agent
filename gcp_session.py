# gcp_session.py
import asyncio
import httpx
from contextlib import asynccontextmanager
from gcp_gemini_client import GCPMLService

svc = GCPMLService(model_name="gemini-2.5-flash-lite", default_mime="application/json")

@asynccontextmanager
async def gcp_client_session(timeout: int = 120):
    client = httpx.AsyncClient(timeout=timeout)
    try:
        yield client
    finally:
        await client.aclose()
