# coding=utf-8
"""History and blacklist rows for source items.

Written by the caller that did the work (the search job, a manual download, a sync), never inside
``process_subtitle``. Every row carries snapshots of the item's path and titles and of the source's name, so it
stays meaningful once the item or the source is deleted and its links are NULL.
"""

import ast
import logging
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace

import sqlalchemy as sa

from app.config import settings
from app.database import get_profiles_list
from app.event_handler import event_stream
from subliminal_patch.score import MAX_SCORES
from subtitles.score_override import MANUAL_SCORE_ACTION
from subtitles.tools.subsync_engines import regular_subtitle_version

from . import identity, repository
from .analysis import local_content_stamp
from .context import SourceItemContext, source_item_publication
from .db import handle, lock_source_release, source_transaction
from .wanted import arr_claim_blocks_wanted, automatic_items


def usable_subtitle_entry(entry):
    """A stored subtitle entry with a language and a path, which is None for an embedded track."""
    return (
        isinstance(entry, (list, tuple))
        and len(entry) >= 2
        and isinstance(entry[0], str)
        and (entry[1] is None or isinstance(entry[1], str))
    )


def _stored_subtitles(raw):
    """Read usable subtitle entries without letting corrupt stored data break a page or job."""
    try:
        entries = ast.literal_eval(raw) if raw else []
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return []
    if not isinstance(entries, list):
        return []
    return [(entry[0], entry[1]) for entry in entries if usable_subtitle_entry(entry)]


def source_provider_release(source, history_id, provider, subs_id, target):
    history = repository.History.c
    return (
        handle(target)
        .execute(
            sa.select(
                history.provider,
                history.subs_id,
                history.language,
                history.video_path,
                history.subtitles_path,
                history.published_file_version,
            ).where(
                history.id == history_id,
                history.item_id == source.item_id,
                history.source_id == source.source_id,
                history.item_kind == source.kind,
                history.action.in_((1, 2, 3)),
                history.provider == provider,
                history.subs_id == subs_id,
            )
        )
        .first()
    )


def current_source_release_version(
    source, path, language, history_id, provider, subs_id, target
):
    """Match a current sidecar to the version captured by its provider writer."""
    release = source_provider_release(source, history_id, provider, subs_id, target)
    if release is None or (
        release.video_path,
        release.subtitles_path,
        release.language,
    ) != (source.path, path, language):
        return None
    version = regular_subtitle_version(path)
    return (
        version
        if version is not None and list(version) == release.published_file_version
        else None
    )


def exclude_source_history_release(source, history_id, provider, subs_id):
    """Exclude a confirmed provider release independently of its sidecar."""
    with source_item_publication(source, release=(source.kind, provider, subs_id)) as (
        current,
        connection,
    ):
        if current is None:
            return False
        release = source_provider_release(
            current, history_id, provider, subs_id, connection
        )
        if release is None:
            return False
        blacklist = repository.Blacklist.c
        already_excluded = connection.scalar(
            sa.select(
                sa.exists().where(
                    blacklist.item_id == current.item_id,
                    blacklist.source_id == current.source_id,
                    blacklist.item_kind == current.kind,
                    blacklist.provider == release.provider,
                    blacklist.subs_id == release.subs_id,
                )
            )
        )
        if already_excluded:
            return True
        blacklist_log_source(
            current,
            release.provider,
            release.subs_id,
            release.language,
            target=connection,
        )
    event_stream(type=f"{source.publication_type}-blacklist")
    return True


