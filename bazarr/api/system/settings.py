# coding=utf-8

import json
import logging

from flask import request, jsonify
from flask_restx import Resource, Namespace
from dynaconf.validator import ValidationError

from api.utils import None_Keys
from app.database import (
    TableLanguagesProfiles,
    TableSettingsLanguages,
    TableSettingsNotifier,
    normalize_profile_items,
    update_profile_id_list,
    database,
    insert,
    update,
    delete,
    select,
)
from app.event_handler import event_stream
from app.host_policy import trusted_proxy_error
from app.proxy_monitor import reset_scheme_mismatch_count
from app.config import (
    settings,
    save_settings,
    get_settings,
    validate_metadata_settings,
    MetadataPersistenceError,
    MetadataFollowupError,
    SettingsFollowupError,
)
from app.scheduler import scheduler  # noqa: F401
from subtitles.indexer.missing_refresh import (
    queue_embedded_reindex_for_profiles,
    queue_missing_subtitles_recalculation,
)
from subtitles.language_profiles import (
    validate_combine_rule,
    CombineRuleError,
    validate_profile_plugin_options,
    validate_profile_anime_prefs,
    split_stored_profile_options,
    encode_profile_storage_options,
    ProfilePluginOptionError,
)
from subtitles.tools.translate.failure_record import clear_failed_translations
from arr_instances.resolution import forget_deleted_language_profiles

from ..password_confirm import (
    password_confirm_refusal,
    password_confirmation_live,
    require_password_confirmation,
)
from ..utils import authenticate

api_ns_system_settings = Namespace(
    "systemSettings", description="System settings API endpoint"
)

# The keys a save may not carry on the API key alone: the post-processing keys
# run a shell command after the next subtitle download, and the login keys
# decide who may sign in, which decides whether this gate applies at all. A
# leaked key that could switch login off would switch the gate off with it.
# The trusted proxy decides whose forwarded address the login throttle counts,
# so a key holder who could change it could pick the address that is counted.
# Disabling the Provider Hub sandbox lowers worker isolation live, enabling
# wildcard CORS opens the API to cross-origin callers after restart, and
# retargeting the subtitle Trash directory directs chmod/mkdir/purge operations
# at a host path.
GATED_SETTINGS_KEYS = frozenset(
    {
        "settings-general-postprocessing_cmd",
        "settings-general-use_postprocessing",
        "settings-subsync-lapse_path",
        "settings-general-subtitle_trash_dir",
        "settings-auth-type",
        "settings-auth-username",
        "settings-auth-password",
        "settings-general-trusted_proxy",
        "settings-general-provider_hub_sandbox",
        "settings-cors-enabled",
    }
)

# Account credentials and API keys live in the users table and are managed on
# Settings > Users (and Account), never through the general settings endpoint.
REJECTED_AUTH_SETTINGS_KEYS = frozenset(
    {
        "settings-auth-apikey",
        "settings-auth-username",
        "settings-auth-password",
    }
)


def _save_touches_rejected_auth_keys(form_keys):
    return any(
        "-".join(str(key).lower().split("-")[:3]) in REJECTED_AUTH_SETTINGS_KEYS
        for key in form_keys
    )


def _settings_key_is_malformed(key):
    """True for a settings key that does not name a setting the way the save writes it.

    The save looks a section up by the exact segment, but creates a missing one
    through the settings library, which strips whitespace and reads dots and
    double underscores as nesting. A key spelled that way would land on a
    setting under a name the checks below do not know, so it is refused.
    Field names below the section are plain mapping keys, where a double
    underscore is legal (a plugin's config field may carry one), so only the
    section is held to that; no segment may be empty, padded or dotted.
    """
    segments = str(key).split("-")
    if segments[0].strip().lower() != "settings":
        return False
    if len(segments) > 1 and "__" in segments[1]:
        return True
    return any(
        not segment or segment != segment.strip() or "." in segment
        for segment in segments[1:]
    )


def _save_needs_password_confirmation(form_keys):
    """True when the save changes a key that runs code or rewrites who may sign in.

    A longer key under a gated setting counts as that setting.
    """
    return any(
        "-".join(str(key).lower().split("-")[:3]) in GATED_SETTINGS_KEYS
        for key in form_keys
    )


