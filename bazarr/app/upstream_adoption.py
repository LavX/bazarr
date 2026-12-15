# coding=utf-8
"""Adopt a database created by upstream Bazarr.

Upstream's migration chain runs ``... 309dc062d2e4 -> 7e9a2b1c4d5f ->
0124f9e278fb``. This fork re-parented ``7e9a2b1c4d5f`` behind its own work and
never adopted ``0124f9e278fb``, so a database from a current upstream install
is stamped with a revision this codebase has no script for. Alembic refuses to
start and Bazarr+ crash-loops, which is how a user first ran into it.

The stamp is only half of it. ``0124f9e278fb`` also moves the per-item subtitle
list out of ``table_episodes.subtitles`` and ``table_movies.subtitles`` into
new ``table_episodes_subtitles`` / ``table_movies_subtitles`` tables, then
drops the source columns. This fork never took that split: it still models
``subtitles`` as a Text column and the indexer reads it everywhere.
``create_all()`` does not add a column to a table that already exists, so
correcting the stamp alone would produce an install that boots and then falls
over the first time it indexes anything.

So adoption is both halves, in that order: put the column back and fold the
rows into it, then rewrite the stamp.
"""

import logging
import os
import re

import sqlalchemy as sa

# The newest revision in this fork's chain that upstream also has, and so the
# revision to stamp a database from upstream back to.
#
# Every upstream revision descends from it, and it is the last point where the
# two chains agree. It is not 7e9a2b1c4d5f, which upstream also has and an
# upstream database has also run: in this fork's chain that revision sits
# behind 4bb94a033f93 and f2f74f2d6d0a, which such a database has never seen,
# and Alembic walks a line rather than a set, so claiming it would silently
# claim those two as well.
FORK_SHARED_ANCESTOR = "309dc062d2e4"

# Upstream revisions whose contents have actually been read. Adoption does not
# depend on this: an unrecognised revision is adopted too, because upstream's
# nightly line stamps new ones continuously and every nightly user would
# otherwise be locked out until this fork shipped a release naming it. The set
# only decides how loudly it is logged.
REVIEWED_UPSTREAM_REVISIONS = {
    # Moves the subtitle lists into their own tables, drops the source columns,
    # and creates a large set of indexes.
    "0124f9e278fb",
    # Indexes on the tables the revision above created. Nightly only.
    "537e9b4d10e3",
    # Normalizes failedAttempts into table_failed_subtitle_attempts and drops
    # failedAttempts from table_episodes and table_movies.
    "e6cbb0f6f9b1",
    # Normalizes missing_subtitles into table_missing_subtitles.
    "f1d8a9c2b347",
    # Replaces missing_subtitles with missing_subtitles_calculated and drops
    # missing_subtitles from table_episodes and table_movies.
    "9c2f6a8d4b10",
    # Adds profileType to table_languages_profiles (NOT NULL DEFAULT 'basic').
    "a4c7e1f29b03",
    # Adds nullable tmdbId to table_shows.
    "ca7df64674ee",
    # Adds lookup indexes on table_episodes.tvdbId, table_shows.imdbId,
    # table_movies.imdbId, and table_movies.movie_file_id (Bazarr 1.6.3).
    "3b8e5d1a7f20",
}

# Tables that say this is a Bazarr database rather than something else that
# happens to use Alembic. An unrecognised stamp is not on its own a reason to
# start rewriting a database nobody asked us about.
_BAZARR_MARKER_TABLES = ("table_shows", "table_episodes", "table_movies")

# (item table, split table, the column joining them)
_SPLIT_SUBTITLE_TABLES = (
    ("table_episodes", "table_episodes_subtitles", "sonarrEpisodeId"),
    ("table_movies", "table_movies_subtitles", "radarrId"),
)

# (item table, media_type value in shared normalized tables, join column)
_SHARED_MEDIA_STATE_TARGETS = (
    ("table_episodes", "series", "sonarrEpisodeId"),
    ("table_movies", "movie", "radarrId"),
)
_MISSING_SUBTITLES_TABLE = "table_missing_subtitles"
_FAILED_ATTEMPTS_TABLE = "table_failed_subtitle_attempts"

_REVISION_ASSIGNMENT = re.compile(r"^revision = ['\"]([^'\"]+)['\"]", re.M)


