#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import argparse
import os
import os.path
import sys
import typing
from urllib.parse import urlparse
from urllib.request import url2pathname

try:
    from gunicorn.app.base import BaseApplication
except ImportError:
    BaseApplication = None  # type: ignore[assignment,misc]

from django.contrib.staticfiles.handlers import StaticFilesHandler

sys.path.append(os.path.dirname(__file__))

from core.base.setup import Settings

__all__ = [
    "MediaAndStaticFilesHandler",
    "GunicornApplication",
    "resolve_backend",
    "run_gunicorn",
    "run_waitress",
]


class MediaAndStaticFilesHandler(StaticFilesHandler):
    """WSGI handler that serves both static and media files with CORS headers,
    falling back to the main Django WSGI application.
    """

    def __init__(self, application: typing.Any) -> None:
        super().__init__(application)
        from pandabackup import settings

        self.media_url = urlparse(getattr(settings, "MEDIA_URL", "/media/"))
        self.media_root = getattr(settings, "MEDIA_ROOT", "")

    def _should_handle_media(self, path: str) -> bool:
        return bool(path.startswith(self.media_url.path) and not self.media_url.netloc)

    def serve_media(self, request: typing.Any) -> typing.Any:
        from django.views.static import serve

        rel_path = url2pathname(request.path.removeprefix(self.media_url.path))
        return serve(request, rel_path, document_root=self.media_root, show_indexes=False)

    def get_response(self, request: typing.Any) -> typing.Any:
        from django.core.handlers.exception import response_for_exception
        from django.http import Http404

        if self._should_handle_media(request.path_info):
            try:
                resp = self.serve_media(request)
                resp["Access-Control-Allow-Origin"] = "*"
                return resp
            except Http404 as e:
                return response_for_exception(request, e)
        resp = super().get_response(request)
        resp["Access-Control-Allow-Origin"] = "*"
        return resp

    def __call__(self, environ: dict[str, typing.Any], start_response: typing.Callable) -> typing.Any:
        from django.core.handlers.wsgi import get_path_info

        path = get_path_info(environ)
        if not self._should_handle(path) and not self._should_handle_media(path):
            return self.application(environ, start_response)
        return super(StaticFilesHandler, self).__call__(environ, start_response)


if BaseApplication is not None:

    class GunicornApplication(BaseApplication):
        """Custom Gunicorn Application instance configured from dictionary options."""

        def __init__(self, app: typing.Any, options: dict[str, typing.Any] | None = None) -> None:
            self.options = options or {}
            self.application = app
            super().__init__()

        def load_config(self) -> None:
            for key, value in self.options.items():
                if key in self.cfg.settings and value is not None:
                    self.cfg.set(key.lower(), value)

        def load(self) -> typing.Any:
            return self.application

else:

    class GunicornApplication:  # type: ignore[no-redef]

        def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
            raise RuntimeError("Gunicorn is not installed.")


def _close_pools_and_connections() -> None:
    from django.db import connections

    for conn in connections.all(initialized_only=False):
        if hasattr(conn, "close_pool"):
            try:
                conn.close_pool()
            except Exception:
                pass
    connections.close_all()


def _prepare_wsgi_app(crawler_settings: Settings) -> MediaAndStaticFilesHandler:
    os.environ["DJANGO_SETTINGS_MODULE"] = "pandabackup.settings"

    from pandabackup import settings

    settings.crawler_settings = crawler_settings
    settings.CRAWLER_SETTINGS = crawler_settings
    if hasattr(settings, "configure_database"):
        settings.configure_database(crawler_settings)

    from django.core.wsgi import get_wsgi_application

    wsgi_app = get_wsgi_application()
    settings.WORKERS.start_workers(crawler_settings)
    crawler_settings.create_missing_directories()

    return MediaAndStaticFilesHandler(wsgi_app)


def resolve_backend(
    configured_backend: str | None,
    cli_backend: str | None = None,
    platform: str | None = None,
) -> str:
    """Resolve the WSGI server backend, applying platform and retirement fallbacks."""
    plat = sys.platform if platform is None else platform
    default_backend = "waitress" if plat == "win32" else "gunicorn"
    backend = (cli_backend or configured_backend or default_backend).strip().lower()

    if backend == "cherrypy":
        print(
            f"WARNING: The 'cherrypy' webserver backend has been retired. Falling back to '{default_backend}'. "
            "Update webserver.backend in your settings.",
            file=sys.stderr,
        )
        backend = default_backend

    if backend == "gunicorn" and plat == "win32":
        print("WARNING: Gunicorn is not supported on Windows. Falling back to Waitress backend.", file=sys.stderr)
        backend = "waitress"

    if backend not in ("gunicorn", "waitress"):
        raise ValueError(f"Unsupported webserver backend: {backend!r}. Expected 'gunicorn' or 'waitress'.")

    return backend