def _source_upgrade_query():
    from subtitles.upgrade import (
        EMBEDDED_SOURCE_ACTION,
        UPLOAD_ACTION,
        _FILE_WRITING_ACTIONS,
        _ai_translated_subtitles_are_upgrade_candidates,
        _retirement_evidence_actions,
        get_queries_condition_parameters,
        latest_row_actions,
    )

    table, items = repository.History, repository.Items.c
    history = table.c
    newer = table.alias("newer_source_history").c
    minimum_timestamp, actions = get_queries_condition_parameters()
    after = sa.or_(
        newer.timestamp > history.timestamp,
        sa.and_(newer.timestamp == history.timestamp, newer.id > history.id),
    )
    same_language = sa.or_(
        newer.language == history.language,
        newer.language == history.language + ":hi",
        newer.language + ":hi" == history.language,
    )
    # A file another operation replaced cannot be upgraded using the old score.
    replaces_file = sa.and_(
        newer.subtitles_path == history.subtitles_path,
        newer.action.in_((*_FILE_WRITING_ACTIONS, MANUAL_SCORE_ACTION)),
    )
    replaces_language = sa.and_(
        newer.language == history.language,
        newer.action.in_(latest_row_actions(actions)),
    )
    changes = [replaces_file, replaces_language]
    if settings.general.use_embedded_subs:
        changes.append(sa.and_(newer.action == EMBEDDED_SOURCE_ACTION, same_language))
    superseded = (
        sa.select(newer.id)
        .where(
            newer.item_id == history.item_id,
            newer.video_path == history.video_path,
            after,
            sa.or_(*changes),
        )
        .correlate(table)
        .exists()
    )

    upgraded = table.alias("upgraded_source_history").c
    upgraded_already = (
        sa.select(upgraded.id)
        .where(
            upgraded.upgradedFromId == history.id, upgraded.item_id == history.item_id
        )
        .correlate(table)
        .exists()
    )

    retired = table.alias("retired_translation_source_history").c
    replacement_actions = _retirement_evidence_actions(actions)
    retired_translation = (
        sa.select(retired.id)
        .where(
            retired.item_id == history.item_id,
            retired.video_path == history.video_path,
            retired.timestamp > minimum_timestamp,
            retired.action.in_(replacement_actions),
            sa.or_(
                retired.language == history.language,
                retired.language == history.language + ":hi",
                retired.language + ":hi" == history.language,
            ),
            sa.or_(
                retired.action != UPLOAD_ACTION, retired.timestamp >= history.timestamp
            ),
        )
        .correlate(table)
        .exists()
    )

    from subtitles.translation_origin import GENERATED_SUBTITLE_PROVIDERS

    max_score = sa.case(
        (items.kind == "episode", MAX_SCORES["episode"]), else_=MAX_SCORES["movie"]
    )
    low_score = [
        sa.and_(history.score.is_(None), history.action == 6),
        history.score < sa.func.coalesce(history.score_out_of, max_score) - 3,
    ]
    if _ai_translated_subtitles_are_upgrade_candidates():
        low_score.append(
            sa.and_(
                history.action != 6,
                sa.or_(
                    history.provider.is_(None),
                    sa.func.lower(history.provider).notin_(
                        GENERATED_SUBTITLE_PROVIDERS
                    ),
                ),
                sa.or_(history.ai_translated == 1, history.machine_translated == 1),
            )
        )

    return (
        automatic_items(
            history.id,
            history.item_id,
            history.item_title,
            history.video_path,
            history.language,
            history.score,
            history.score_out_of,
            history.subtitles_path,
            history.upgradedFromId,
            items.created_at,
            items.subtitles,
            include_profile=True,
        )
        .join(
            table,
            sa.and_(
                history.item_id == items.id,
                history.source_id == items.source_id,
                history.item_kind == items.kind,
                history.video_path == items.path,
            ),
        )
        .where(
            history.timestamp > minimum_timestamp,
            history.action.in_(actions),
            sa.or_(*low_score),
            history.subtitles_path.is_not(None),
            history.language.is_not(None),
            ~superseded,
            ~upgraded_already,
            sa.or_(history.action != 6, ~retired_translation),
        )
    )