def legacy_subtitle_value(rows):
    """Build the value the indexer writes, from upstream's split rows.

    ``rows`` are mappings with ``language``, ``hi``, ``forced``, ``path`` and
    ``size``, optionally ``embedded_track_id``. The result is the repr of a
    list of ``[language, path, size]``, which is what the indexer reads back
    with ``ast.literal_eval``.

    A row with no file is an in-container track, which the fork records as
    ``[language, None, None]`` and whose file checks short-circuit on the falsy
    path. Those have to survive the conversion: dropping them would make
    migrated media look as if it had lost its embedded languages, and set off
    searches for subtitles that are already inside the file.
    """
    subtitles = []
    for row in rows:
        path = row.get("path")
        embedded = row.get("embedded_track_id") is not None or not path
        language = row.get("language") or ""

        if embedded:
            # The embedded pass goes through normalize_subtitle_language_variant,
            # which puts hi first and can emit both variants.
            variants = []
            if row.get("hi"):
                variants.append("hi")
            if row.get("forced"):
                variants.append("forced")
            subtitles.append([":".join([language] + variants), None, None])
            continue

        # store_subtitles picks a single suffix and tests forced first, so a
        # file flagged both is forced.
        if row.get("forced"):
            language = f"{language}:forced"
        elif row.get("hi"):
            language = f"{language}:hi"

        size = row.get("size")
        # The indexer compares this against os.stat().st_size. None would raise
        # there; zero simply never matches and the file is indexed again.
        subtitles.append([language, path, int(size) if size is not None else 0])

    return str(subtitles)


def _table_columns(connection, table_name):
    inspector = sa.inspect(connection)
    try:
        return {column["name"] for column in inspector.get_columns(table_name)}
    except sa.exc.NoSuchTableError:
        return set()


def restore_legacy_subtitle_columns(connection):
    """Put ``subtitles`` back and fill it from upstream's split tables.

    Returns the item tables it wrote to. Both steps are skipped where they are
    not needed, so this is safe to run against a database that never came from
    upstream and safe to run twice.
    """
    written = []
    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())

    for item_table, split_table, join_column in _SPLIT_SUBTITLE_TABLES:
        if item_table not in existing_tables:
            continue

        if "subtitles" not in _table_columns(connection, item_table):
            connection.execute(
                sa.text(f"ALTER TABLE {item_table} ADD COLUMN subtitles TEXT")
            )
            # The inspector caches per call; the column list below is read
            # fresh, so nothing here relies on the stale one.
            logging.info(
                "BAZARR restored the %s.subtitles column dropped by upstream",
                item_table,
            )

        if split_table not in existing_tables:
            # Nothing to fold in. A fork database reaches here and is left
            # exactly as the indexer wrote it.
            continue

        split_columns = _table_columns(connection, split_table)
        selected = [
            column
            for column in (
                "language",
                "hi",
                "forced",
                "path",
                "size",
                "embedded_track_id",
            )
            if column in split_columns
        ]
        column_sql = ", ".join(f'"{column}"' for column in selected)

        rows_by_item = {}
        for row in connection.execute(
            sa.text(
                f'SELECT "{join_column}", {column_sql} FROM {split_table} '
                f'ORDER BY "{join_column}"'
            )
        ).mappings():
            rows_by_item.setdefault(row[join_column], []).append(row)

        item_ids = [
            row[0]
            for row in connection.execute(
                sa.text(f'SELECT "{join_column}" FROM {item_table}')
            )
        ]

        for item_id in item_ids:
            connection.execute(
                sa.text(
                    f"UPDATE {item_table} SET subtitles = :subtitles "
                    f'WHERE "{join_column}" = :item_id'
                ),
                {
                    "subtitles": legacy_subtitle_value(rows_by_item.get(item_id, [])),
                    "item_id": item_id,
                },
            )

        written.append(item_table)
        logging.info(
            "BAZARR folded %s rows from %s back into %s.subtitles",
            sum(len(v) for v in rows_by_item.values()),
            split_table,
            item_table,
        )

    return written