def run_gunicorn(crawler_settings: Settings, args: argparse.Namespace) -> None:
    if BaseApplication is None:
        raise RuntimeError("Gunicorn is not installed. Please install gunicorn or choose the waitress backend.")

    app = _prepare_wsgi_app(crawler_settings)

    port = args.port or crawler_settings.webserver.bind_port
    socket_file = args.socket_file or crawler_settings.webserver.socket_file
    bind_address = crawler_settings.webserver.bind_address

    if socket_file:
        bind_target = f"unix:{socket_file}"
        listening_on_message = f"socket file {socket_file}"
    else:
        bind_target = f"{bind_address}:{port}"
        listening_on_message = f"{bind_address}:{port}"

    socket_queue_size = args.socket_queue_size or crawler_settings.webserver.socket_queue_size
    workers = args.workers or crawler_settings.webserver.workers
    threads = args.threads or crawler_settings.webserver.threads
    timeout = getattr(args, "timeout", None) or crawler_settings.webserver.timeout
    keepalive = getattr(crawler_settings.webserver, "keepalive", 65)
    auto_reload = bool(getattr(args, "reload", False) or crawler_settings.webserver.auto_reload)

    def when_ready(server: typing.Any) -> None:
        if socket_file and os.path.exists(socket_file):
            try:
                os.chmod(socket_file, 0o777)
            except OSError:
                pass

    def post_fork(server: typing.Any, worker: typing.Any) -> None:
        _close_pools_and_connections()

    def worker_exit(server: typing.Any, worker: typing.Any) -> None:
        from core.base.db_log_handler import flush_all_db_log_handlers

        flush_all_db_log_handlers(timeout=5.0)
        _close_pools_and_connections()

    log_base_dir = os.path.dirname(crawler_settings.log_location) if crawler_settings.log_location else ""

    access_log = None
    if crawler_settings.webserver.write_access_log:
        access_log = os.path.join(log_base_dir, "access.log") if log_base_dir else "access.log"
    elif crawler_settings.webserver.log_to_screen:
        access_log = "-"

    error_log = "-"
    if not crawler_settings.webserver.log_to_screen and log_base_dir:
        error_log = os.path.join(log_base_dir, "error.log")

    log_level = "info"
    if crawler_settings.log_level and crawler_settings.log_level.lower() in (
        "debug",
        "info",
        "warning",
        "error",
        "critical",
    ):
        log_level = crawler_settings.log_level.lower()
    elif crawler_settings.django_debug_mode:
        log_level = "debug"

    options: dict[str, typing.Any] = {
        "bind": bind_target,
        "backlog": socket_queue_size,
        "workers": workers,
        "threads": threads,
        "timeout": timeout,
        "keepalive": keepalive,
        "proc_name": "pandachaika",
        "loglevel": log_level,
        "accesslog": access_log,
        "errorlog": error_log,
        "reload": auto_reload,
        "when_ready": when_ready,
        "post_fork": post_fork,
        "worker_exit": worker_exit,
    }

    if threads > 1:
        options["worker_class"] = "gthread"

    if crawler_settings.webserver.enable_ssl:
        options["certfile"] = crawler_settings.webserver.ssl_certificate
        options["keyfile"] = crawler_settings.webserver.ssl_private_key

    if args.pidfile:
        options["pidfile"] = args.pidfile

    if args.daemonize:
        options["daemon"] = True

    _close_pools_and_connections()

    print(f"Loading and serving Panda Backup with Gunicorn. Listening on {listening_on_message}")
    GunicornApplication(app, options).run()


