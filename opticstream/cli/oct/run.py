"""`ops oct run`: serve the OCT deployments and watch the acquisition folder together."""
from __future__ import annotations

import logging
import subprocess
import sys
import threading

from opticstream.cli.oct import oct_cli
from opticstream.cli.oct.watch import watch
from opticstream.utils.polling_watcher import request_shutdown

logger = logging.getLogger(__name__)

_DOCKER_HINT = (
    "Start it with `docker compose --profile server up -d` and set "
    "`prefect config set PREFECT_API_URL=http://127.0.0.1:4200/api`."
)


def check_prefect_api() -> None:
    """Raise SystemExit with a hint when the Prefect API does not answer."""
    from prefect.client.orchestration import get_client
    from prefect.settings import PREFECT_API_URL

    url = PREFECT_API_URL.value()
    if not url:
        raise SystemExit(f"PREFECT_API_URL is not set. {_DOCKER_HINT}")
    try:
        with get_client(sync_client=True) as client:
            error = client.api_healthcheck()
    except Exception as exc:  # connection errors vary by transport
        error = exc
    if error is not None:
        raise SystemExit(f"Prefect API at {url} is not reachable ({error}). {_DOCKER_HINT}")


def serve_command(
    project_name: str,
    deployment_name: str,
    concurrency_limit: int,
    exclude: list[str] | None,
) -> list[str]:
    """`ops oct serve all ...` run with this interpreter."""
    command = [
        sys.executable,
        "-c",
        "from opticstream.cli import main; main()",
        "oct",
        "serve",
        "all",
        project_name,
        "--deployment-name",
        deployment_name,
        "--concurrency-limit",
        str(concurrency_limit),
    ]
    for name in exclude or []:
        command += ["--exclude", name]
    return command


class _ServerMonitor:
    """Stops the watcher when the deployment server exits before we stop it."""

    def __init__(self, server: subprocess.Popen) -> None:
        self.server = server
        self.stopping = threading.Event()
        self.died_with: int | None = None
        self._thread = threading.Thread(target=self._wait, name="serve-monitor", daemon=True)
        self._thread.start()

    def _wait(self) -> None:
        code = self.server.wait()
        if self.stopping.is_set():
            return
        self.died_with = code
        logger.error(
            "The deployment server exited (code %s); stopping the watcher. "
            "Run `ops oct serve all` alone to see why.",
            code,
        )
        request_shutdown()


@oct_cli.command
def run(
    project_name: str,
    folder_path: str,
    *,
    deployment_name: str = "local",
    concurrency_limit: int = 1,
    exclude: list[str] | None = None,
    slice_offset: int = 0,
    stability_seconds: int = 15,
    poll_interval: int = 5,
    direct: bool = True,
    refresh: str | None = None,
    force_resend: bool = False,
    slice: int | None = None,
    acquisition: str | None = None,
    mosaic: int | None = None,
    start_image: int | None = None,
    previews: bool = True,
    batch_previews: bool = False,
    verbose: bool = False,
) -> None:
    """
    Serve the OCT deployments and watch FOLDER_PATH in one command.

    Equivalent to running `ops oct serve all PROJECT_NAME` in one terminal and
    `ops oct watch PROJECT_NAME FOLDER_PATH` in another. The Prefect server itself
    (docker compose) must already be running. Ctrl+C stops both; if the deployment
    server exits on its own, the watcher stops too.

    Watch options (--slice, --mosaic, --start-image, ...) are those of `ops oct watch`;
    --deployment-name, --concurrency-limit and --exclude are those of `ops oct serve all`.
    """
    check_prefect_api()
    server = subprocess.Popen(
        serve_command(project_name, deployment_name, concurrency_limit, exclude)
    )
    logger.info("Started deployment server (pid %s)", server.pid)
    monitor = _ServerMonitor(server)
    try:
        watch(
            project_name,
            folder_path,
            slice_offset=slice_offset,
            stability_seconds=stability_seconds,
            poll_interval=poll_interval,
            direct=direct,
            refresh=refresh,
            force_resend=force_resend,
            slice=slice,
            acquisition=acquisition,
            mosaic=mosaic,
            start_image=start_image,
            previews=previews,
            batch_previews=batch_previews,
            verbose=verbose,
        )
    finally:
        monitor.stopping.set()
        if server.poll() is None:
            logger.info("Stopping deployment server")
            server.terminate()
            try:
                server.wait(timeout=30)
            except subprocess.TimeoutExpired:
                server.kill()
    if monitor.died_with is not None:
        raise SystemExit(f"Deployment server exited with code {monitor.died_with}")