def restore_missing_model_columns(connection, metadata=None):
    """Add back any column this fork's models declare that a table is missing.

    Upstream dropped ``subtitles`` from ``table_episodes`` and
    ``table_movies``; naming those two would mean shipping a patch the next
    time upstream drops something else. Working from the ORM instead makes the
    repair cover whatever the gap turns out to be.

    ``create_all()`` handles missing tables but never touches an existing one,
    which is the whole reason this is needed.

    A column is only restored when it can be restored faithfully. Adding the
    name and the type alone would produce a column the model does not describe:
    nullable, with no default, and NULL in every row that already exists. So a
    NOT NULL column is added only when it carries a server default the database
    can apply to those rows. One whose default is Python-side is left out and
    reported: SQLAlchemy fills that in on insert, which does nothing for rows
    already there, and SQLite cannot add the constraint afterwards either.

    Returns the ``(table, column)`` pairs it added.
    """
    if metadata is None:
        from app.database import Base

        metadata = Base.metadata

    inspector = sa.inspect(connection)
    existing_tables = set(inspector.get_table_names())
    dialect = connection.engine.dialect
    restored = []

    for table in metadata.sorted_tables:
        if table.name not in existing_tables:
            continue

        present = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in present:
                continue

            if column.foreign_keys:
                # ALTER TABLE ADD COLUMN cannot carry a referential action on
                # SQLite, and adding the column without one produces a schema
                # that reports success and then orphans rows the next time a
                # parent is deleted. Rebuilding the table to do it properly is
                # more than a repair should attempt.
                logging.warning(
                    "BAZARR cannot restore the column %s.%s, it references another table "
                    "and the constraint cannot be added afterwards. Bazarr+ will start, "
                    "but that column stays missing.",
                    table.name,
                    column.name,
                )
                continue

            if not column.nullable and column.server_default is None:
                reason = (
                    "its default is applied by the application rather than the database"
                    if column.default is not None
                    else "it has no default"
                )
                logging.warning(
                    "BAZARR cannot restore the required column %s.%s, %s. "
                    "Bazarr+ will start, but that column stays missing.",
                    table.name,
                    column.name,
                    reason,
                )
                continue

            clause = f'"{column.name}" {column.type.compile(dialect)}'
            if column.server_default is not None:
                default_sql = getattr(column.server_default, "arg", None)
                default_sql = getattr(default_sql, "text", default_sql)
                clause += f" DEFAULT {default_sql}"
            if not column.nullable:
                clause += " NOT NULL"

            try:
                connection.execute(
                    sa.text(f"ALTER TABLE {table.name} ADD COLUMN {clause}")
                )
            except Exception:
                logging.exception(
                    "BAZARR could not restore the column %s.%s", table.name, column.name
                )
                continue

            restored.append((table.name, column.name))
            logging.info(
                "BAZARR restored the missing column %s.%s", table.name, column.name
            )

    return restored


def retire_split_subtitle_tables(connection, folded_tables):
    """Drop the tables upstream's split created, once their rows are folded across.

    They have to go rather than sit there inertly: each carries a foreign key
    into table_movies or table_episodes, and this fork's local-id PK cutover
    rebuilds both, so the constraint fails the cutover's own
    foreign_key_check and aborts the migration. Renaming does not help, since
    the child keeps its constraint.

    Nothing in Bazarr+ reads these tables. By the time this runs their contents
    are in the column the indexer does read, which is the only reason dropping
    them is acceptable, so a table whose fold did not happen is left alone. The
    pair is named rather than derived: the restore side is additive and can
    afford to work from the ORM, this cannot.
    """
    dropped = []
    existing_tables = set(sa.inspect(connection).get_table_names())

    for item_table, split_table, join_column in _SPLIT_SUBTITLE_TABLES:
        if split_table not in existing_tables:
            continue
        if item_table not in folded_tables:
            logging.warning(
                "BAZARR keeping %s: its rows were not folded into %s.subtitles",
                split_table,
                item_table,
            )
            continue

        # The fold walks the item table, so a row pointing at an item that is
        # not there was never copied anywhere. Foreign keys should prevent it,
        # and on SQLite they are not always enforced, so this is checked rather
        # than assumed: dropping the table would destroy those rows for good.
        #
        # Keeping the table instead does not work either. It carries a foreign
        # key into the item table, and the local-id PK cutover aborts on any
        # foreign_key_check violation, so the user would crash-loop with
        # adoption already half committed. The rows are copied into a plain
        # table with no constraints, and the split table goes.
        orphan_clause = (
            f'"{join_column}" IS NULL OR "{join_column}" NOT IN '
            f'(SELECT "{join_column}" FROM {item_table})'
        )
        orphans = connection.execute(
            sa.text(f"SELECT count(*) FROM {split_table} WHERE {orphan_clause}")
        ).scalar()
        if orphans:
            archive_table = f"orphaned_{split_table}"
            columns = [
                column["name"]
                for column in sa.inspect(connection).get_columns(split_table)
            ]
            column_list = ", ".join(f'"{name}"' for name in columns)
            connection.execute(sa.text(f"DROP TABLE IF EXISTS {archive_table}"))
            # CREATE TABLE AS copies the values and none of the constraints,
            # which is the point: nothing may reference the item tables.
            connection.execute(
                sa.text(
                    f"CREATE TABLE {archive_table} AS SELECT {column_list} "
                    f"FROM {split_table} WHERE {orphan_clause}"
                )
            )
            logging.warning(
                "BAZARR %s rows in %s point at an item that is not in %s, so nothing folded "
                "them across. They have been copied to %s, which nothing reads and nothing "
                "references, so they can be inspected or discarded at your leisure.",
                orphans,
                split_table,
                item_table,
                archive_table,
            )

        connection.execute(sa.text(f"DROP TABLE {split_table}"))
        dropped.append(split_table)
        logging.info(
            "BAZARR dropped %s, its contents are now in %s.subtitles",
            split_table,
            item_table,
        )

    return dropped