def _write_settings_rows(enabled_languages, profiles, notifications):
    """Write the database part of a settings save, once its configuration is saved.

    The rows only. The events and the queued work that follow them are left to
    _after_settings_rows, so an event that cannot go out no longer stops the
    rows after it.
    """
    if len(enabled_languages) != 0:
        database.execute(update(TableSettingsLanguages).values(enabled=0))
        for code in enabled_languages:
            database.execute(
                update(TableSettingsLanguages)
                .values(enabled=1)
                .where(TableSettingsLanguages.code2 == code)
            )

    deleted_profile_ids = []
    signs_only_changed_profile_ids = []
    if profiles is not None:
        existing_ids = database.execute(select(TableLanguagesProfiles.profileId)).all()
        existing = [x.profileId for x in existing_ids]
        for item in profiles:
            combine_rule = item.get("combine")
            combine_value = json.dumps(combine_rule) if combine_rule else None
            has_plugin_options = "plugin_options" in item
            present_anime_keys, validated_anime_prefs = validate_profile_anime_prefs(
                item
            )
            has_storage_update = has_plugin_options or bool(present_anime_keys)
            plugin_options_value = None
            if has_storage_update:
                prior_plugin_opts = {}
                prior_anime_prefs = {}
                if item["profileId"] in existing:
                    prior_row = database.execute(
                        select(TableLanguagesProfiles.plugin_options).where(
                            TableLanguagesProfiles.profileId == item["profileId"]
                        )
                    ).first()
                    if prior_row and prior_row.plugin_options:
                        prior_plugin_opts, prior_anime_prefs = (
                            split_stored_profile_options(prior_row.plugin_options)
                        )
                merged_plugin_opts = (
                    validate_profile_plugin_options(item.get("plugin_options"))
                    if has_plugin_options
                    else prior_plugin_opts
                )
                merged_anime_prefs = dict(prior_anime_prefs)
                merged_anime_prefs.update(validated_anime_prefs)
                if item["profileId"] in existing and bool(
                    prior_anime_prefs.get("ignore_signs_only_tracks")
                ) != bool(merged_anime_prefs.get("ignore_signs_only_tracks")):
                    signs_only_changed_profile_ids.append(int(item["profileId"]))
                plugin_options_value = encode_profile_storage_options(
                    merged_plugin_opts, merged_anime_prefs
                )
            # A client may omit the optional per-language keys, and the
            # migration that adds them runs at startup only. Storing the
            # item as sent left every indexing pass raising KeyError on it
            # until the next restart, so fill them in here instead.
            normalize_profile_items(item["items"])
            if item["profileId"] in existing:
                # Update existing profiles; preserve plugin_options when omitted.
                update_values = dict(
                    name=item["name"],
                    cutoff=item["cutoff"] if item["cutoff"] not in None_Keys else None,
                    items=json.dumps(item["items"]),
                    mustContain=str(item["mustContain"]),
                    mustNotContain=str(item["mustNotContain"]),
                    originalFormat=int(item["originalFormat"])
                    if item["originalFormat"] not in None_Keys
                    else None,
                    tag=item["tag"] if "tag" in item else None,
                    combine=combine_value,
                )
                if has_storage_update:
                    update_values["plugin_options"] = plugin_options_value
                if "provisional_ai_upgrade" in item:
                    update_values["provisional_ai_upgrade"] = bool(
                        item.get("provisional_ai_upgrade")
                    )
                database.execute(
                    update(TableLanguagesProfiles)
                    .values(**update_values)
                    .where(TableLanguagesProfiles.profileId == item["profileId"])
                )
                existing.remove(item["profileId"])
            else:
                # Add new profiles
                database.execute(
                    insert(TableLanguagesProfiles).values(
                        profileId=item["profileId"],
                        name=item["name"],
                        cutoff=item["cutoff"]
                        if item["cutoff"] not in None_Keys
                        else None,
                        items=json.dumps(item["items"]),
                        mustContain=str(item["mustContain"]),
                        mustNotContain=str(item["mustNotContain"]),
                        originalFormat=int(item["originalFormat"])
                        if item["originalFormat"] not in None_Keys
                        else None,
                        tag=item["tag"] if "tag" in item else None,
                        combine=combine_value,
                        plugin_options=plugin_options_value,
                        provisional_ai_upgrade=bool(item.get("provisional_ai_upgrade")),
                    )
                )
        for profileId in existing:
            # Remove deleted profiles
            database.execute(
                delete(TableLanguagesProfiles).where(
                    TableLanguagesProfiles.profileId == profileId
                )
            )
        deleted_profile_ids = list(existing)

        # invalidate cache
        update_profile_id_list.invalidate()

        # A hold the failed-translation record put on an item describes the
        # profile as it was, so a saved profile clears it: the next scan may
        # offer those items again under the new rules.
        clear_failed_translations()

    # Update Notification
    for item in notifications:
        database.execute(
            update(TableSettingsNotifier)
            .values(enabled=int(item["enabled"] is True), url=item["url"])
            .where(TableSettingsNotifier.name == item["name"])
        )

    # Every stored reference to a profile that was just deleted. The
    # editor allocates a new id as max(existing) + 1, so deleting the
    # highest-numbered profile and adding another reuses that id, and a
    # reference left behind would point at an unrelated profile that
    # does exist, which no validation downstream can catch.
    #
    # After save_settings, not before: this reads the configuration, and
    # a user who picks a replacement default and deletes the old profile
    # in the same Apply has the replacement only in the request. Running
    # first would see the profile being replaced, switch the default off,
    # and the untouched enable checkbox is not in the form to turn it
    # back on.
    forget_deleted_language_profiles(deleted_profile_ids)
    return signs_only_changed_profile_ids