def source_upgrade_candidates(
    *, item_ids=None, history_ids=None, target=None, check_arr_path=True
):
    """Select current provider subtitles that can be replaced, including items with nothing missing."""
    if not settings.general.upgrade_subs:
        return []

    from subtitles.upgrade import _language_still_desired

    session = handle(target)
    query = _source_upgrade_query()
    if check_arr_path:
        query = query.where(
            ~identity.arr_claims_stored_path(repository.Items.c.path, session)
        )
    if item_ids is not None:
        query = query.where(repository.Items.c.id.in_(item_ids))
    if history_ids is not None:
        query = query.where(repository.History.c.id.in_(history_ids))

    candidates = []
    for row in session.execute(query.order_by(repository.History.c.id)):
        if not _language_still_desired(row.language, row.profile_id):
            continue
        paths = {entry[1] for entry in _stored_subtitles(row.subtitles) if entry[1]}
        if (
            row.subtitles_path in paths
            and regular_subtitle_version(row.subtitles_path) is not None
        ):
            candidates.append(row)

    try:
        from subtitles.provisional import (
            list_active_provisional_rows,
            list_pinned_provisional_rows,
        )

        pinned_rows = list_pinned_provisional_rows("source", session=session)
        active_rows = list_active_provisional_rows("source", session=session)
    except Exception:
        pinned_rows = []
        active_rows = []

    if pinned_rows:
        pinned_paths = {
            str(getattr(r, "subtitle_path"))
            for r in pinned_rows
            if getattr(r, "subtitle_path", None)
        }
        pinned_keys = {
            (int(getattr(r, "media_id")), str(getattr(r, "language")))
            for r in pinned_rows
        }
        candidates = [
            row
            for row in candidates
            if row.subtitles_path not in pinned_paths
            and (row.item_id, row.language) not in pinned_keys
        ]

    if active_rows and history_ids is None:
        active_by_key = {
            (int(getattr(r, "media_id")), str(getattr(r, "language"))): r
            for r in active_rows
        }
        active_paths = {
            str(getattr(r, "subtitle_path"))
            for r in active_rows
            if getattr(r, "subtitle_path", None)
        }
        matched_keys = set()
        wrapped_candidates = []
        for row in candidates:
            key = (row.item_id, row.language)
            if key in active_by_key or row.subtitles_path in active_paths:
                matched_keys.add(key)
                wrapped_candidates.append(
                    SimpleNamespace(
                        id=row.id,
                        item_id=row.item_id,
                        item_title=row.item_title,
                        video_path=row.video_path,
                        language=row.language,
                        score=row.score,
                        score_out_of=row.score_out_of,
                        subtitles_path=row.subtitles_path,
                        upgradedFromId=row.upgradedFromId,
                        created_at=row.created_at,
                        subtitles=row.subtitles,
                        profile_id=row.profile_id,
                        provisional=True,
                    )
                )
            else:
                wrapped_candidates.append(row)
        candidates = wrapped_candidates

        missing_rows = [
            r
            for r in active_rows
            if (int(getattr(r, "media_id")), str(getattr(r, "language")))
            not in matched_keys
        ]
        if item_ids is not None:
            allowed_ids = set(item_ids)
            missing_rows = [
                r for r in missing_rows if int(getattr(r, "media_id")) in allowed_ids
            ]
        if missing_rows and repository.Items is not None:
            missing_ids = sorted({int(getattr(r, "media_id")) for r in missing_rows})
            items = repository.Items.c
            prov_query = automatic_items(
                items.id.label("item_id"),
                items.title.label("item_title"),
                items.path.label("video_path"),
                items.created_at,
                items.subtitles,
                include_profile=True,
            ).where(items.id.in_(missing_ids))
            if check_arr_path:
                prov_query = prov_query.where(
                    ~identity.arr_claims_stored_path(items.path, session)
                )
            items_by_id = {r.item_id: r for r in session.execute(prov_query).all()}
            for prow in missing_rows:
                item_row = items_by_id.get(int(getattr(prow, "media_id")))
                if item_row is None:
                    continue
                if not _language_still_desired(prow.language, item_row.profile_id):
                    continue
                paths = {
                    entry[1]
                    for entry in _stored_subtitles(item_row.subtitles)
                    if entry[1]
                }
                sub_path = str(getattr(prow, "subtitle_path", "") or "")
                if sub_path in paths and regular_subtitle_version(sub_path) is not None:
                    candidates.append(
                        SimpleNamespace(
                            id=None,
                            item_id=item_row.item_id,
                            item_title=item_row.item_title,
                            video_path=item_row.video_path,
                            language=str(getattr(prow, "language")),
                            score=None,
                            score_out_of=None,
                            subtitles_path=sub_path,
                            upgradedFromId=None,
                            created_at=item_row.created_at,
                            subtitles=item_row.subtitles,
                            profile_id=item_row.profile_id,
                            provisional=True,
                        )
                    )
    return candidates


def get_upgradable_source_subtitles(
    history_id_list=None, *, item_ids=None, target=None
):
    return {
        row.id: row.upgradedFromId
        for row in source_upgrade_candidates(
            history_ids=history_id_list, item_ids=item_ids, target=target
        )
        if row.id is not None
    }