def run_waitress(crawler_settings: Settings, args: argparse.Namespace) -> None:
    try:
        import waitress
    except ImportError as exc:
        raise RuntimeError(
            "Waitress is not installed. Install it (e.g. 'uv add waitress' or 'pip install waitress') "
            "or choose the 'gunicorn' backend."
        ) from exc

    app = _prepare_wsgi_app(crawler_settings)

    port = args.port or crawler_settings.webserver.bind_port
    socket_file = args.socket_file or crawler_settings.webserver.socket_file
    bind_address = crawler_settings.webserver.bind_address
    backlog = args.socket_queue_size or crawler_settings.webserver.socket_queue_size
    timeout = getattr(args, "timeout", None) or crawler_settings.webserver.timeout

    if args.threads is not None:
        threads = args.threads
    elif crawler_settings.webserver.threads > 1:
        threads = crawler_settings.webserver.threads
    else:
        threads = max(4, crawler_settings.webserver.workers)

    if crawler_settings.webserver.enable_ssl:
        print(
            "WARNING: Waitress does not support direct SSL termination. Use a reverse proxy (e.g. Nginx) for TLS.",
            file=sys.stderr,
        )
    if getattr(args, "reload", False) or crawler_settings.webserver.auto_reload:
        print(
            "WARNING: Waitress does not support auto_reload. Use 'manage.py runserver' for development auto-reload.",
            file=sys.stderr,
        )
    if args.daemonize:
        print("WARNING: Waitress does not support --daemonize; running in the foreground.", file=sys.stderr)

    serve_kwargs: dict[str, typing.Any] = {
        "threads": threads,
        "backlog": backlog,
        "channel_timeout": timeout,
    }
    if socket_file:
        serve_kwargs["unix_socket"] = socket_file
        serve_kwargs["unix_socket_perms"] = "777"
        listening_on_message = f"socket file {socket_file}"
    else:
        serve_kwargs["host"] = bind_address
        serve_kwargs["port"] = port
        listening_on_message = f"{bind_address}:{port}"

    pidfile_written = False
    if args.pidfile:
        with open(args.pidfile, "w", encoding="utf-8") as pid_handle:
            pid_handle.write(f"{os.getpid()}\n")
        pidfile_written = True

    print(f"Loading and serving Panda Backup with Waitress. Listening on {listening_on_message}")
    try:
        waitress.serve(app, **serve_kwargs)
    finally:
        from core.base.db_log_handler import flush_all_db_log_handlers

        flush_all_db_log_handlers(timeout=5.0)
        _close_pools_and_connections()
        if pidfile_written and args.pidfile and os.path.exists(args.pidfile):
            try:
                os.remove(args.pidfile)
            except OSError:
                pass


if __name__ == "__main__":

    parser = argparse.ArgumentParser(prog="PandaServer")

    parser.add_argument(
        "-c",
        "--config-dir",
        required=False,
        action="store",
        help="Directory to store configuration files. (database, logs, configuration file)",
    )

    parser.add_argument("-p", "--port", type=int, required=False, action="store", help="Override port.")

    parser.add_argument(
        "-s",
        "--socket-file",
        required=False,
        action="store",
        help="Use the specified UNIX socket.",
    )

    parser.add_argument(
        "-d",
        "--daemonize",
        required=False,
        action="store_true",
        default=False,
        help="Run the server as a daemon (Gunicorn only).",
    )

    parser.add_argument(
        "-pf",
        "--pidfile",
        required=False,
        action="store",
        default=None,
        help="Store the process id in the given file.",
    )

    parser.add_argument(
        "--socket-queue-size",
        type=int,
        required=False,
        action="store",
        help="Override socket queue size (backlog).",
    )

    parser.add_argument(
        "--backend",
        "--server",
        choices=["gunicorn", "waitress"],
        required=False,
        action="store",
        help="Override webserver backend (gunicorn or waitress).",
    )

    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        required=False,
        action="store",
        help="Override number of worker processes (Gunicorn).",
    )

    parser.add_argument(
        "-t",
        "--threads",
        type=int,
        required=False,
        action="store",
        help="Override number of threads per worker (Gunicorn) or worker thread count (Waitress).",
    )

    parser.add_argument(
        "--timeout",
        type=int,
        required=False,
        action="store",
        help="Override worker/channel timeout in seconds.",
    )

    parser.add_argument(
        "--reload",
        required=False,
        action="store_true",
        default=False,
        help="Reload the web server when Python files change (Gunicorn only).",
    )

    args = parser.parse_args()

    if args.config_dir:
        crawler_settings = Settings(load_from_disk=True, default_dir=args.config_dir)
        os.environ["PANDA_CONFIG_DIR"] = args.config_dir
    else:
        crawler_settings = Settings(load_from_disk=True)

    backend = resolve_backend(crawler_settings.webserver.backend, args.backend)

    if backend == "gunicorn":
        run_gunicorn(crawler_settings, args)
    else:
        run_waitress(crawler_settings, args)
