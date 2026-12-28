"""An opt-in TLS socket on the same ASGI application and event loop.

The primary server owns signals, lifespan and the IMAP/SMTP workers. Only
the generated Docker override publishes the container port on host loopback.
"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import socket

from starlette.middleware.trustedhost import TrustedHostMiddleware
import uvicorn


@asynccontextmanager
async def local_https(app, settings):
    if not settings.app_aima_tls_dir:
        yield
        return
    path = Path(settings.app_aima_tls_dir)
    port = settings.app_aima_tls_port
    if not settings.app_auth_enabled or not 1024 <= port <= 65535 or settings.debug:
        raise RuntimeError("Local HTTPS requires authentication, a non-privileged port and debug disabled")
    host = "127.0.0.1"
    if settings.app_aima_tls_container:
        if path != Path("/run/community-local") or not Path("/.dockerenv").is_file() or port != 18443:
            raise RuntimeError("Use the local Docker Compose override for container TLS")
        host = "0.0.0.0"
    endpoint = TrustedHostMiddleware(app, allowed_hosts=["127.0.0.1"], www_redirect=False)
    config = uvicorn.Config(
        endpoint, host=host, port=port, proxy_headers=False, access_log=False,
        log_config=None, ws="none", lifespan="off", timeout_graceful_shutdown=2,
        ssl_certfile=str(path / "server.pem"), ssl_keyfile=str(path / "server.key"),
    )
    config.load()
    # Pre-bind before Uvicorn startup so bind failures are ordinary errors,
    # never a sys.exit in a background task. No plaintext fallback.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind((host, port))
        server = uvicorn.Server(config)
        server.lifespan = config.lifespan_class(config)
        await server.startup(sockets=[listener])
        task = asyncio.create_task(server.main_loop())
        try:
            yield
        finally:
            server.should_exit = True
            try:
                await task
            finally:
                await server.shutdown()