def source_subtitle_summary(items):
    """Enrich a page of source items using only its item IDs and stored local paths."""
    from api.utils import chunked, lowest_subtitle_scores

    by_id = {item.id: repr(_stored_subtitles(item.subtitles)) for item in items}
    session = handle()
    scores = lowest_subtitle_scores(
        session, by_id, repository.History.c.item_id, repository.History.c
    )
    upgradable_ids = set()
    for ids in chunked(list(by_id)):
        upgradable_ids.update(
            row.item_id
            for row in source_upgrade_candidates(item_ids=ids, target=session)
        )
    return {
        item_id: {
            "lowest_subtitle_score": scores.get(item_id),
            "upgradable": item_id in upgradable_ids,
        }
        for item_id in by_id
    }


def source_upgrade_minimum_score(kind, current_score, score_out_of):
    from subtitles.upgrade import upgrade_minimum_score

    if kind == "episode":
        min_pct = getattr(settings.general, "minimum_score", 0)
        default_max = MAX_SCORES["episode"]
    elif kind == "sports_event":
        min_pct = getattr(settings.general, "minimum_score_sports", 0)
        default_max = MAX_SCORES["movie"]
    else:
        min_pct = getattr(settings.general, "minimum_score_movie", 0)
        default_max = MAX_SCORES["movie"]
    return upgrade_minimum_score(current_score, score_out_of, min_pct, default_max)


@dataclass(frozen=True)
class SourceSubtitleUpgrade:
    history_id: int | None
    original_id: int | None
    minimum_score: int
    language: str
    subtitles_path: str
    subtitle_version: tuple
    video_stamp: tuple
    profile: dict
    provisional: bool = False

    def can_publish(self, source, *, target=None):
        if (
            local_content_stamp(source.path) != self.video_stamp
            or get_profiles_list(profile_id=source.profile_id) != self.profile
            or regular_subtitle_version(self.subtitles_path) != self.subtitle_version
            or arr_claim_blocks_wanted(source, target=target)
        ):
            return False
        if self.provisional:
            candidates = source_upgrade_candidates(
                item_ids=[source.item_id],
                target=target,
                check_arr_path=False,
            )
            return any(
                getattr(row, "provisional", False)
                and row.subtitles_path == self.subtitles_path
                and row.language == self.language
                for row in candidates
            )
        candidates = source_upgrade_candidates(
            item_ids=[source.item_id],
            history_ids=[self.history_id],
            target=target,
            check_arr_path=False,
        )
        return any(
            row.subtitles_path == self.subtitles_path
            and row.language == self.language
            and (row.upgradedFromId or row.id) == self.original_id
            and source_upgrade_minimum_score(source.kind, row.score, row.score_out_of)
            == self.minimum_score
            for row in candidates
        )


def _snapshot(context: SourceItemContext, item, source):
    title = context.title
    if (
        context.kind != "sports_event"
        and item is not None
        and item.path == context.path
    ):
        title = item.title
    return dict(
        video_path=context.path,
        item_title=title,
        group_title=context.group_title,
        source_name=source.name if source is not None else context.source_name,
    )


def _owners(context, target, *, lock=False):
    """Resolve the original owners and hold their foreign keys for a transactional insert."""
    source = repository.get_source(context.source_id, target, lock_key=lock)
    if (
        source is not None
        and context.source_created_at is not None
        and source.created_at != context.source_created_at
    ):
        source = None
    item = repository.get_item(context.item_id, target, for_update=lock)
    if item is not None and not context.same_item(item):
        item = None
    return item, source