def legacy_missing_subtitles_value(languages, *, calculated=True):
    """Build the legacy ``missing_subtitles`` text value from normalized languages.

    Returns ``str(deduped_languages)`` when missing languages exist, ``"[]"``
    when the item has been calculated with nothing missing, or ``None`` when
    upstream had not calculated missing subtitles for that item yet.
    """
    deduped = []
    seen = set()
    for language in languages:
        if language is None or language in seen:
            continue
        seen.add(language)
        deduped.append(language)
    if deduped:
        return str(deduped)
    return "[]" if calculated else None


def legacy_failed_attempts_value(rows):
    """Build the legacy ``failedAttempts`` text value from normalized retry rows.

    Each row carries ``language``, ``initial_attempt_at``, and
    ``latest_attempt_at``. Bazarr+'s adaptive search module stores a sorted
    list of ``[language, timestamp]`` pairs, keeping the earliest and latest
    timestamps per language.
    """
    attempts = []
    for row in rows:
        language = row.get("language")
        initial = row.get("initial_attempt_at")
        latest = row.get("latest_attempt_at")
        if not language or initial is None:
            continue
        initial_ts = float(initial)
        attempts.append([language, initial_ts])
        if latest is not None:
            latest_ts = float(latest)
            if latest_ts != initial_ts:
                attempts.append([language, latest_ts])
    if not attempts:
        return None
    attempts.sort(key=lambda item: (item[0], item[1]))
    return str(attempts)


def _is_truthy_flag(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "t", "yes")
    return bool(value)


def _fold_missing_subtitles_for_table(
    connection, item_table, media_type, join_column, *, restored_column, item_columns
):
    split_columns = _table_columns(connection, _MISSING_SUBTITLES_TABLE)
    order_col = "id" if "id" in split_columns else "language"

    rows_by_item = {}
    for row in connection.execute(
        sa.text(
            f"SELECT media_id, language FROM {_MISSING_SUBTITLES_TABLE} "
            f"WHERE media_type = :media_type AND media_id IS NOT NULL "
            f"ORDER BY media_id, {order_col}"
        ),
        {"media_type": media_type},
    ).mappings():
        rows_by_item.setdefault(row["media_id"], []).append(row["language"])

    has_calculated = "missing_subtitles_calculated" in item_columns
    if has_calculated:
        select_sql = (
            f'SELECT "{join_column}", missing_subtitles_calculated '
            f'FROM {item_table} WHERE "{join_column}" IS NOT NULL'
        )
        item_rows = [
            (row[0], _is_truthy_flag(row[1]))
            for row in connection.execute(sa.text(select_sql))
        ]
    else:
        select_sql = (
            f'SELECT "{join_column}" FROM {item_table} '
            f'WHERE "{join_column}" IS NOT NULL'
        )
        item_rows = [(row[0], False) for row in connection.execute(sa.text(select_sql))]

    folded_rows = 0
    for item_id, calculated in item_rows:
        languages = rows_by_item.get(item_id, [])
        if not languages and not restored_column and not has_calculated:
            # Neither column drop nor calculated flag: preserve existing value.
            continue
        folded_rows += len(languages)
        connection.execute(
            sa.text(
                f"UPDATE {item_table} SET missing_subtitles = :missing "
                f'WHERE "{join_column}" = :item_id'
            ),
            {
                "missing": legacy_missing_subtitles_value(
                    languages, calculated=calculated
                ),
                "item_id": item_id,
            },
        )

    logging.info(
        "BAZARR folded %s rows from %s (%s) back into %s.missing_subtitles",
        folded_rows,
        _MISSING_SUBTITLES_TABLE,
        media_type,
        item_table,
    )


