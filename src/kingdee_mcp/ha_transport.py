"""Share HTTP/1.1 sockets only. Each request keeps its own HTTPX client and cookies."""
import asyncio
import os
import ssl
from urllib.parse import urlsplit

import httpx
from .site_config import SITE
from . import metrics, dispatch
_enabled = os.getenv("MWE_ERP_DIRECT") == "1"
_pool = {}

def enabled():
    return _enabled

def trust():
    return ssl.create_default_context(cafile=os.environ['MWE_ERP_CA'])

class Borrowed(httpx.AsyncBaseTransport):
    def __init__(self, pool):
        self.pool = pool
    async def handle_async_request(self, request):
        origin = urlsplit(SITE.origin)
        if (request.url.scheme != "https" or request.url.host != origin.hostname
                or (request.url.port or 443) != (origin.port or 443)
                or not request.url.path.lower().startswith("/k3cloud/")):
            raise ValueError('Unexpected ERP origin')
        dispatch.check_write_link()
        with metrics.measure("upstream_headers_ms"):
            return await self.pool.handle_async_request(request)
    async def aclose(self):
        pass

def transport(**kwargs):
    if not _enabled:
        return httpx.AsyncHTTPTransport(**kwargs)
    loop=asyncio.get_running_loop()
    if loop not in _pool:
        _pool[loop]=httpx.AsyncHTTPTransport(verify=trust(),trust_env=False,http1=True,http2=False,
             retries=0,limits=httpx.Limits(max_connections=10,max_keepalive_connections=6,keepalive_expiry=15))
    return Borrowed(_pool[loop])

async def shutdown():
    p=_pool.pop(asyncio.get_running_loop(),None)
    if p is not None:
        await p.aclose()