def history_log_source(
    action,
    context: SourceItemContext,
    result,
    fake_provider=None,
    fake_score=None,
    upgraded_from_id=None,
    target=None,
):
    """Record what happened to a source item. ``result`` is a ``ProcessSubtitlesResult``."""
    from subtitles.translation_origin import (
        is_third_party_ai_translated_row,
        is_third_party_machine_translated_row,
    )

    provider = fake_provider or result.provider
    score = fake_score or result.score
    is_provider_action = action in (1, 2, 3)
    ai_translated = (
        (
            1
            if is_third_party_ai_translated_row(
                action=action,
                provider=provider,
                ai_translated=getattr(result, "ai_translated", False),
                machine_translated=getattr(result, "machine_translated", False),
            )
            else 0
        )
        if is_provider_action
        else None
    )
    machine_translated = (
        (
            1
            if is_third_party_machine_translated_row(
                action=action,
                provider=provider,
                machine_translated=getattr(result, "machine_translated", False),
            )
            else 0
        )
        if is_provider_action
        else None
    )
    version = getattr(result, "published_file_version", None)
    published_file_version = (
        list(version) if is_provider_action and isinstance(version, tuple) else None
    )
    full = MAX_SCORES["episode" if context.kind == "episode" else "movie"]
    item, source = _owners(context, target, lock=target is not None)
    snapshot = _snapshot(context, item, source)
    snapshot["video_path"] = result.path or snapshot["video_path"]
    history_id = repository.insert_history(
        target,
        item_id=item.id if item is not None else None,
        source_id=source.id if source is not None else None,
        item_kind=context.kind,
        action=action,
        description=result.message,
        language=result.language_code,
        provider=provider,
        ai_translated=ai_translated,
        machine_translated=machine_translated,
        score=score,
        score_out_of=full
        if score
        or (
            score == 0
            and (ai_translated == 1 or machine_translated == 1 or action == 6)
        )
        else None,
        subs_id=str(result.subs_id) if result.subs_id is not None else None,
        subtitles_path=result.subs_path,
        published_file_version=published_file_version,
        matched=str(result.matched) if result.matched else None,
        not_matched=str(result.not_matched) if result.not_matched else None,
        upgradedFromId=upgraded_from_id,
        **snapshot,
    )
    if item is not None:
        from subtitles.inventory import safe_sync_item_inventory

        safe_sync_item_inventory("source", item.id, session=target)
    return history_id


def refresh_source_upgrade_history(
    context, path, history_id, *, published_file_version=None
):
    """Refresh upgrade ordering and carry proof only for a guarded writer."""
    from .db import source_transaction

    history = repository.History
    with source_transaction() as connection:
        connection.execute(
            sa.update(history)
            .where(
                history.c.id == history_id,
                history.c.item_id == context.item_id,
                history.c.source_id == context.source_id,
                history.c.video_path == context.path,
                history.c.subtitles_path == path,
                history.c.action == 3,
            )
            .values(
                timestamp=datetime.now(),
                published_file_version=(
                    list(published_file_version)
                    if published_file_version is not None
                    else None
                ),
            )
        )


def source_upgrade_history_committed(
    history_id, original_id, video_path, subtitles_path
):
    """A fresh read resolves a lost commit acknowledgement for this exact replacement."""
    history = repository.History.c
    with handle().get_bind().connect() as connection:
        postgres = connection.dialect.name == "postgresql"
        if postgres:
            connection.execution_options(isolation_level="READ COMMITTED")
        with connection.begin():
            if postgres:
                connection.exec_driver_sql("SET LOCAL statement_timeout = '2s'")
            return (
                connection.scalar(
                    sa.select(history.id).where(
                        history.id == history_id,
                        history.action == 3,
                        history.upgradedFromId == original_id,
                        history.video_path == video_path,
                        history.subtitles_path == subtitles_path,
                    )
                )
                is not None
            )


def blacklist_log_source(
    context: SourceItemContext, provider, subs_id, language, target=None
):
    # Deletion passes its publication transaction, which reserved the release before it touched the file.
    if target is None:
        with source_transaction() as connection:
            lock_source_release(connection, (context.kind, provider, subs_id))
            return blacklist_log_source(
                context, provider, subs_id, language, target=connection
            )
    item, source = _owners(context, target)
    return repository.insert_blacklist(
        target,
        item_id=item.id if item is not None else None,
        source_id=source.id if source is not None else None,
        item_kind=context.kind,
        provider=provider,
        subs_id=subs_id,
        language=language,
        **_snapshot(context, item, source),
    )


def get_blacklist_source(item_kind, target=None):
    """What the source pool of one item kind must skip. The arr and Sportarr blacklists are never read here."""
    return repository.blacklist_pairs(item_kind, target)


def blacklist_log_source_guarded(context, provider, subs_id, language):
    """The provider callback's entry: an attribution fault must not take the whole provider search down."""
    try:
        blacklist_log_source(context, provider, subs_id, language)
    except Exception:
        logging.exception(
            "BAZARR could not record the source blacklist for %s release %s",
            provider,
            subs_id,
        )
