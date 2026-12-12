# coding=utf-8

import os
import sys
import signal
import warnings
import logging
import errno
from literals import EXIT_INTERRUPT, EXIT_NORMAL, EXIT_PORT_ALREADY_IN_USE_ERROR
from utilities.central import restart_bazarr, stop_bazarr
from utilities.tracemalloc_dumper import install as install_tracemalloc_dumper

from waitress.server import create_server
from threading import RLock
from time import sleep

from api import api_bp
from .ui import ui_bp
from .get_args import args
from .config import settings, base_url
from .database import close_database
from .app import BACKEND_HOST_ENV, create_app, supervisor_token, waitress_server_options
from .host_allowlist import announce_code

app = create_app()
from compat import register as register_compat  # noqa: E402

register_compat(app, base_url=base_url)
app.register_blueprint(api_bp, url_prefix=base_url.rstrip("/") + "/api")
app.register_blueprint(ui_bp, url_prefix=base_url.rstrip("/"))


class Server:
    def __init__(self):
        # Mute DeprecationWarning
        warnings.simplefilter("ignore", DeprecationWarning)
        # Mute Insecure HTTPS requests made to Sonarr and Radarr
        warnings.filterwarnings("ignore", message="Unverified HTTPS request")
        # Mute Python3 BrokenPipeError
        warnings.simplefilter("ignore", BrokenPipeError)

        self.server = None
        self.connected = False
        # docker/supervisor.py pins the backend to loopback: it is the only
        # client, and general.ip is the address of the whole install.
        self.address = os.environ.get(BACKEND_HOST_ENV, "").strip() or str(
            settings.general.ip
        )
        self.port = int(args.port) if args.port else int(settings.general.port)
        self.interrupted = False
        self._close_lock = RLock()
        self._closing = False

        install_tracemalloc_dumper()

        while not self.connected:
            sleep(0.1)
            self.configure_server()

    def configure_server(self):
        try:
            # Thread count: measured on a live 4-instance install, the old
            # inherited threads=100 accounted for 100 of 123 process threads
            # at idle for a single-user UI whose heavy work runs in background
            # schedulers and out-of-process Provider Hub workers. Two things
            # size the pool: the event stream runs Socket.IO in forced
            # long-polling mode (app.py), so every open browser tab parks one
            # worker in a poll, and the subtitle editor's stream/peaks
            # endpoints fan out a handful of concurrent requests. 32 leaves a
            # dozen parked tabs with ample headroom for bursts, and waitress
            # queues rather than drops beyond it. Configurable (4..100) for
            # larger installs via general.web_server_threads.
            # The forwarded headers are parsed in create_app, not by the
            # server: the request-host gate there needs both hostnames a
            # forwarded request carried, the one in the Host header and the
            # one general.trusted_proxy's address named in X-Forwarded-Host.
            # The server passes no proxy options of its own, so a trusted
            # proxy's headers reach the app, which clears them for every
            # other peer itself.
            self.server = create_server(
                app,
                host=self.address,
                port=self.port,
                threads=settings.general.web_server_threads,
                **waitress_server_options(),
            )
            self.connected = True
        except OSError as error:
            if error.errno == errno.EADDRNOTAVAIL:
                logging.exception(
                    "BAZARR cannot bind to specified IP, trying with 0.0.0.0"
                )
                self.address = "0.0.0.0"
                self.connected = False
                super(Server, self).__init__()
            elif error.errno == errno.EADDRINUSE:
                if supervisor_token():
                    # Under the supervisor 6767 is the front listener, or on a
                    # shared network another instance. Exit: the supervisor
                    # restarts the backend on a fresh port.
                    logging.exception(
                        "BAZARR cannot bind to TCP port %s because it's already in use, exiting...",
                        self.port,
                    )
                    self.shutdown(EXIT_PORT_ALREADY_IN_USE_ERROR)
                elif self.port != 6767:
                    logging.exception(
                        "BAZARR cannot bind to specified TCP port, trying with default (6767)"
                    )
                    self.port = 6767
                    self.connected = False
                    super(Server, self).__init__()
                else:
                    logging.exception(
                        "BAZARR cannot bind to default TCP port (6767) because it's already in use, "
                        "exiting..."
                    )
                    self.shutdown(EXIT_PORT_ALREADY_IN_USE_ERROR)
            elif error.errno in [errno.ENOLINK, errno.EAFNOSUPPORT]:
                logging.exception("BAZARR cannot bind to IPv6 (*), trying with 0.0.0.0")
                self.address = "0.0.0.0"
                self.connected = False
                super(Server, self).__init__()
            else:
                logging.exception("BAZARR cannot start because of unhandled exception.")
                self.shutdown()

    def interrupt_handler(self, signum, frame):
        if not self.interrupted:
            # ignore user hammering Ctrl-C; we heard you the first time!
            self.interrupted = True
            status = EXIT_INTERRUPT if signum == signal.SIGINT else EXIT_NORMAL
            self.shutdown(status)

    def start(self) -> int | None:
        """Run the listener and return its exit status, or None if another caller owns exit."""
        self.server.print_listen(
            "BAZARR is started and waiting for requests on: http://{}:{}"
        )
        signal.signal(signal.SIGINT, self.interrupt_handler)
        signal.signal(signal.SIGTERM, self.interrupt_handler)
        try:
            self.server.run()
        except (KeyboardInterrupt, SystemExit):
            self.shutdown()
        except Exception:
            pass
        finally:
            try:
                closed_here = self.close_all()
            except Exception:
                logging.exception("BAZARR listener teardown failed")
                # Preserve Python's exit status for the previously uncaught exception.
                exit_status = 1
            else:
                exit_status = EXIT_NORMAL if closed_here else None
        return exit_status

    def close_all(self):
        # An explicit shutdown can close the listener while start() is
        # running. Its loop exit must not start a second teardown.
        with self._close_lock:
            if self._closing:
                return False
            self._closing = True

        # The webserver first, so a slow stream teardown cannot hold the UI
        # open and unresponsive, then the streams, then the database. Stopping
        # the streams first meant a restart appeared to hang: the server was
        # still accepting requests that blocked on the stream manager's lock.
        from sportarr.sse_client import stop_sportarr_clients

        # ffmpeg renders for OCR run in sessions of their own, so the terminal's
        # Ctrl+C does not reach them; end them here. Nothing to end, and nothing
        # to import, when OCR never ran.
        ocr_decode = sys.modules.get("subtitles.tools.ocr.decode")
        if ocr_decode:
            try:
                ocr_decode.stop_live_renders()
            except Exception:
                pass
        try:
            if self.server:
                print("Closing webserver...")
                self.server.close()
        finally:
            # Stop admitting lookups even if closing the listener fails.
            media_server_links = sys.modules.get("media_servers.links")
            if media_server_links:
                try:
                    media_server_links.shutdown()
                except Exception:
                    pass
        # Translator workers run in processes of their own. Nothing to end, and nothing to import, when the
        # translation runtime was never bound to them.
        translator_binding = sys.modules.get(
            "subtitles.tools.translate.runtime.worker_binding"
        )
        if translator_binding:
            try:
                translator_binding.shutdown()
            except Exception:
                pass
        stop_sportarr_clients()
        print("Closing database...")
        close_database()
        return True

    def shutdown(self, status=EXIT_NORMAL):
        self.close_all()
        stop_bazarr(status)

    def restart(self):
        self.close_all()
        restart_bazarr()


# The one-time code an operator enters on the refused-host page is announced
# to the console at boot, so a hostname refused right after a restart has one
# to use. It appears only on the console, never in bazarr.log.
announce_code()


webserver = Server()
