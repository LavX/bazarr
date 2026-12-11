# coding=utf-8

from flask import Blueprint, url_for
from flask_restx import Api, apidoc

from .badges import api_ns_list_badges
from .episodes import api_ns_list_episodes
from .files import api_ns_list_files
from .history import api_ns_list_history
from .movies import api_ns_list_movies
from .providers import api_ns_list_providers
from .series import api_ns_list_series
from .sources import api_ns_list_sources
from .sports import api_ns_list_sports
from .subtitles import api_ns_list_subtitles
from .system import api_ns_list_system
from .webhooks import api_ns_list_webhooks
from .plex import api_ns_list_plex
from .jellyfin import api_ns_list_jellyfin
from .emby import api_ns_list_emby
from .silo import api_ns_list_silo
from .translator import api_ns_list_translator
from .editor import api_ns_list_editor
from .provider_hub import api_ns_list_provider_hub
from .plugins import api_ns_list_plugins
from .distribution_hub import api_ns_list_distribution_hub
from .discover import api_ns_list_discover
from .seerr import api_ns_list_seerr
from .whisper import api_ns_list_whisper
from .swaggerui import swaggerui_api_params

api_ns_list = [
    api_ns_list_badges,
    api_ns_list_episodes,
    api_ns_list_files,
    api_ns_list_history,
    api_ns_list_movies,
    api_ns_list_providers,
    api_ns_list_series,
    api_ns_list_sources,
    api_ns_list_sports,
    api_ns_list_subtitles,
    api_ns_list_system,
    api_ns_list_webhooks,
    api_ns_list_plex,
    api_ns_list_jellyfin,
    api_ns_list_emby,
    api_ns_list_silo,
    api_ns_list_translator,
    api_ns_list_editor,
    api_ns_list_provider_hub,
    api_ns_list_plugins,
    api_ns_list_distribution_hub,
    api_ns_list_discover,
    api_ns_list_seerr,
    api_ns_list_whisper,
]

# The v2 translation runtime's routes exist only while its switch is on, and a switched-off boot does not
# import them. Each route also answers 404 on its own while the runtime is off or its tables are missing.
from app.config import settings  # noqa: E402

if getattr(settings.translator, "runtime_v2", False) is True:
    from .translation import api_ns_list_translation

    api_ns_list.append(api_ns_list_translation)

authorizations = {"apikey": {"type": "apiKey", "in": "header", "name": "X-API-KEY"}}

api_bp = Blueprint("api", __name__, url_prefix="/api")

# App-wide, not blueprint-wide, on purpose: the router builds the automatic
# OPTIONS answer and the 405 of an unsupported method outside the blueprint,
# and the editor's no-store routes must stay no-store on those answers too.
from .utils import register_editor_no_store  # noqa: E402

register_editor_no_store(api_bp)


@apidoc.apidoc.add_app_template_global
def swagger_static(filename):
    return url_for("ui.swaggerui_static", filename=filename)


api = Api(
    api_bp,
    authorizations=authorizations,
    security="apikey",
    validate=True,
    **swaggerui_api_params,
)

for api_ns in api_ns_list:
    for item in api_ns:
        api.add_namespace(item, "/")