def restore_legacy_missing_subtitles_columns(connection):
    """Put ``missing_subtitles`` back and fold ``table_missing_subtitles`` into it.

    Upstream revision ``f1d8a9c2b347`` normalizes missing languages into
    ``table_missing_subtitles`` and ``9c2f6a8d4b10`` drops the legacy
    ``missing_subtitles`` text column. Bazarr+'s wanted partial index migration
    (``b8d2c5f1a604``) and indexer both read ``missing_subtitles`` directly, so
    this runs before Alembic as well as during post-upgrade recovery.
    """
    written = []
    existing_tables = set(sa.inspect(connection).get_table_names())
    has_split_table = _MISSING_SUBTITLES_TABLE in existing_tables

    for item_table, media_type, join_column in _SHARED_MEDIA_STATE_TARGETS:
        if item_table not in existing_tables:
            continue

        item_columns = _table_columns(connection, item_table)
        restored_column = "missing_subtitles" not in item_columns
        if restored_column:
            connection.execute(
                sa.text(f"ALTER TABLE {item_table} ADD COLUMN missing_subtitles TEXT")
            )
            logging.info(
                "BAZARR restored the %s.missing_subtitles column dropped by upstream",
                item_table,
            )

        if not has_split_table:
            continue

        _fold_missing_subtitles_for_table(
            connection,
            item_table,
            media_type,
            join_column,
            restored_column=restored_column,
            item_columns=item_columns,
        )
        written.append(item_table)

    return written


def _fold_failed_attempts_for_table(connection, item_table, media_type, join_column):
    rows_by_item = {}
    for row in connection.execute(
        sa.text(
            "SELECT media_id, language, initial_attempt_at, latest_attempt_at "
            f"FROM {_FAILED_ATTEMPTS_TABLE} "
            "WHERE media_type = :media_type AND media_id IS NOT NULL "
            "ORDER BY media_id, language"
        ),
        {"media_type": media_type},
    ).mappings():
        rows_by_item.setdefault(row["media_id"], []).append(row)

    item_ids = [
        row[0]
        for row in connection.execute(
            sa.text(
                f'SELECT "{join_column}" FROM {item_table} '
                f'WHERE "{join_column}" IS NOT NULL'
            )
        )
    ]

    folded_rows = 0
    for item_id in item_ids:
        rows = rows_by_item.get(item_id, [])
        value = legacy_failed_attempts_value(rows)
        if value is None:
            continue
        folded_rows += len(rows)
        connection.execute(
            sa.text(
                f'UPDATE {item_table} SET "failedAttempts" = :attempts '
                f'WHERE "{join_column}" = :item_id'
            ),
            {"attempts": value, "item_id": item_id},
        )

    logging.info(
        "BAZARR folded %s rows from %s (%s) back into %s.failedAttempts",
        folded_rows,
        _FAILED_ATTEMPTS_TABLE,
        media_type,
        item_table,
    )


def restore_legacy_failed_attempts_columns(connection):
    """Put ``failedAttempts`` back and fold ``table_failed_subtitle_attempts`` into it.

    Upstream revision ``e6cbb0f6f9b1`` moves adaptive-search retry windows out
    of ``table_episodes.failedAttempts`` and ``table_movies.failedAttempts``
    and drops both columns. Restoring and folding them preserves retry backoff
    state across upstream adoption.
    """
    written = []
    existing_tables = set(sa.inspect(connection).get_table_names())
    has_split_table = _FAILED_ATTEMPTS_TABLE in existing_tables

    for item_table, media_type, join_column in _SHARED_MEDIA_STATE_TARGETS:
        if item_table not in existing_tables:
            continue

        if "failedAttempts" not in _table_columns(connection, item_table):
            connection.execute(
                sa.text(f'ALTER TABLE {item_table} ADD COLUMN "failedAttempts" TEXT')
            )
            logging.info(
                "BAZARR restored the %s.failedAttempts column dropped by upstream",
                item_table,
            )

        if not has_split_table:
            continue

        _fold_failed_attempts_for_table(connection, item_table, media_type, join_column)
        written.append(item_table)

    return written


