# coding=utf-8

import os
import platform
import logging
import sys

from flask_restx import Resource, Namespace
from tzlocal import get_localzone_name

from radarr.info import get_radarr_info
from sportarr.info import get_sportarr_info
from sonarr.info import get_sonarr_info
from app.get_args import args
from init import startTime
from utilities.build import read_build_stamp

from ..utils import authenticate

api_ns_system_status = Namespace(
    "System Status", description="List environment information and versions"
)


def media_server_statuses():
    """Every media server destination actually in use, with its version.

    Reported as a list rather than as a fixed field per product because these
    are multi-instance: two Embys are two entries. Answered from the cached
    versions, so a slow or unreachable server delays nothing here, and a
    failure to read them at all leaves the rest of the page intact.
    """
    try:
        from app.config import settings
        from app.database import database
        from media_servers.versions import statuses

        return statuses(database, settings)
    except Exception:
        logging.debug("BAZARR cannot collect media server versions")
        return []


@api_ns_system_status.route("system/status")
class SystemStatus(Resource):
    @authenticate
    @api_ns_system_status.response(200, "Success")
    @api_ns_system_status.response(401, "Not Authenticated")
    def get(self):
        """Return environment information and versions"""
        package_version = ""
        if "BAZARR_PACKAGE_VERSION" in os.environ:
            package_version = os.environ["BAZARR_PACKAGE_VERSION"]
        if (
            "BAZARR_PACKAGE_AUTHOR" in os.environ
            and os.environ["BAZARR_PACKAGE_AUTHOR"] != ""
        ):
            package_version = (
                f"{package_version} by {os.environ['BAZARR_PACKAGE_AUTHOR']}"
            )

        build_stamp = read_build_stamp()

        try:
            timezone = get_localzone_name() or "Undefined"
        except Exception:
            timezone = "Exception while getting time zone name."
            logging.exception("BAZARR is unable to get configured time zone name.")

        system_status = {}
        system_status.update({"bazarr_version": os.environ["BAZARR_VERSION"]})
        system_status.update({"package_version": package_version})
        system_status.update({"build_commit": build_stamp.get("commit", "")})
        system_status.update({"build_date": build_stamp.get("date", "")})
        system_status.update({"sonarr_version": get_sonarr_info.version()})
        system_status.update({"radarr_version": get_radarr_info.version()})
        system_status.update({"sportarr_version": get_sportarr_info.version()})
        system_status.update({"media_servers": media_server_statuses()})
        system_status.update({"operating_system": platform.platform()})

        # Check if JIT is enabled (Python 3.13+)
        python_version = platform.python_version()
        jit_status = None
        try:
            # Python 3.13+ has sys._jit module when JIT is available
            if hasattr(sys, "_jit") and hasattr(sys._jit, "is_enabled"):
                jit_enabled = sys._jit.is_enabled()
                jit_status = "JIT enabled" if jit_enabled else "JIT disabled"
            elif os.environ.get("PYTHON_JIT", "0") == "1":
                # Fallback: check environment variable
                jit_status = "JIT requested (env)"
        except Exception:
            pass

        if jit_status:
            python_version = f"{python_version} ({jit_status})"

        system_status.update({"python_version": python_version})
        system_status.update(
            {"database_engine": os.environ.get("BAZARR_DB_ENGINE_VERSION", "")}
        )
        system_status.update(
            {
                "database_migration": os.environ.get(
                    "BAZARR_DB_MIGRATION_VERSION", "unknown"
                )
            }
        )
        system_status.update(
            {
                "bazarr_directory": os.path.dirname(
                    os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
                )
            }
        )
        system_status.update({"bazarr_config_directory": args.config_dir})
        system_status.update({"start_time": startTime})
        system_status.update({"timezone": timezone})
        system_status.update({"cpu_cores": os.cpu_count()})

        # The development plugin source, set only on a side container, is a standing warning.
        from provider_hub.dev_source import dev_source_name

        system_status.update({"dev_plugin_source": dev_source_name()})

        # What confines plugin workers on this host. The probe starts at boot
        # on its own thread; until it has stored a result this reports a
        # pending status instead of running it here. A host that cannot answer
        # reports nothing rather than failing the page. "declared" is never
        # shown as protection.
        try:
            from provider_hub.sandbox import sandbox_status_nowait

            system_status.update({"sandbox": sandbox_status_nowait()})
        except Exception:
            logging.debug("BAZARR cannot collect the worker sandbox status")

        try:
            from compat import compat_active

            system_status.update({"compat_active": compat_active})
        except Exception:
            system_status.update({"compat_active": False})

        # Read the switch first so an off install never consults the runtime.
        # An enabled but unavailable runtime must not look like the legacy settings mode.
        try:
            from app.config import settings

            runtime_v2_on = getattr(settings.translator, "runtime_v2", False) is True
        except Exception:
            runtime_v2_on = False
        if runtime_v2_on:
            try:
                from subtitles.tools.translate.runtime import runtime_v2_enabled

                runtime_ready = runtime_v2_enabled()
            except Exception:
                runtime_ready = False
            if runtime_ready:
                system_status.update({"translation_runtime_v2": True})
            else:
                system_status.update({"translation_runtime_v2_unavailable": True})

        # The gate every translate action asks, with its reason, so the UI can
        # disable its actions with the same answer the queue paths refuse with.
        # The gate never raises: a configuration that cannot be read is just
        # another unavailable translator.
        from subtitles.tools.translate.availability import (
            ai_translator_configured,
            translation_available,
        )

        availability = translation_available()
        system_status.update(
            {
                "translation_availability": {
                    "available": availability.available,
                    "reason": "" if availability.available else availability.reason,
                }
            }
        )
        # The editor's own answer, next to it: the editor translates through
        # the AI Subtitle Translator service whatever the settings page has
        # selected, so its controls read this field and match the 409 its
        # endpoint gives, instead of reading the configured engine's answer,
        # which can differ in both directions.
        editor_availability = translation_available("openrouter")
        system_status.update(
            {
                "editor_translation_availability": {
                    "available": editor_availability.available,
                    "reason": ""
                    if editor_availability.available
                    else editor_availability.reason,
                }
            }
        )

        # Whether an AI translator is set up, which onboarding asks instead of
        # the two answers above: the shipped Google engine always passes the
        # gate. The Discover nudge answers from the same function.
        system_status.update({"ai_translator_configured": ai_translator_configured()})

        try:
            from subtitles import whisper_runtime

            whisper_avail = whisper_runtime.whisper_availability()
        except Exception:
            whisper_avail = {
                "installed": False,
                "transcriber_plugin_installed": False,
                "active": False,
                "enabled": False,
                "configured": False,
                "available": False,
                "plugin_id": "whisper",
                "version": None,
                "reason": "",
            }
        system_status.update(
            {
                "whisper_plugin_installed": bool(whisper_avail.get("installed")),
                "whisper_availability": whisper_avail,
            }
        )

        try:
            from subtitles.tools.lapse import lapse_availability

            lapse_avail = lapse_availability()
        except Exception:
            lapse_avail = {
                "available": False,
                "mode": "unconfigured",
                "target": "",
                "reason": "",
            }
        system_status.update({"lapse_availability": lapse_avail})

        try:
            from provider_hub.egress_router import public_status as egress_public_status

            system_status.update({"egress_proxy": egress_public_status()})
        except Exception:
            logging.debug("BAZARR cannot collect egress proxy status")

        return {"data": system_status}
