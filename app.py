from __future__ import annotations

import inspect
import os
import uvicorn


def configured_port(environ: dict[str, str] | None = None) -> int:
    """Honor the hosting platform's assigned port, then the local override."""
    environment = os.environ if environ is None else environ
    return int(environment.get("PORT") or environment.get("PAPERPLANE_PORT", "8501"))


def build_uvicorn_kwargs(environ: dict[str, str] | None = None) -> dict[str, object]:
    """Build runtime options for uvicorn, avoiding aggressive 5s worker kills under swap/CPU load."""
    environment = os.environ if environ is None else environ
    configured_workers = int(environment.get("PAPERPLANE_WORKERS", "4"))
    # Uvicorn's multi-process worker startup is not reliable on Windows with
    # Python 3.14/asyncio (it can fail with WinError 10022). Keep the Linux
    # container default at four workers, but always use one process on Windows.
    workers = 1 if os.name == "nt" else max(1, configured_workers)
    kwargs: dict[str, object] = {
        "host": environment.get("PAPERPLANE_HOST", "127.0.0.1"),
        "port": configured_port(environment),
        "workers": workers,
        "reload": False,
        "proxy_headers": False,
    }
    if "timeout_worker_healthcheck" in inspect.signature(uvicorn.Config).parameters:
        kwargs["timeout_worker_healthcheck"] = max(
            5, int(environment.get("PAPERPLANE_WORKER_HEALTHCHECK_TIMEOUT", "60"))
        )
    return kwargs


if __name__ == "__main__":
    uvicorn.run("server:app", **build_uvicorn_kwargs())