def _retire_shared_media_state_table(
    connection, split_table, folded_tables, column_name
):
    """Drop a shared upstream media-state table once all present targets are folded."""
    existing_tables = set(sa.inspect(connection).get_table_names())
    if split_table not in existing_tables:
        return False

    present_targets = [
        target for target in _SHARED_MEDIA_STATE_TARGETS if target[0] in existing_tables
    ]
    if not present_targets or any(
        item_table not in folded_tables for item_table, _, _ in present_targets
    ):
        logging.warning(
            "BAZARR keeping %s: not all item tables were folded into %s",
            split_table,
            column_name,
        )
        return False

    # Strictly 2-valued EXISTS avoids SQL 3-valued NULL traps when a post-cutover
    # target table holds NULL join IDs or the split table holds NULL media_type/media_id.
    matched_clauses = [
        f"(media_type IS NOT NULL AND media_type = '{media_type}' AND EXISTS ("
        f'SELECT 1 FROM {item_table} WHERE {item_table}."{join_column}" = {split_table}.media_id))'
        for item_table, media_type, join_column in present_targets
    ]
    orphan_clause = f"NOT ({' OR '.join(matched_clauses)})"
    orphans = connection.execute(
        sa.text(f"SELECT count(*) FROM {split_table} WHERE {orphan_clause}")
    ).scalar()
    if orphans:
        archive_table = f"orphaned_{split_table}"
        columns = [
            column["name"] for column in sa.inspect(connection).get_columns(split_table)
        ]
        column_list = ", ".join(f'"{name}"' for name in columns)
        connection.execute(sa.text(f"DROP TABLE IF EXISTS {archive_table}"))
        connection.execute(
            sa.text(
                f"CREATE TABLE {archive_table} AS SELECT {column_list} "
                f"FROM {split_table} WHERE {orphan_clause}"
            )
        )
        logging.warning(
            "BAZARR %s rows in %s did not match any existing episode or movie, so nothing "
            "folded them across. They have been copied to %s, which nothing reads and "
            "nothing references, so they can be inspected or discarded at your leisure.",
            orphans,
            split_table,
            archive_table,
        )

    connection.execute(sa.text(f"DROP TABLE {split_table}"))
    logging.info(
        "BAZARR dropped %s, its contents are now in %s",
        split_table,
        column_name,
    )
    return True


def retire_split_missing_subtitles_table(connection, folded_tables):
    """Drop ``table_missing_subtitles`` after its rows are folded into item tables."""
    return _retire_shared_media_state_table(
        connection,
        _MISSING_SUBTITLES_TABLE,
        folded_tables,
        "missing_subtitles",
    )


def retire_split_failed_attempts_table(connection, folded_tables):
    """Drop ``table_failed_subtitle_attempts`` after its rows are folded into item tables."""
    return _retire_shared_media_state_table(
        connection,
        _FAILED_ATTEMPTS_TABLE,
        folded_tables,
        "failedAttempts",
    )


def restore_missing_model_indexes(engine, metadata=None):
    """Create the model-declared indexes a table is missing.

    The other half of restoring a column. A migration that wanted to index one
    upstream had dropped has to skip it, or it aborts the upgrade before the
    column can be restored at all. Skipping leaves the index to be made here,
    once the column exists.

    Takes the ENGINE, not the connection the columns were restored on, and gives
    every index its own transaction. On PostgreSQL a failed statement aborts the
    whole transaction it ran in, so a single index that cannot be built (a
    unique one meeting duplicate rows, say) would otherwise poison the
    connection: the commit that was going to persist the freshly restored
    columns fails instead, and the repair silently undoes itself.

    A savepoint would fix that on a transactional connection and break the app's
    own engine, which runs with isolation_level=AUTOCOMMIT, where SAVEPOINT is
    rejected outright. One transaction per index is correct under both, and it
    is why this runs after the column repair has committed rather than inside it.

    Only indexes whose columns are all present are attempted, so a column the
    repair could not restore faithfully leaves its index out rather than turning
    a working startup into a failed one. Never raises for a single index.

    Returns the index names it created.
    """
    if metadata is None:
        from app.database import Base

        metadata = Base.metadata

    wanted_indexes = []
    with engine.connect() as connection:
        inspector = sa.inspect(connection)
        existing_tables = set(inspector.get_table_names())
        for table in metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            present_columns = {
                column["name"] for column in inspector.get_columns(table.name)
            }
            present_indexes = {
                index["name"] for index in inspector.get_indexes(table.name)
            }
            for index in table.indexes:
                if index.name in present_indexes:
                    continue
                columns = {column.name for column in index.columns}
                if not columns <= present_columns:
                    logging.warning(
                        "BAZARR cannot create the index %s, %s is still missing from %s.",
                        index.name,
                        ", ".join(sorted(columns - present_columns)),
                        table.name,
                    )
                    continue
                wanted_indexes.append((table.name, index))

    created = []
    for table_name, index in wanted_indexes:
        try:
            with engine.begin() as connection:
                index.create(bind=connection)
        except Exception:
            logging.warning(
                "BAZARR could not create the index %s on %s. Bazarr+ will "
                "start, but queries relying on it stay unindexed.",
                index.name,
                table_name,
                exc_info=True,
            )
            continue
        created.append(index.name)
        logging.info(
            "BAZARR created the missing index %s on %s.", index.name, table_name
        )

    return created


