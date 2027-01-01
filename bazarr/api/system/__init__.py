# coding=utf-8

from .system import api_ns_system
from .searches import api_ns_system_searches
from .account import api_ns_system_account
from .announcements import api_ns_system_announcements
from .backups import api_ns_system_backups
from .tasks import api_ns_system_tasks
from .logs import api_ns_system_logs
from .status import api_ns_system_status
from .health import api_ns_system_health
from .ping import api_ns_system_ping
from .releases import api_ns_system_releases
from .settings import api_ns_system_settings
from .audio_languages import api_ns_system_audio_languages
from .languages import api_ns_system_languages
from .languages_profiles import api_ns_system_languages_profiles
from .notifications import api_ns_system_notifications
from .jobs import api_ns_system_jobs
from .compat_admin import api_ns_compat_admin
from .arr_instances import api_ns_system_arr_instances
from .media_sources import api_ns_system_media_sources

from .media_server_instances import api_ns_system_media_server_instances
from .media_server_links import api_ns_system_media_server_links
from .users import api_ns_system_users
from .roles import api_ns_system_roles
from .session import api_ns_system_session
from .passkeys import api_ns_system_passkeys

api_ns_list_system = [
    api_ns_system_media_server_instances,
    api_ns_system_media_server_links,
    api_ns_system,
    api_ns_system_account,
    api_ns_system_announcements,
    api_ns_system_audio_languages,
    api_ns_system_backups,
    api_ns_system_health,
    api_ns_system_languages,
    api_ns_system_languages_profiles,
    api_ns_system_logs,
    api_ns_system_notifications,
    api_ns_system_ping,
    api_ns_system_releases,
    api_ns_system_searches,
    api_ns_system_settings,
    api_ns_system_status,
    api_ns_system_tasks,
    api_ns_system_jobs,
    api_ns_compat_admin,
    api_ns_system_arr_instances,
    api_ns_system_media_sources,
    api_ns_system_users,
    api_ns_system_roles,
    api_ns_system_session,
    api_ns_system_passkeys,
]