def _best_effort(action, *args):
    """Run one step that follows a written save, and report whether it went through.

    A step went through unless it raised or returned False.
    """
    try:
        return action(*args) is not False
    except Exception:
        logging.exception("Settings were saved, but a step after saving them failed")
        return False


def _queue_recalculation():
    """Queue the library-wide missing subtitles recalculation and return whether it was queued."""
    return queue_missing_subtitles_recalculation() is not None


def _queue_embedded_reindex_for_profiles(profile_ids):
    """Queue embedded-subtitle reindexing for profiles whose signs-only filter changed."""
    return queue_embedded_reindex_for_profiles(profile_ids) is not None


def _after_signs_only_profile_changes(signs_only_changed_profile_ids):
    """Queue embedded reindexing when an existing profile toggled ignore_signs_only_tracks."""
    if not signs_only_changed_profile_ids or not settings.general.use_embedded_subs:
        return True
    return _best_effort(
        _queue_embedded_reindex_for_profiles,
        signs_only_changed_profile_ids,
    )


def _after_settings_rows(enabled_languages, profiles):
    """Announce a save whose configuration and rows are written, and queue its work.

    Every step runs whichever other one fails, and none raises: the save is kept
    by now, and Socket.IO refuses every event while its transport is down, which
    must not replace the answer that says so. Returns whether all of them went
    through.
    """
    done = []
    if len(enabled_languages) != 0 or profiles is not None:
        done.append(_best_effort(event_stream, "languages"))

    # Recalculated by a queued job, not here: a library-wide pass inside the
    # request is what made the save slow enough for a proxy to time it out
    # and report a save that went through as "Save failed". After the
    # settings, so the job reads the arr toggles this same save may have
    # changed. The response does not wait for it.
    if profiles is not None:
        done.append(_best_effort(_queue_recalculation))

    # Other open pages reload the settings, as they do after any written save.
    done.append(_best_effort(event_stream, "settings"))
    return all(done)