def repair_missing_columns_after_upgrade(connection):
    """The safety net, run once the migration chain has finished.

    Upstream dropped ``subtitles``; the next thing it drops will be something
    else, and this fork would be back to shipping a patch for each one. The
    models say what every table should have, so anything still missing after
    the chain has run gets added back from them.

    Deliberately after the upgrade rather than before. Creating columns this
    fork's own migrations are about to create changes what they see, and on
    PostgreSQL the local-id PK cutover in particular wants to build its own.

    If a previous release partially adopted an upstream 1.6+ database (stamping
    the shared ancestor without folding ``table_missing_subtitles`` or
    ``table_failed_subtitle_attempts``), fold and retire those leftover tables
    before the generic column repair adds empty columns over them.

    The indexes a migration had to skip are made by
    ``restore_missing_model_indexes``, which the caller runs AFTER this has
    committed. It cannot share this transaction: on PostgreSQL one index that
    cannot be built would abort it and take these columns down with it.
    """
    existing_tables = set(sa.inspect(connection).get_table_names())
    if _MISSING_SUBTITLES_TABLE in existing_tables:
        folded_missing = restore_legacy_missing_subtitles_columns(connection)
        retire_split_missing_subtitles_table(connection, folded_missing)
    if _FAILED_ATTEMPTS_TABLE in existing_tables:
        folded_failed = restore_legacy_failed_attempts_columns(connection)
        retire_split_failed_attempts_table(connection, folded_failed)
    return restore_missing_model_columns(connection)


def looks_like_a_bazarr_database(connection):
    """Whether this is a Bazarr database at all."""
    tables = set(sa.inspect(connection).get_table_names())
    return any(marker in tables for marker in _BAZARR_MARKER_TABLES)


def came_from_this_fork(connection):
    """Whether this database has already been through this fork's chain.

    The local-id PK cutover is the tell. Upstream keys table_shows on the
    Sonarr id and has no concept of a local one, so a table_shows keyed on its
    own id can only have been produced here.

    It matters because an unrecognised revision has two possible causes, and
    only one of them is an upstream database. The other is an older Bazarr+
    started against a database a newer release created, where adopting would
    stamp the chain back to the shared ancestor, run the old migrations over a
    newer schema, and leave the newer release re-running migrations whose
    history had been erased. create_all() cannot blur this: it never alters a
    table that already exists.
    """
    inspector = sa.inspect(connection)
    if "table_shows" not in inspector.get_table_names():
        return False
    try:
        primary_key = inspector.get_pk_constraint("table_shows")
    except Exception:
        return False
    return "id" in (primary_key.get("constrained_columns") or [])


def stamped_revision(connection):
    """The revision in ``alembic_version``, or None on a database without one."""
    if "alembic_version" not in sa.inspect(connection).get_table_names():
        return None
    return connection.execute(
        sa.text("SELECT version_num FROM alembic_version")
    ).scalar()


