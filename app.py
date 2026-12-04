from __future__ import annotations

import inspect
import os
from pathlib import Path
import uvicorn


def _load_local_dotenv(env_file: Path | None = None) -> Path:
    """Load local .env settings so `python app.py` honors PAPERPLANE_PORT/HOST/WORKERS (ID 576)."""
    target = env_file or (Path(__file__).resolve().parent / ".env")
    if os.getenv("PAPERPLANE_SKIP_DOTENV"):
        return target
    if target.is_file():
        try:
            from dotenv import load_dotenv
            load_dotenv(target, override=False)
        except ImportError:
            for raw_line in target.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key and key not in os.environ:
                    os.environ[key] = value.strip().strip("'\"")
    return target


def configured_port(environ: dict[str, str] | None = None) -> int:
    """Honor the hosting platform's assigned port, then the local override."""
    if environ is None:
        _load_local_dotenv()
    environment = os.environ if environ is None else environ
    raw_port = str(environment.get("PORT") or environment.get("PAPERPLANE_PORT") or "8501").strip()
    try:
        port = int(raw_port)
        if not (1 <= port <= 65535):
            raise ValueError("out of TCP range 1..65535")
        return port
    except ValueError as err:
        env_path = Path(__file__).resolve().parent / ".env"
        raise ValueError(f"Invalid PAPERPLANE_PORT/PORT value '{raw_port}'. Edit {env_path} or environment variables.") from err


def build_uvicorn_kwargs(environ: dict[str, str] | None = None) -> dict[str, object]:
    """Build runtime options for uvicorn, avoiding aggressive 5s worker kills under swap/CPU load."""
    env_path = Path(__file__).resolve().parent / ".env"
    if environ is None:
        env_path = _load_local_dotenv(env_path)
    environment = os.environ if environ is None else environ
    raw_workers = str(environment.get("PAPERPLANE_WORKERS") or "4").strip()
    try:
        configured_workers = int(raw_workers)
        if configured_workers < 1:
            raise ValueError("workers must be >= 1")
    except ValueError as err:
        raise ValueError(f"Invalid PAPERPLANE_WORKERS value '{raw_workers}'. Edit {env_path} or environment variables.") from err
    # Uvicorn's multi-process worker startup is not reliable on Windows with
    # Python 3.14/asyncio (it can fail with WinError 10022). Keep the Linux
    # container default at four workers, but always use one process on Windows.
    workers = 1 if os.name == "nt" else max(1, configured_workers)
    host = str(environment.get("PAPERPLANE_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    kwargs: dict[str, object] = {
        "host": host,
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