@api_ns_system_settings.hide
@api_ns_system_settings.route("system/settings")
class SystemSettings(Resource):
    @authenticate
    def get(self):
        data = get_settings()
        data["notifications"] = dict()
        data["notifications"]["providers"] = [
            {"name": x.name, "enabled": x.enabled == 1, "url": x.url}
            for x in database.execute(
                select(
                    TableSettingsNotifier.name,
                    TableSettingsNotifier.enabled,
                    TableSettingsNotifier.url,
                ).order_by(TableSettingsNotifier.name)
            ).all()
        ]

        return jsonify(data)

    @authenticate
    def post(self):
        # Before any validation and before any save: a refused request must
        # leave the settings, and above all the login settings, untouched.
        if any(_settings_key_is_malformed(key) for key in request.form.keys()):
            return "Invalid settings key", 400
        if _save_touches_rejected_auth_keys(request.form.keys()):
            return "Manage accounts under Settings > Users", 400
        if (
            _save_needs_password_confirmation(request.form.keys())
            and not password_confirmation_live()
        ):
            return password_confirm_refusal()
        trusted_proxy_updated = False
        for key in request.form.keys():
            if key.lower() == "settings-general-trusted_proxy":
                trusted_proxy_updated = True
                for trusted_proxy in request.form.getlist(key):
                    proxy_error = trusted_proxy_error(trusted_proxy)
                    if proxy_error:
                        return proxy_error, 400
        try:
            validate_metadata_settings(
                list(zip(request.form.keys(), request.form.listvalues()))
            )
        except ValidationError as error:
            return error.message, 406
        # Everything the request writes to the database is read and checked
        # here and written only once the configuration is on disk. The rows
        # used to go first, and they are not in any transaction the save can
        # undo, so a save refused for its configuration still kept its
        # languages, profiles and notifiers while the user was told it failed.
        enabled_languages = request.form.getlist("languages-enabled")
        languages_profiles = request.form.get("languages-profiles")
        profiles = json.loads(languages_profiles) if languages_profiles else None
        for item in profiles or []:
            # Validate the combine rule at save time and reject it, instead of
            # storing an invalid rule that get_combine_rule then silently drops
            # (returns None), leaving the profile looking configured while
            # auto-combine never runs.
            combine_rule = item.get("combine")
            if combine_rule:
                try:
                    validate_combine_rule(combine_rule, item.get("items") or [])
                except CombineRuleError as error:
                    return (
                        f"Invalid combine rule for profile '{item.get('name')}': {error}",
                        400,
                    )
            if "provisional_ai_upgrade" in item and not (
                item.get("provisional_ai_upgrade") is None
                or isinstance(item.get("provisional_ai_upgrade"), bool)
            ):
                return (
                    f"Invalid provisional_ai_upgrade for profile '{item.get('name')}': must be a boolean or null",
                    400,
                )
            try:
                validate_profile_anime_prefs(item)
            except ProfilePluginOptionError as error:
                return (
                    f"Invalid anime preferences for profile '{item.get('name')}': {error}",
                    400,
                )
            if "plugin_options" in item:
                try:
                    normalized_options = validate_profile_plugin_options(
                        item.get("plugin_options")
                    )
                except ProfilePluginOptionError as error:
                    return (
                        f"Invalid plugin_options for profile '{item.get('name')}': {error}",
                        400,
                    )
                if normalized_options:
                    prior_row = database.execute(
                        select(TableLanguagesProfiles.plugin_options).where(
                            TableLanguagesProfiles.profileId == item.get("profileId")
                        )
                    ).first()
                    prior_options: dict[str, str] = {}
                    if prior_row and prior_row.plugin_options:
                        prior_options, _ = split_stored_profile_options(
                            prior_row.plugin_options
                        )
                    from provider_hub.contributions import resolve_selectable_option

                    for slot, value in normalized_options.items():
                        if value == prior_options.get(slot):
                            continue
                        status, reason = resolve_selectable_option(slot, value)
                        if status in ("ambiguous", "invalid", "missing_when_active"):
                            return (
                                f"Invalid plugin_options.{slot} for profile '{item.get('name')}': {reason}",
                                400,
                            )
        notifications = [
            json.loads(item) for item in request.form.getlist("notifications-providers")
        ]

        try:
            save_settings(zip(request.form.keys(), request.form.listvalues()))
        except MetadataPersistenceError:
            return "Metadata settings could not be saved. Try again.", 503
        except ValidationError as e:
            try:
                event_stream("settings")
            except Exception:
                # Best effort: nothing was saved, and the answer has to say so.
                logging.exception("Settings were refused, and announcing that failed")
            return e.message, 406
        except SettingsFollowupError as error:
            # The configuration did reach the disk; only the refresh after it
            # failed. Its rows follow it, as they do for any saved change.
            refresh_error = error
        else:
            refresh_error = None

        if trusted_proxy_updated:
            reset_scheme_mismatch_count()

        signs_only_changed_profile_ids = _write_settings_rows(
            enabled_languages, profiles, notifications
        )
        applied = _after_settings_rows(enabled_languages, profiles)
        if not _after_signs_only_profile_changes(signs_only_changed_profile_ids):
            applied = False
        if isinstance(refresh_error, MetadataFollowupError):
            return {
                "code": "discover_settings_refresh_failed",
                "message": "Metadata settings were saved, but application refresh failed. Reload settings before retrying.",
            }, 503
        if refresh_error is not None or not applied:
            return {
                "code": "settings_refresh_failed",
                "message": "Settings were saved, but applying them failed. Reload settings before retrying.",
            }, 503
        return "", 204


@api_ns_system_settings.route("system/webhooks/test")
class SystemWebhookTest(Resource):
    @authenticate
    def post(self):
        """Test external webhook connection."""
        try:
            from utilities.autopulse_webhook import test_external_webhook_connection

            success, message = test_external_webhook_connection()

            return {"data": {"success": success, "message": message}}

        except Exception as e:
            return {
                "data": {
                    "success": False,
                    "message": f"Failed to test webhook: {str(e)}",
                }
            }, 400


@api_ns_system_settings.route("system/lapse/test")
class SystemLapseTest(Resource):
    @authenticate
    @require_password_confirmation
    def post(self):
        """Test LAPSE using the submitted, unsaved URL or executable path."""
        from subtitles.tools.lapse import check_lapse

        raw_json = request.get_json(silent=True)
        if raw_json is not None and not isinstance(raw_json, dict):
            return {
                "data": {"success": False, "message": "Invalid request payload"}
            }, 400
        body = raw_json or {}

        raw_url = request.form.get("url") if "url" in request.form else body.get("url")
        raw_path = (
            request.form.get("path") if "path" in request.form else body.get("path")
        )
        if (raw_url is not None and not isinstance(raw_url, str)) or (
            raw_path is not None and not isinstance(raw_path, str)
        ):
            return {
                "data": {
                    "success": False,
                    "message": "LAPSE url and path must be strings",
                }
            }, 400

        url = (raw_url or "").strip()
        path = (raw_path or "").strip()
        try:
            version = check_lapse(url=url, path=path)
        except RuntimeError as error:
            return {"data": {"success": False, "message": str(error)}}

        return {
            "data": {
                "success": True,
                "message": f"Connected to LAPSE {version}",
            }
        }