def adopt_upstream_database(connection, migrations_directory=None):
    """Make a database from upstream Bazarr one this codebase can migrate.

    Returns the revision it rewrote the stamp to, or None when there was
    nothing to adopt. Runs before Alembic, and does nothing at all to a
    database already on one of this fork's revisions.
    """
    if migrations_directory is None:
        from app.database import migrations_directory as default_directory

        migrations_directory = default_directory

    revision = stamped_revision(connection)
    if revision is None:
        return None

    ours = known_revisions(migrations_directory)
    if not ours or revision in ours:
        # An empty set means the scripts could not be read. Rewriting a stamp
        # on that basis would be a guess, so nothing is touched.
        return None

    if not looks_like_a_bazarr_database(connection):
        logging.error(
            "BAZARR this database is stamped with the unknown migration revision %s "
            "and does not look like a Bazarr database. Leaving it alone.",
            revision,
        )
        return None

    if came_from_this_fork(connection):
        logging.error(
            "BAZARR this database is stamped with migration revision %s, which this build has "
            "no script for, but it has already been through Bazarr+'s own migrations. It was "
            "almost certainly created by a NEWER Bazarr+ than this one. Downgrading is not "
            "supported: running these older migrations over it would corrupt it. Start the "
            "newer version again, or restore a backup taken before the upgrade.",
            revision,
        )
        return None

    if revision in REVIEWED_UPSTREAM_REVISIONS:
        logging.warning(
            "BAZARR this database was created by upstream Bazarr (revision %s). "
            "Adopting it and continuing this fork's migrations from %s.",
            revision,
            FORK_SHARED_ANCESTOR,
        )
    else:
        logging.warning(
            "BAZARR this database is stamped with migration revision %s, which Bazarr+ has no "
            "script for. It looks like a Bazarr database from a newer upstream than this fork "
            "has adopted, so Bazarr+ is adopting it and continuing its own migrations from %s. "
            "Please report revision %s at https://github.com/LavX/bazarr/issues, and keep a "
            "backup of the database file.",
            revision,
            FORK_SHARED_ANCESTOR,
            revision,
        )

    # Only the legacy columns upstream split into separate tables are touched
    # here, not every gap the models know about. This runs before Alembic, and
    # pre-creating columns that this fork's own migrations are about to add
    # changes what those migrations see. The general repair happens afterwards
    # instead, once the chain has had its turn: see
    # repair_missing_columns_after_upgrade.
    #
    # These cannot wait, though. The split subtitle tables carry foreign keys
    # that break the local-id PK cutover, and b8d2c5f1a604 creates partial
    # wanted indexes over missing_subtitles during the Alembic chain. Folding
    # failedAttempts here too keeps all three upstream splits consistent and
    # lossless before the cutover rebuilds the item tables.
    folded = restore_legacy_subtitle_columns(connection)
    retire_split_subtitle_tables(connection, folded)
    folded_missing = restore_legacy_missing_subtitles_columns(connection)
    retire_split_missing_subtitles_table(connection, folded_missing)
    folded_failed = restore_legacy_failed_attempts_columns(connection)
    retire_split_failed_attempts_table(connection, folded_failed)

    connection.execute(
        sa.text(
            "UPDATE alembic_version SET version_num = :ancestor "
            "WHERE version_num = :revision"
        ),
        {"ancestor": FORK_SHARED_ANCESTOR, "revision": revision},
    )
    return FORK_SHARED_ANCESTOR


def known_revisions(migrations_directory):
    """Every revision id this codebase has a script for."""
    versions = os.path.join(migrations_directory, "versions")
    revisions = set()
    try:
        names = os.listdir(versions)
    except OSError:
        return revisions
    for name in names:
        if not name.endswith(".py"):
            continue
        try:
            with open(os.path.join(versions, name), encoding="utf-8") as handle:
                source = handle.read()
        except OSError:
            continue
        match = _REVISION_ASSIGNMENT.search(source)
        if match:
            revisions.add(match.group(1))
    return revisions


def explain_unknown_revision(revision):
    """What to tell a user whose database Alembic is about to refuse.

    Alembic says only "Can't locate revision identified by X" and exits, which
    gives no clue that the database came from somewhere this fork cannot follow.
    """
    return (
        f"This database is stamped with migration revision {revision}, which Bazarr+ has no "
        "script for. That normally means it was created by a newer upstream Bazarr than this "
        "fork has adopted, and Bazarr+ cannot migrate it safely without knowing what that "
        "revision changed. Please report it at https://github.com/LavX/bazarr/issues quoting "
        f"revision {revision}, and keep a backup of the database file."
    )


__all__ = [
    "FORK_SHARED_ANCESTOR",
    "REVIEWED_UPSTREAM_REVISIONS",
    "adopt_upstream_database",
    "explain_unknown_revision",
    "known_revisions",
    "legacy_failed_attempts_value",
    "legacy_missing_subtitles_value",
    "legacy_subtitle_value",
    "looks_like_a_bazarr_database",
    "repair_missing_columns_after_upgrade",
    "restore_legacy_failed_attempts_columns",
    "restore_legacy_missing_subtitles_columns",
    "restore_legacy_subtitle_columns",
    "restore_missing_model_columns",
    "restore_missing_model_indexes",
    "retire_split_failed_attempts_table",
    "retire_split_missing_subtitles_table",
    "retire_split_subtitle_tables",
    "stamped_revision",
]
