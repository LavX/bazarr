# coding=utf-8

import pytest

from unittest.mock import patch, MagicMock, call  # noqa: F401


@pytest.fixture(autouse=True)
def _default_translation_gate_open(monkeypatch):
    """Default translation availability to open for mass-operation unit tests.

    Tests that exercise a closed gate override ``availability.translation_available``
    directly.
    """
    from subtitles.tools.translate import availability

    monkeypatch.setattr(
        availability,
        "translation_available",
        lambda *args, **kwargs: availability.TranslationAvailability(True, ""),
    )


class TestParseSubtitlesColumn:
    """Test _parse_subtitles_column helper."""

    def test_empty_input_none(self):
        from subtitles.mass_operations import _parse_subtitles_column

        assert _parse_subtitles_column(None) == []

    def test_empty_input_string(self):
        from subtitles.mass_operations import _parse_subtitles_column

        assert _parse_subtitles_column("") == []

    def test_valid_subtitles(self):
        from subtitles.mass_operations import _parse_subtitles_column

        raw = "[['en', '/path/to/sub.srt'], ['fr:forced', '/path/to/sub.fr.srt']]"
        result = _parse_subtitles_column(raw)
        assert len(result) == 2
        assert result[0] == ("en", "/path/to/sub.srt")
        assert result[1] == ("fr:forced", "/path/to/sub.fr.srt")

    def test_invalid_syntax(self):
        from subtitles.mass_operations import _parse_subtitles_column

        assert _parse_subtitles_column("not valid python") == []

    def test_skips_entries_without_path(self):
        from subtitles.mass_operations import _parse_subtitles_column

        raw = "[['en', '/path/to/sub.srt'], ['fr', '']]"
        result = _parse_subtitles_column(raw)
        assert len(result) == 1
        assert result[0] == ("en", "/path/to/sub.srt")

    def test_short_entries(self):
        from subtitles.mass_operations import _parse_subtitles_column

        raw = "[['en']]"
        assert _parse_subtitles_column(raw) == []


class TestProcessSubtitleItem:
    """Test _process_subtitle_item for all action branches."""

    def _make_item(self, sonarr_series_id=10, sonarr_episode_id=1, radarr_id=None):
        return {
            "video_path": "/video/test.mkv",
            "srt_path": "/subs/test.en.srt",
            "srt_lang": "en",
            "forced": False,
            "hi": False,
            "sonarr_series_id": sonarr_series_id,
            "sonarr_episode_id": sonarr_episode_id,
            "radarr_id": radarr_id,
            "max_offset_seconds": "60",
            "no_fix_framerate": True,
            "gss": True,
            "metadata": MagicMock(),
        }

    @patch("subtitles.mass_operations.sync_subtitles", return_value=True)
    def test_sync_action(self, mock_sync):
        from subtitles.mass_operations import _process_subtitle_item

        item = self._make_item()
        result = _process_subtitle_item(item, "sync", {}, "test_job")
        assert result is True
        mock_sync.assert_called_once_with(
            video_path="/video/test.mkv",
            srt_path="/subs/test.en.srt",
            srt_lang="en",
            forced=False,
            hi=False,
            percent_score=0,
            sonarr_series_id=10,
            sonarr_episode_id=1,
            radarr_id=None,
            max_offset_seconds="60",
            no_fix_framerate=True,
            gss=True,
            force_sync=True,
            job_id="test_job",
            track_job_progress=False,
            arr_instance_id=None,
        )

    @patch("subtitles.mass_operations.subtitles_apply_mods")
    def test_mod_action_remove_hi(self, mock_mods):
        from subtitles.mass_operations import _process_subtitle_item

        item = self._make_item()
        result = _process_subtitle_item(item, "remove_HI", {}, "test_job")
        assert result is True
        mock_mods.assert_called_once_with(
            "en",
            "/subs/test.en.srt",
            ["remove_HI"],
            "/video/test.mkv",
            arr_instance_id=None,
            media_type="episode",
        )

    @patch("subtitles.mass_operations.subtitles_apply_mods")
    def test_mod_action_on_a_movie_carries_the_movie_media_type(self, mock_mods):
        # The media type reaches the mods so the rewritten subtitle can be
        # published to the native destinations; a movie item has no series id.
        from subtitles.mass_operations import _process_subtitle_item

        item = self._make_item(
            sonarr_series_id=None, sonarr_episode_id=None, radarr_id=30
        )
        assert _process_subtitle_item(item, "remove_HI", {}, "test_job") is True
        mock_mods.assert_called_once_with(
            "en",
            "/subs/test.en.srt",
            ["remove_HI"],
            "/video/test.mkv",
            arr_instance_id=None,
            media_type="movies",
        )

    @patch("subtitles.mass_operations.subtitles_apply_mods")
    def test_mod_action_ocr_fixes(self, mock_mods):
        from subtitles.mass_operations import _process_subtitle_item

        item = self._make_item()
        result = _process_subtitle_item(item, "OCR_fixes", {}, "test_job")
        assert result is True
        mock_mods.assert_called_once_with(
            "en",
            "/subs/test.en.srt",
            ["OCR_fixes"],
            "/video/test.mkv",
            arr_instance_id=None,
            media_type="episode",
        )

    @patch("subtitles.mass_operations.subtitles_apply_mods")
    def test_mod_action_threads_owning_instance(self, mock_mods):
        # The per-item owning instance must reach subtitles_apply_mods so the
        # keep-lyrics preference resolves against that instance (#227).
        from subtitles.mass_operations import _process_subtitle_item

        item = self._make_item()
        item["arr_instance_id"] = 7
        result = _process_subtitle_item(item, "remove_HI", {}, "test_job")
        assert result is True
        mock_mods.assert_called_once_with(
            "en",
            "/subs/test.en.srt",
            ["remove_HI"],
            "/video/test.mkv",
            arr_instance_id=7,
            media_type="episode",
        )

    @patch("subtitles.tools.translate.main.translate_subtitles_file", return_value=True)
    def test_translate_action(self, mock_translate):
        from subtitles.mass_operations import _process_subtitle_item

        item = self._make_item()
        result = _process_subtitle_item(
            item, "translate", {"from_lang": "en", "to_lang": "hu"}, "test_job"
        )
        assert result is True
        # translate is called without job_id so it queues as its own job
        mock_translate.assert_called_once_with(
            video_path="/video/test.mkv",
            source_srt_file="/subs/test.en.srt",
            from_lang="en",
            to_lang="hu",
            forced=False,
            hi=False,
            media_type="episode",
            sonarr_series_id=10,
            sonarr_episode_id=1,
            radarr_id=None,
            metadata=item["metadata"],
            arr_instance_id=None,
            # None for the two native media types; a sports item binds a real
            # one, without which translate_subtitles_file refuses the write.
            sports_operation=None,
        )

    @patch("subtitles.tools.translate.main.translate_subtitles_file", return_value=True)
    def test_translate_action_movie(self, mock_translate):
        from subtitles.mass_operations import _process_subtitle_item

        item = self._make_item(
            sonarr_series_id=None, sonarr_episode_id=None, radarr_id=5
        )
        result = _process_subtitle_item(
            item, "translate", {"from_lang": "en", "to_lang": "fr"}, "test_job"
        )
        assert result is True
        mock_translate.assert_called_once()
        call_kwargs = mock_translate.call_args[1]
        assert call_kwargs["media_type"] == "movies"
        assert call_kwargs["radarr_id"] == 5
        assert call_kwargs["metadata"] == item["metadata"]
        assert "job_id" not in call_kwargs

    @patch("subtitles.tools.translate.main.translate_subtitles_file", return_value=True)
    def test_translate_action_refuses_the_item_when_the_gate_is_closed(
        self, mock_translate, monkeypatch
    ):
        """The entry check answered before the job was queued, so the per-item
        branch re-asks the gate: a translator switched off mid-batch fails the
        item with the reason instead of queueing a doomed job for it."""
        from subtitles.mass_operations import _process_subtitle_item
        from subtitles.tools.translate import availability

        monkeypatch.setattr(
            availability,
            "translation_available",
            lambda *a, **k: availability.TranslationAvailability(
                False, "No translator is configured"
            ),
        )
        item = self._make_item()

        with pytest.raises(ValueError, match="No translator is configured"):
            _process_subtitle_item(
                item, "translate", {"from_lang": "en", "to_lang": "hu"}, "test_job"
            )

        mock_translate.assert_not_called()

    def test_unknown_action_returns_false(self):
        from subtitles.mass_operations import _process_subtitle_item

        item = self._make_item()
        result = _process_subtitle_item(item, "nonexistent", {}, "test_job")
        assert result is False


class TestMassBatchOperationValidation:
    """Test mass_batch_operation input validation and routing."""

    @patch("subtitles.mass_operations.jobs_queue")
    def test_invalid_action_returns_error(self, mock_jobs_queue):
        from subtitles.mass_operations import mass_batch_operation

        result = mass_batch_operation(items=[], action="invalid_action", job_id="test")
        assert result["queued"] == 0
        assert result["skipped"] == 0
        assert len(result["errors"]) == 1
        assert "invalid" in result["errors"][0].lower()

    @patch("subtitles.mass_operations.jobs_queue")
    def test_empty_items_returns_zeros(self, mock_jobs_queue):
        from subtitles.mass_operations import mass_batch_operation

        result = mass_batch_operation(items=[], action="sync", job_id="test")
        assert result["queued"] == 0
        assert result["skipped"] == 0

    @patch("subtitles.mass_operations._collect_subtitle_items")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_sync_action_calls_collect_subtitle_items(
        self, mock_jobs_queue, mock_collect
    ):
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = ([], 0)
        items = [{"type": "series", "sonarrSeriesId": 1}]
        mass_batch_operation(items=items, action="sync", job_id="test")
        mock_collect.assert_called_once()

    @patch("subtitles.mass_operations._collect_subtitle_items")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_mod_action_calls_collect_subtitle_items(
        self, mock_jobs_queue, mock_collect
    ):
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = ([], 0)
        items = [{"type": "movie", "radarrId": 10}]
        mass_batch_operation(items=items, action="remove_HI", job_id="test")
        mock_collect.assert_called_once()

    @patch("subtitles.mass_operations._process_media_action")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_scan_disk_calls_process_media_action(self, mock_jobs_queue, mock_process):
        from subtitles.mass_operations import mass_batch_operation

        mock_process.return_value = {"queued": 0, "skipped": 0, "errors": []}
        items = [{"type": "series", "sonarrSeriesId": 1}]
        mass_batch_operation(items=items, action="scan-disk", job_id="test")
        mock_process.assert_called_once()

    @patch("subtitles.mass_operations._process_media_action")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_search_missing_calls_process_media_action(
        self, mock_jobs_queue, mock_process
    ):
        from subtitles.mass_operations import mass_batch_operation

        mock_process.return_value = {"queued": 0, "skipped": 0, "errors": []}
        items = [{"type": "movie", "radarrId": 10}]
        mass_batch_operation(items=items, action="search-missing", job_id="test")
        mock_process.assert_called_once()

    @patch("subtitles.mass_operations.jobs_queue")
    def test_media_action_with_empty_items(self, mock_jobs_queue):
        from subtitles.mass_operations import mass_batch_operation

        result = mass_batch_operation(items=[], action="scan-disk", job_id="test")
        assert result["queued"] == 0
        assert result["skipped"] == 0
        assert result["errors"] == []


class TestMassSyncSkipsAreNotFailures:
    """A sync that was left alone on purpose (a generated output, a forced file) is a skip.

    It used to come back as False, which the batch counted as a failed item, so a batch of
    nothing but skipped files was reported as a failure.
    """

    @staticmethod
    def _item(index):
        return {
            "video_path": f"/video/{index}.mkv",
            "srt_path": f"/subs/{index}.en.srt",
            "srt_lang": "en",
            "forced": False,
            "hi": False,
            "sonarr_series_id": None,
            "sonarr_episode_id": None,
            "radarr_id": index,
            "max_offset_seconds": None,
            "no_fix_framerate": False,
            "gss": False,
            "metadata": MagicMock(),
        }

    def test_the_item_is_reported_skipped(self):
        from subtitles.mass_operations import ITEM_SKIPPED, _process_subtitle_item
        from subtitles.sync import SYNC_SKIPPED

        with patch(
            "subtitles.mass_operations.sync_subtitles", return_value=SYNC_SKIPPED
        ):
            assert (
                _process_subtitle_item(self._item(1), "sync", {}, "job") is ITEM_SKIPPED
            )
        with patch("subtitles.mass_operations.sync_subtitles", return_value=False):
            assert _process_subtitle_item(self._item(1), "sync", {}, "job") is False

    @patch("subtitles.mass_operations._collect_subtitle_items")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_a_batch_where_everything_was_skipped_completes_named_for_the_skips(
        self, mock_jobs_queue, mock_collect
    ):
        from subtitles.mass_operations import mass_batch_operation
        from subtitles.sync import SYNC_SKIPPED

        mock_collect.return_value = ([self._item(1), self._item(2)], 0)
        with patch(
            "subtitles.mass_operations.sync_subtitles", return_value=SYNC_SKIPPED
        ):
            result = mass_batch_operation(
                items=[{"type": "movie", "radarrId": 1}], action="sync", job_id=5
            )

        assert result["queued"] == 0 and result["errors"] == []
        names = [
            entry.kwargs["new_job_name"]
            for entry in mock_jobs_queue.update_job_name.call_args_list
        ]
        assert names[-1] == "Mass sync complete: 0 done, 2 skipped"

    @patch("subtitles.mass_operations._collect_subtitle_items")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_a_sync_that_really_failed_still_fails_the_batch(
        self, mock_jobs_queue, mock_collect
    ):
        from app.jobs_queue import JobFailed
        from subtitles.mass_operations import mass_batch_operation
        from subtitles.sync import SYNC_SKIPPED

        mock_collect.return_value = ([self._item(1), self._item(2)], 0)
        with patch(
            "subtitles.mass_operations.sync_subtitles",
            side_effect=[SYNC_SKIPPED, False],
        ):
            with pytest.raises(JobFailed) as failure:
                mass_batch_operation(
                    items=[{"type": "movie", "radarrId": 1}], action="sync", job_id=5
                )

        assert "1 of 2 items failed (0 done, 1 skipped)" in str(failure.value)


class TestMassBatchOperationTranslateGate:
    """A mass translate asks the translation gate before it queues anything.

    Without the gate, a switched-off or half-configured translator turned a mass
    translate into one doomed job per item, exactly the loop the gate exists to
    end for the wanted scans."""

    @staticmethod
    def _gate(monkeypatch, translator_type):
        from subtitles.tools.translate import availability

        if translator_type == "none":
            answer = availability.TranslationAvailability(
                False, "No translator is configured"
            )
        elif translator_type == "google_translate":
            answer = availability.TranslationAvailability(True, "")
        else:
            answer = availability.TranslationAvailability(
                False, f"Translator {translator_type} is not configured"
            )
        monkeypatch.setattr(
            availability,
            "translation_available",
            lambda *a, **k: answer,
        )

    @patch("subtitles.mass_operations.jobs_queue")
    def test_a_closed_gate_refuses_a_translate_without_queueing_a_job(
        self, mock_jobs_queue, monkeypatch
    ):
        from subtitles.mass_operations import mass_batch_operation

        self._gate(monkeypatch, "none")

        result = mass_batch_operation(
            items=[{"type": "movie", "radarrId": 10}], action="translate"
        )

        assert result == {
            "queued": 0,
            "skipped": 0,
            "errors": ["No translator is configured"],
        }
        mock_jobs_queue.add_job_from_function.assert_not_called()

    def test_a_closed_gate_fails_a_job_that_already_ran(self, monkeypatch):
        """The queue marks a job that returns as completed, so a batch that
        reaches its run with the gate closed has to raise the reason rather
        than return a refusal the queue would read as success."""
        from app.jobs_queue import JobFailed
        from subtitles.mass_operations import mass_batch_operation

        self._gate(monkeypatch, "none")

        with pytest.raises(JobFailed, match="No translator is configured"):
            mass_batch_operation(
                items=[{"type": "movie", "radarrId": 10}],
                action="translate",
                job_id="test",
            )

    def test_an_open_gate_self_schedules_through_the_real_queue(self, monkeypatch):
        """A translate without a job_id re-queues itself like every other action.

        add_job_from_function binds every local of the caller's frame against
        the function's own signature, so an answer the gate check left in a
        local reached that binding as a keyword argument the function does not
        accept, and the open-gate self-schedule crashed with a TypeError.
        """
        from app.jobs_queue import jobs_queue
        from subtitles.mass_operations import mass_batch_operation

        self._gate(monkeypatch, "google_translate")

        fed = []
        monkeypatch.setattr(
            jobs_queue,
            "feed_jobs_pending_queue",
            lambda **kwargs: fed.append(kwargs) or 4242,
        )

        result = mass_batch_operation(
            items=[{"type": "movie", "radarrId": 10}], action="translate"
        )

        assert result is None, "an open gate re-queues the batch like any other action"
        assert len(fed) == 1
        assert "Mass Translate" in fed[0]["job_name"]
        assert fed[0]["func"] == "mass_batch_operation"
        assert fed[0]["kwargs"] == {
            "items": [{"type": "movie", "radarrId": 10}],
            "action": "translate",
            "options": {},
            "job_id": None,
        }

    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_an_open_gate_still_collects_and_processes_items(
        self, mock_collect, mock_jobs_queue, monkeypatch
    ):
        from subtitles.mass_operations import mass_batch_operation

        self._gate(monkeypatch, "google_translate")
        mock_collect.return_value = ([], 0)

        result = mass_batch_operation(
            items=[{"type": "movie", "radarrId": 10}], action="translate", job_id="test"
        )

        mock_collect.assert_called_once()
        assert result == {"queued": 0, "skipped": 0, "errors": []}

    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_a_closed_gate_does_not_refuse_another_action(
        self, mock_collect, mock_jobs_queue, monkeypatch
    ):
        from subtitles.mass_operations import mass_batch_operation

        self._gate(monkeypatch, "none")
        mock_collect.return_value = ([], 0)

        result = mass_batch_operation(
            items=[{"type": "movie", "radarrId": 10}], action="sync", job_id="test"
        )

        mock_collect.assert_called_once()
        assert result == {"queued": 0, "skipped": 0, "errors": []}

    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_a_gate_that_closes_mid_batch_fails_the_job_not_one_doomed_job_per_item(
        self, mock_collect, mock_jobs_queue, monkeypatch
    ):
        """The entry check answered before the job was queued, so the live
        per-item translate branch re-asks the gate: an operator switching
        translation off between two items must fail the batch with the reason
        instead of queueing one doomed job per remaining item."""
        from app.jobs_queue import JobFailed
        from subtitles.tools.translate import availability
        from subtitles.tools.translate import main as translate_main
        from subtitles.mass_operations import mass_batch_operation

        self._gate(monkeypatch, "google_translate")

        # Open for the entry check and the first item, closed from the second
        # item on, the way a settings change lands mid-batch.
        answers = [
            availability.TranslationAvailability(True, ""),
            availability.TranslationAvailability(True, ""),
            availability.TranslationAvailability(False, "Translation was switched off"),
        ]

        def gate(*args, **kwargs):
            return answers.pop(0) if len(answers) > 1 else answers[0]

        monkeypatch.setattr(availability, "translation_available", gate)
        queued = []
        monkeypatch.setattr(
            translate_main,
            "translate_subtitles_file",
            lambda **kwargs: queued.append(kwargs) or True,
        )

        mock_collect.return_value = (
            [
                {
                    "video_path": "/video/ep1.mkv",
                    "srt_path": "/subs/ep1.en.srt",
                    "srt_lang": "en",
                    "forced": False,
                    "hi": False,
                    "sonarr_series_id": 10,
                    "sonarr_episode_id": 1,
                    "radarr_id": None,
                    "metadata": None,
                },
                {
                    "video_path": "/video/ep2.mkv",
                    "srt_path": "/subs/ep2.en.srt",
                    "srt_lang": "en",
                    "forced": False,
                    "hi": False,
                    "sonarr_series_id": 10,
                    "sonarr_episode_id": 2,
                    "radarr_id": None,
                    "metadata": None,
                },
            ],
            0,
        )

        with pytest.raises(JobFailed, match="Translation was switched off"):
            mass_batch_operation(
                items=[
                    {"type": "episode", "sonarrEpisodeId": 1},
                    {"type": "episode", "sonarrEpisodeId": 2},
                ],
                action="translate",
                job_id="test",
            )

        assert len(queued) == 1, (
            "the first item translated, the refused one queued nothing"
        )


class TestCollectSubtitleItems:
    """Test _collect_subtitle_items function."""

    def _make_episode(
        self,
        ep_id=1,
        series_id=10,
        path="/video/ep1.mkv",
        subtitles="[['en', '/subs/ep1.en.srt']]",
    ):
        ep = MagicMock()
        ep.sonarrEpisodeId = ep_id
        ep.sonarrSeriesId = series_id
        ep.path = path
        ep.subtitles = subtitles
        return ep

    def _make_movie(
        self,
        radarr_id=10,
        path="/video/movie.mkv",
        subtitles="[['en', '/subs/movie.en.srt']]",
    ):
        movie = MagicMock()
        movie.radarrId = radarr_id
        movie.path = path
        movie.subtitles = subtitles
        return movie

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_collects_episode_subtitles(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace.side_effect = lambda x: x
        mock_path_map.path_replace_reverse.side_effect = lambda x: x
        mock_path_map.path_replace_instance.side_effect = lambda p, *a, **kw: p
        mock_path_map.path_replace_reverse_instance.side_effect = lambda p, *a, **kw: p

        episode = self._make_episode()
        mock_db.execute.return_value.all.return_value = [episode]

        items_list = [{"type": "episode", "sonarrEpisodeId": 1}]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert len(items) == 1
        assert items[0]["sonarr_episode_id"] == 1
        assert items[0]["sonarr_series_id"] == 10
        assert items[0]["srt_path"] == "/subs/ep1.en.srt"

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_collects_movie_subtitles(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace_movie.side_effect = lambda x: x
        mock_path_map.path_replace_reverse_movie.side_effect = lambda x: x
        mock_path_map.path_replace_instance.side_effect = lambda p, *a, **kw: p
        mock_path_map.path_replace_reverse_instance.side_effect = lambda p, *a, **kw: p

        movie = self._make_movie()
        mock_db.execute.return_value.all.return_value = [movie]

        items_list = [{"type": "movie", "radarrId": 10}]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert len(items) == 1
        assert items[0]["radarr_id"] == 10
        assert items[0]["srt_path"] == "/subs/movie.en.srt"

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_collects_duplicate_movie_upstream_ids_by_instance(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace_movie.side_effect = lambda x: x
        mock_path_map.path_replace_reverse_movie.side_effect = lambda x: x
        mock_path_map.path_replace_instance.side_effect = lambda p, *a, **kw: p
        mock_path_map.path_replace_reverse_instance.side_effect = lambda p, *a, **kw: p

        movie_a = self._make_movie(
            path="/movies/a.mkv", subtitles="[['en', '/subs/a.en.srt']]"
        )
        movie_a.arr_instance_id = 1
        movie_b = self._make_movie(
            path="/movies/b.mkv", subtitles="[['en', '/subs/b.en.srt']]"
        )
        movie_b.arr_instance_id = 2
        mock_db.execute.return_value.all.return_value = [movie_a, movie_b]

        items_list = [
            {"type": "movie", "radarrId": 10, "arr_instance_id": 1},
            {"type": "movie", "radarrId": 10, "arr_instance_id": 2},
        ]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert skipped == 0
        assert [item["arr_instance_id"] for item in items] == [1, 2]
        assert [item["srt_path"] for item in items] == [
            "/subs/a.en.srt",
            "/subs/b.en.srt",
        ]

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_collects_duplicate_episode_upstream_ids_by_instance(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace.side_effect = lambda x: x
        mock_path_map.path_replace_reverse.side_effect = lambda x: x
        mock_path_map.path_replace_instance.side_effect = lambda p, *a, **kw: p
        mock_path_map.path_replace_reverse_instance.side_effect = lambda p, *a, **kw: p

        episode_a = self._make_episode(
            path="/series/a.mkv", subtitles="[['en', '/subs/a.en.srt']]"
        )
        episode_a.arr_instance_id = 1
        episode_b = self._make_episode(
            path="/series/b.mkv", subtitles="[['en', '/subs/b.en.srt']]"
        )
        episode_b.arr_instance_id = 2
        mock_db.execute.return_value.all.return_value = [episode_a, episode_b]

        items_list = [
            {"type": "episode", "sonarrEpisodeId": 1, "arr_instance_id": 1},
            {"type": "episode", "sonarrEpisodeId": 1, "arr_instance_id": 2},
        ]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert skipped == 0
        assert [item["arr_instance_id"] for item in items] == [1, 2]
        assert [item["srt_path"] for item in items] == [
            "/subs/a.en.srt",
            "/subs/b.en.srt",
        ]

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_collects_duplicate_series_upstream_ids_by_instance(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace.side_effect = lambda x: x
        mock_path_map.path_replace_reverse.side_effect = lambda x: x

        episode_a = self._make_episode(
            ep_id=1,
            series_id=42,
            path="/series/a.mkv",
            subtitles="[['en', '/subs/a.en.srt']]",
        )
        episode_a.arr_instance_id = 1
        episode_b = self._make_episode(
            ep_id=2,
            series_id=42,
            path="/series/b.mkv",
            subtitles="[['en', '/subs/b.en.srt']]",
        )
        episode_b.arr_instance_id = 2
        mock_db.execute.return_value.all.return_value = [episode_a, episode_b]

        items_list = [
            {"type": "series", "sonarrSeriesId": 42, "arr_instance_id": 1},
            {"type": "series", "sonarrSeriesId": 42, "arr_instance_id": 2},
        ]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert skipped == 0
        assert [item["arr_instance_id"] for item in items] == [1, 2]
        assert [item["sonarr_episode_id"] for item in items] == [1, 2]

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_skips_forced_subtitles(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace.side_effect = lambda x: x

        episode = self._make_episode(
            subtitles="[['en:forced', '/subs/ep1.en.forced.srt']]"
        )
        mock_db.execute.return_value.all.return_value = [episode]

        items_list = [{"type": "episode", "sonarrEpisodeId": 1}]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert len(items) == 0
        assert skipped == 1

    @patch("subtitles.mass_operations.os.path.isfile", return_value=False)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_skips_missing_files(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace.side_effect = lambda x: x

        episode = self._make_episode()
        mock_db.execute.return_value.all.return_value = [episode]

        items_list = [{"type": "episode", "sonarrEpisodeId": 1}]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert len(items) == 0
        assert skipped == 1

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths")
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_skips_already_synced_episodes(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace.side_effect = lambda x: x
        mock_path_map.path_replace_reverse.side_effect = lambda x: x
        mock_path_map.path_replace_instance.side_effect = lambda p, *a, **kw: p
        mock_path_map.path_replace_reverse_instance.side_effect = lambda p, *a, **kw: p
        mock_synced_ep.return_value = {"/subs/ep1.en.srt"}

        episode = self._make_episode()
        mock_db.execute.return_value.all.return_value = [episode]

        items_list = [{"type": "episode", "sonarrEpisodeId": 1}]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert len(items) == 0
        assert skipped == 1

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths")
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_skips_already_synced_movies(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace_movie.side_effect = lambda x: x
        mock_path_map.path_replace_reverse_movie.side_effect = lambda x: x
        mock_path_map.path_replace_instance.side_effect = lambda p, *a, **kw: p
        mock_path_map.path_replace_reverse_instance.side_effect = lambda p, *a, **kw: p
        mock_synced_mov.return_value = {"/subs/movie.en.srt"}

        movie = self._make_movie()
        mock_db.execute.return_value.all.return_value = [movie]

        items_list = [{"type": "movie", "radarrId": 10}]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert len(items) == 0
        assert skipped == 1

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_skips_forced_movie_subtitles(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace_movie.side_effect = lambda x: x

        movie = self._make_movie(
            subtitles="[['en:forced', '/subs/movie.en.forced.srt']]"
        )
        mock_db.execute.return_value.all.return_value = [movie]

        items_list = [{"type": "movie", "radarrId": 10}]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert len(items) == 0
        assert skipped == 1

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_forced_subs_allowed_for_mod_actions(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        """Forced subtitles should be processed by mod actions like OCR_fixes, not skipped."""
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace.side_effect = lambda x: x

        episode = self._make_episode(
            subtitles="[['en:forced', '/subs/ep1.en.forced.srt']]"
        )
        mock_db.execute.return_value.all.return_value = [episode]

        items_list = [{"type": "episode", "sonarrEpisodeId": 1}]
        items, skipped = _collect_subtitle_items(
            items_list, action="OCR_fixes", options={}
        )

        assert len(items) == 1
        assert skipped == 0
        assert items[0]["forced"] is True

    @patch("subtitles.mass_operations.os.path.isfile", return_value=False)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_skips_missing_movie_files(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace_movie.side_effect = lambda x: x

        movie = self._make_movie()
        mock_db.execute.return_value.all.return_value = [movie]

        items_list = [{"type": "movie", "radarrId": 10}]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert len(items) == 0
        assert skipped == 1

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_series_type_collects_episodes(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        """Passing type='series' with sonarrSeriesId collects all episodes for that series."""
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace.side_effect = lambda x: x
        mock_path_map.path_replace_reverse.side_effect = lambda x: x

        episode = self._make_episode(ep_id=5, series_id=42)
        mock_db.execute.return_value.all.return_value = [episode]

        items_list = [{"type": "series", "sonarrSeriesId": 42}]
        items, skipped = _collect_subtitle_items(
            items_list, action="remove_HI", options={}
        )

        assert len(items) == 1
        assert items[0]["sonarr_series_id"] == 42
        assert items[0]["sonarr_episode_id"] == 5


class TestGetSyncedPaths:
    """Test _get_synced_episode_paths and _get_synced_movie_paths."""

    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.select")
    def test_get_synced_episode_paths(self, mock_select, mock_db):
        from subtitles.mass_operations import _get_synced_episode_paths

        row1 = MagicMock()
        row1.subtitles_path = "/subs/ep1.srt"
        row2 = MagicMock()
        row2.subtitles_path = None
        row3 = MagicMock()
        row3.subtitles_path = "/subs/ep2.srt"
        mock_db.execute.return_value.all.return_value = [row1, row2, row3]

        result = _get_synced_episode_paths()
        assert result == {"/subs/ep1.srt", "/subs/ep2.srt"}

    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.select")
    def test_get_synced_movie_paths(self, mock_select, mock_db):
        from subtitles.mass_operations import _get_synced_movie_paths

        row1 = MagicMock()
        row1.subtitles_path = "/subs/movie1.srt"
        row2 = MagicMock()
        row2.subtitles_path = ""
        mock_db.execute.return_value.all.return_value = [row1, row2]

        result = _get_synced_movie_paths()
        # Empty string is falsy, so it should be excluded
        assert result == {"/subs/movie1.srt"}


class TestProcessMediaActions:
    """Test _process_media_action for scan-disk and search-missing."""

    @patch("subtitles.mass_operations.series_scan_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_scan_disk_series(self, mock_jobs_queue, mock_scan):
        from subtitles.mass_operations import _process_media_action

        items = [{"type": "series", "sonarrSeriesId": 1}]
        result = _process_media_action(items, action="scan-disk", job_id="test")

        mock_scan.assert_called_once_with(1)
        assert result["queued"] == 1

    @patch("subtitles.mass_operations.movies_scan_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_scan_disk_movies(self, mock_jobs_queue, mock_scan):
        from subtitles.mass_operations import _process_media_action

        items = [{"type": "movie", "radarrId": 10}]
        result = _process_media_action(items, action="scan-disk", job_id="test")

        mock_scan.assert_called_once_with(10)
        assert result["queued"] == 1

    @patch("subtitles.mass_operations.series_download_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_search_missing_series(self, mock_jobs_queue, mock_download):
        from subtitles.mass_operations import _process_media_action

        mock_jobs_queue.claim_inline_job.return_value = "test"
        items = [{"type": "series", "sonarrSeriesId": 1}]
        result = _process_media_action(items, action="search-missing", job_id="test")

        mock_download.assert_called_once_with(
            1, job_id="test", job_sub_function=True, arr_instance_id=None
        )
        assert result["queued"] == 1
        # The kwargs mirror the ones the series route's self-queue binds, so
        # this is the job a series-page Search queued for the same show.
        mock_jobs_queue.claim_inline_job.assert_called_once_with(
            "subtitles.mass_download.series",
            "series_download_subtitles",
            kwargs={"no": 1, "job_sub_function": False, "arr_instance_id": None},
            job_id="test",
        )
        mock_jobs_queue.release_inline_job.assert_called_once_with(
            "subtitles.mass_download.series",
            "series_download_subtitles",
            kwargs={"no": 1, "job_sub_function": False, "arr_instance_id": None},
        )

    @patch("subtitles.mass_operations.series_download_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_search_missing_releases_a_show_whose_search_failed_or_was_stopped(
        self, mock_jobs_queue, mock_download
    ):
        from app.jobs_queue import JobCancelled, JobFailed
        from subtitles.mass_operations import _process_media_action

        items = [{"type": "series", "sonarrSeriesId": 1}]

        # A show whose directory is gone fails its item, and Stop raises out
        # of the batch. The claim is released either way, or the show could
        # never be searched again this run.
        mock_jobs_queue.claim_inline_job.return_value = "test"
        mock_download.side_effect = OSError(
            "Series directory not found. Path mapping issue?"
        )
        with pytest.raises(JobFailed):
            _process_media_action(items, action="search-missing", job_id="test")

        mock_jobs_queue.release_inline_job.assert_called_once_with(
            "subtitles.mass_download.series",
            "series_download_subtitles",
            kwargs={"no": 1, "job_sub_function": False, "arr_instance_id": None},
        )

        mock_jobs_queue.reset_mock()
        mock_jobs_queue.claim_inline_job.return_value = "test"
        mock_download.side_effect = JobCancelled(
            "Job Search (test) was cancelled", job_id="test"
        )
        with pytest.raises(JobCancelled):
            _process_media_action(items, action="search-missing", job_id="test")

        mock_jobs_queue.release_inline_job.assert_called_once_with(
            "subtitles.mass_download.series",
            "series_download_subtitles",
            kwargs={"no": 1, "job_sub_function": False, "arr_instance_id": None},
        )

    @patch("subtitles.mass_operations.series_download_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_search_missing_skips_a_series_another_job_is_already_searching(
        self, mock_jobs_queue, mock_download
    ):
        from subtitles.mass_operations import _process_media_action

        mock_jobs_queue.claim_inline_job.return_value = 99
        items = [{"type": "series", "sonarrSeriesId": 1, "arr_instance_id": 7}]
        result = _process_media_action(items, action="search-missing", job_id="test")

        mock_download.assert_not_called()
        # Another job owns the search, so this batch leaves its claim alone.
        mock_jobs_queue.release_inline_job.assert_not_called()
        assert result == {"queued": 0, "skipped": 1, "errors": []}

    @patch("subtitles.mass_operations.series_download_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_search_missing_runs_one_search_for_a_series_repeated_in_the_selection(
        self, mock_jobs_queue, mock_download
    ):
        from subtitles.mass_operations import _process_media_action

        mock_jobs_queue.claim_inline_job.return_value = "test"
        items = [
            {"type": "series", "sonarrSeriesId": 1},
            {"type": "episode", "sonarrSeriesId": 1, "sonarrEpisodeId": 5},
        ]
        result = _process_media_action(items, action="search-missing", job_id="test")

        mock_download.assert_called_once_with(
            1, job_id="test", job_sub_function=True, arr_instance_id=None
        )
        # The repeated show is skipped by the batch's own record of searched
        # shows, before another claim is asked for.
        mock_jobs_queue.claim_inline_job.assert_called_once()
        assert result["queued"] == 1
        assert result["skipped"] == 1

    def test_the_batch_claim_matches_the_self_queued_series_search(self, monkeypatch):
        from unittest.mock import MagicMock

        from app import jobs_queue as jobs_module
        from subtitles.mass_download import series as series_module

        class NoThread:
            def __init__(self, **kwargs):
                pass

            def start(self):
                pass

        monkeypatch.setattr(jobs_module, "Thread", NoThread)
        monkeypatch.setattr(jobs_module, "event_stream", lambda **kwargs: None)
        queue = jobs_module.JobsQueue()
        monkeypatch.setattr(series_module, "jobs_queue", queue)
        # The self-queue names the job from the show's title.
        monkeypatch.setattr(
            series_module,
            "database",
            MagicMock(scalar=MagicMock(return_value="Some Show")),
        )

        claim = {"no": 42, "job_sub_function": False, "arr_instance_id": 7}

        try:
            # A series-page Search queues the show's search: the real function
            # binding its own arguments, job_id and all.
            queued = series_module.series_download_subtitles(42, arr_instance_id=7)

            # A batch that asks afterwards gets that job's id, not its own:
            # the show is already being searched.
            assert (
                queue.claim_inline_job(
                    "subtitles.mass_download.series",
                    "series_download_subtitles",
                    kwargs=claim,
                    job_id=10,
                )
                == queued
            )

            # A batch that claims first publishes its run: a Search that
            # arrives for that show follows the batch job instead of queueing
            # a second search.
            other = dict(claim, no=43)
            assert (
                queue.claim_inline_job(
                    "subtitles.mass_download.series",
                    "series_download_subtitles",
                    kwargs=other,
                    job_id=10,
                )
                == 10
            )
            assert series_module.series_download_subtitles(43, arr_instance_id=7) == 10
            assert len(queue.jobs_pending_queue) == 1

            # Once the batch releases its claim, the show's search queues again.
            queue.release_inline_job(
                "subtitles.mass_download.series",
                "series_download_subtitles",
                kwargs=other,
            )
            assert series_module.series_download_subtitles(43, arr_instance_id=7) != 10
        finally:
            queue.jobs_pending_queue.clear()
            queue._inline_claims.clear()

    @patch("subtitles.mass_operations.movies_download_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_search_missing_movies(self, mock_jobs_queue, mock_download):
        from subtitles.mass_operations import _process_media_action

        mock_jobs_queue.claim_inline_job.return_value = "test"
        items = [{"type": "movie", "radarrId": 10}]
        result = _process_media_action(items, action="search-missing", job_id="test")

        mock_download.assert_called_once_with(
            10, job_id="test", job_sub_function=True, arr_instance_id=None
        )
        assert result["queued"] == 1
        # The kwargs mirror the ones the movie route's self-queue binds, so
        # this is the job a movie-page Search queued for the same movie.
        mock_jobs_queue.claim_inline_job.assert_called_once_with(
            "subtitles.mass_download.movies",
            "movies_download_subtitles",
            kwargs={"no": 10, "job_sub_function": False, "arr_instance_id": None},
            job_id="test",
        )
        mock_jobs_queue.release_inline_job.assert_called_once_with(
            "subtitles.mass_download.movies",
            "movies_download_subtitles",
            kwargs={"no": 10, "job_sub_function": False, "arr_instance_id": None},
        )

    @patch("subtitles.mass_operations.movies_download_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_search_missing_releases_a_movie_whose_search_failed_or_was_stopped(
        self, mock_jobs_queue, mock_download
    ):
        from app.jobs_queue import JobCancelled, JobFailed
        from subtitles.mass_operations import _process_media_action

        items = [{"type": "movie", "radarrId": 10}]

        # A movie whose directory is gone fails its item, and Stop raises out
        # of the batch. The claim is released either way, or the movie could
        # never be searched again this run.
        mock_jobs_queue.claim_inline_job.return_value = "test"
        mock_download.side_effect = OSError("Movie path doesn't exists.")
        with pytest.raises(JobFailed):
            _process_media_action(items, action="search-missing", job_id="test")

        mock_jobs_queue.release_inline_job.assert_called_once_with(
            "subtitles.mass_download.movies",
            "movies_download_subtitles",
            kwargs={"no": 10, "job_sub_function": False, "arr_instance_id": None},
        )

        mock_jobs_queue.reset_mock()
        mock_jobs_queue.claim_inline_job.return_value = "test"
        mock_download.side_effect = JobCancelled(
            "Job Search (test) was cancelled", job_id="test"
        )
        with pytest.raises(JobCancelled):
            _process_media_action(items, action="search-missing", job_id="test")

        mock_jobs_queue.release_inline_job.assert_called_once_with(
            "subtitles.mass_download.movies",
            "movies_download_subtitles",
            kwargs={"no": 10, "job_sub_function": False, "arr_instance_id": None},
        )

    @patch("subtitles.mass_operations.movies_download_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_search_missing_skips_a_movie_another_job_is_already_searching(
        self, mock_jobs_queue, mock_download
    ):
        from subtitles.mass_operations import _process_media_action

        mock_jobs_queue.claim_inline_job.return_value = 99
        items = [{"type": "movie", "radarrId": 10, "arr_instance_id": 7}]
        result = _process_media_action(items, action="search-missing", job_id="test")

        mock_download.assert_not_called()
        # Another job owns the search, so this batch leaves its claim alone.
        mock_jobs_queue.release_inline_job.assert_not_called()
        assert result == {"queued": 0, "skipped": 1, "errors": []}

    @patch("subtitles.mass_operations.movies_download_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_search_missing_runs_one_search_for_a_movie_repeated_in_the_selection(
        self, mock_jobs_queue, mock_download
    ):
        from subtitles.mass_operations import _process_media_action

        mock_jobs_queue.claim_inline_job.return_value = "test"
        items = [
            {"type": "movie", "radarrId": 10, "arr_instance_id": 7},
            {"type": "movie", "radarrId": 10, "arr_instance_id": 7},
        ]
        result = _process_media_action(items, action="search-missing", job_id="test")

        mock_download.assert_called_once_with(
            10, job_id="test", job_sub_function=True, arr_instance_id=7
        )
        # The repeated movie is skipped by the batch's own record of searched
        # movies, before another claim is asked for.
        mock_jobs_queue.claim_inline_job.assert_called_once()
        assert result["queued"] == 1
        assert result["skipped"] == 1

    def test_the_batch_claim_matches_the_self_queued_movie_search(self, monkeypatch):
        from unittest.mock import MagicMock

        from app import jobs_queue as jobs_module
        from subtitles.mass_download import movies as movies_module

        class NoThread:
            def __init__(self, **kwargs):
                pass

            def start(self):
                pass

        monkeypatch.setattr(jobs_module, "Thread", NoThread)
        monkeypatch.setattr(jobs_module, "event_stream", lambda **kwargs: None)
        queue = jobs_module.JobsQueue()
        monkeypatch.setattr(movies_module, "jobs_queue", queue)
        # The self-queue names the job from the movie's title.
        monkeypatch.setattr(
            movies_module,
            "database",
            MagicMock(scalar=MagicMock(return_value="Some Movie")),
        )

        claim = {"no": 42, "job_sub_function": False, "arr_instance_id": 7}

        try:
            # A movie-page Search queues the movie's search: the real function
            # binding its own arguments, job_id and all.
            movies_module.movies_download_subtitles(42, arr_instance_id=7)
            queued = queue.jobs_pending_queue[0].job_id

            # A batch that asks afterwards gets that job's id, not its own:
            # the movie is already being searched.
            assert (
                queue.claim_inline_job(
                    "subtitles.mass_download.movies",
                    "movies_download_subtitles",
                    kwargs=claim,
                    job_id=10,
                )
                == queued
            )

            # A batch that claims first publishes its run: a Search that
            # arrives for that movie follows the batch job instead of queueing
            # a second search.
            other = dict(claim, no=43)
            assert (
                queue.claim_inline_job(
                    "subtitles.mass_download.movies",
                    "movies_download_subtitles",
                    kwargs=other,
                    job_id=10,
                )
                == 10
            )
            movies_module.movies_download_subtitles(43, arr_instance_id=7)
            assert len(queue.jobs_pending_queue) == 1

            # Once the batch releases its claim, the movie's search queues again.
            queue.release_inline_job(
                "subtitles.mass_download.movies",
                "movies_download_subtitles",
                kwargs=other,
            )
            movies_module.movies_download_subtitles(43, arr_instance_id=7)
            assert len(queue.jobs_pending_queue) == 2
        finally:
            queue.jobs_pending_queue.clear()
            queue._inline_claims.clear()

    @patch("subtitles.mass_operations.movies_download_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_cancelled_movie_stops_the_batch_without_queuing_more_movies(
        self, mock_jobs_queue, mock_download
    ):
        from app.jobs_queue import JobCancelled
        from subtitles.mass_operations import _process_media_action

        mock_jobs_queue.claim_inline_job.return_value = "test"
        mock_download.side_effect = JobCancelled("batch stopped", job_id="test")
        items = [
            {"type": "movie", "radarrId": 10},
            {"type": "movie", "radarrId": 11},
        ]

        with pytest.raises(JobCancelled):
            _process_media_action(items, action="search-missing", job_id="test")

        mock_download.assert_called_once_with(
            10, job_id="test", job_sub_function=True, arr_instance_id=None
        )

    def test_inline_movie_search_keeps_progress_owned_by_the_batch_job(
        self, monkeypatch
    ):
        from types import SimpleNamespace

        from subtitles.mass_download import movies

        movie = SimpleNamespace(
            path="/movies/Example.mkv",
            missing_subtitles="[]",
            audio_language="[]",
            radarrId=10,
            sceneName="Example",
            title="Example",
            year="2025",
            tags="[]",
            monitored="True",
            profileId=None,
            arr_instance_id=None,
            subtitles="[]",
        )
        progress = []
        names = []

        class Queue:
            def add_job_from_function(self, *args, **kwargs):
                pytest.fail("An inline movie search must not enqueue another job")

            def update_job_progress(self, **kwargs):
                progress.append(kwargs)

            def update_job_name(self, **kwargs):
                names.append(kwargs)

        monkeypatch.setattr(movies, "jobs_queue", Queue())
        monkeypatch.setattr(
            movies,
            "database",
            SimpleNamespace(execute=lambda _: SimpleNamespace(first=lambda: movie)),
        )
        monkeypatch.setattr(movies, "get_exclusion_clause", lambda _: [])
        monkeypatch.setattr(movies, "get_audio_profile_languages", lambda _: [])
        monkeypatch.setattr(movies, "get_providers", lambda: [])
        monkeypatch.setattr(
            movies.path_mappings,
            "path_replace_instance",
            lambda path, owner, kind: "/movies/Example.mkv",
        )
        monkeypatch.setattr(movies.os.path, "exists", lambda _: True)

        movies.movies_download_subtitles(10, job_id=7, job_sub_function=True)

        assert len(progress) == 2
        assert all(update["job_id"] == 7 for update in progress)
        assert all(
            "progress_max" not in update and "progress_value" not in update
            for update in progress
        )
        assert names == []

    @patch("subtitles.mass_operations.series_scan_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_scan_disk_series_passes_arr_instance_id(self, mock_jobs_queue, mock_scan):
        from subtitles.mass_operations import _process_media_action

        items = [{"type": "series", "sonarrSeriesId": 1, "arr_instance_id": 7}]
        result = _process_media_action(items, action="scan-disk", job_id="test")

        mock_scan.assert_called_once_with(1, arr_instance_id=7)
        assert result["queued"] == 1

    @patch("subtitles.mass_operations.movies_scan_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_scan_disk_movies_passes_arr_instance_id(self, mock_jobs_queue, mock_scan):
        from subtitles.mass_operations import _process_media_action

        items = [{"type": "movie", "radarrId": 10, "arr_instance_id": 8}]
        result = _process_media_action(items, action="scan-disk", job_id="test")

        mock_scan.assert_called_once_with(10, arr_instance_id=8)
        assert result["queued"] == 1

    @patch("subtitles.mass_operations.upgrade_movies_subtitles")
    @patch("subtitles.mass_operations.upgrade_episodes_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_upgrade_passes_instance_scoped_filters(
        self, mock_jobs_queue, mock_upgrade_series, mock_upgrade_movies
    ):
        from subtitles.mass_operations import _process_media_action

        items = [
            {"type": "series", "sonarrSeriesId": 1, "arr_instance_id": 2},
            {"type": "series", "sonarrSeriesId": 1, "arr_instance_id": 3},
            {"type": "movie", "radarrId": 10, "arr_instance_id": 4},
            {"type": "movie", "radarrId": 10, "arr_instance_id": 5},
        ]
        result = _process_media_action(items, action="upgrade", job_id="test")

        mock_upgrade_series.assert_called_once_with(
            job_id="test",
            sonarr_series_filters=[(1, 2), (1, 3)],
        )
        mock_upgrade_movies.assert_called_once_with(
            job_id="test",
            radarr_filters=[(10, 4), (10, 5)],
        )
        assert result["queued"] == 4
        assert result["errors"] == []

    @patch("subtitles.mass_operations.upgrade_episodes_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_a_stopped_upgrade_stays_cancelled(
        self, mock_jobs_queue, mock_upgrade_series
    ):
        """Cancellation is not a failed item: it must reach the queue as itself."""
        from app.jobs_queue import JobCancelled
        from subtitles.mass_operations import _process_media_action

        mock_upgrade_series.side_effect = JobCancelled("stopped")
        with pytest.raises(JobCancelled):
            _process_media_action(
                [{"type": "series", "sonarrSeriesId": 1}],
                action="upgrade",
                job_id="test",
            )

    @patch("subtitles.mass_operations.upgrade_episodes_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_a_failed_upgrade_fails_the_batch(
        self, mock_jobs_queue, mock_upgrade_series
    ):
        from app.jobs_queue import JobFailed
        from subtitles.mass_operations import _process_media_action

        mock_upgrade_series.side_effect = RuntimeError("provider pool exploded")
        with pytest.raises(JobFailed, match="provider pool exploded"):
            _process_media_action(
                [{"type": "series", "sonarrSeriesId": 1}],
                action="upgrade",
                job_id="test",
            )

    @patch("subtitles.mass_operations.series_scan_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_error_handling(self, mock_jobs_queue, mock_scan):
        from subtitles.mass_operations import _process_media_action

        from app.jobs_queue import JobFailed

        mock_scan.side_effect = RuntimeError("scan failed")
        items = [{"type": "series", "sonarrSeriesId": 1}]
        # A failed item fails the batch job with the item's reason, so the
        # error reaches the Jobs drawer instead of the unread returned value.
        with pytest.raises(JobFailed) as raised:
            _process_media_action(items, action="scan-disk", job_id="test")

        assert "1 of 1 items failed" in str(raised.value)
        assert "series 1 (scan failed)" in str(raised.value)

    @patch("subtitles.mass_operations.jobs_queue")
    def test_unknown_type_skipped_scan_disk(self, mock_jobs_queue):
        from subtitles.mass_operations import _process_media_action

        items = [{"type": "unknown", "id": 1}]
        result = _process_media_action(items, action="scan-disk", job_id="test")

        assert result["skipped"] == 1
        assert result["queued"] == 0

    @patch("subtitles.mass_operations.jobs_queue")
    def test_unknown_type_skipped_search_missing(self, mock_jobs_queue):
        from subtitles.mass_operations import _process_media_action

        items = [{"type": "unknown", "id": 1}]
        result = _process_media_action(items, action="search-missing", job_id="test")

        assert result["skipped"] == 1
        assert result["queued"] == 0


class TestForceResync:
    """Test that force_resync=True collects already-synced subtitles."""

    def _make_episode(
        self,
        ep_id=1,
        series_id=10,
        path="/video/ep1.mkv",
        subtitles="[['en', '/subs/ep1.en.srt']]",
    ):
        ep = MagicMock()
        ep.sonarrEpisodeId = ep_id
        ep.sonarrSeriesId = series_id
        ep.path = path
        ep.subtitles = subtitles
        return ep

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths")
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_force_resync_collects_already_synced(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace.side_effect = lambda x: x
        mock_path_map.path_replace_reverse.side_effect = lambda x: x
        mock_synced_ep.return_value = {"/subs/ep1.en.srt"}

        episode = self._make_episode()
        mock_db.execute.return_value.all.return_value = [episode]

        items_list = [{"type": "episode", "sonarrEpisodeId": 1}]
        items, skipped = _collect_subtitle_items(
            items_list, action="sync", options={"force_resync": True}
        )

        # With force_resync=True, the already-synced subtitle should still be collected
        assert len(items) == 1
        assert skipped == 0

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_force_resync_still_skips_generated_sync_outputs(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_path_map.path_replace.side_effect = lambda x: x
        mock_path_map.path_replace_reverse.side_effect = lambda x: x
        mock_path_map.path_replace_instance.side_effect = lambda p, *a, **kw: p
        mock_path_map.path_replace_reverse_instance.side_effect = lambda p, *a, **kw: p

        episode = self._make_episode(
            subtitles="[['en:sync-ffsubsync', '/subs/ep1.en.ffsubsync.srt']]"
        )
        mock_db.execute.return_value.all.return_value = [episode]

        items_list = [{"type": "episode", "sonarrEpisodeId": 1}]
        items, skipped = _collect_subtitle_items(
            items_list, action="sync", options={"force_resync": True}
        )

        assert items == []
        assert skipped == 1


class TestTranslateSkipsExistingLang:
    """Test translate action skips episodes/movies that already have the target language."""

    def _make_episode(
        self,
        ep_id=1,
        series_id=10,
        path="/video/ep1.mkv",
        subtitles="[['en', '/subs/ep1.en.srt'], ['hu', '/subs/ep1.hu.srt']]",
    ):
        ep = MagicMock()
        ep.sonarrEpisodeId = ep_id
        ep.sonarrSeriesId = series_id
        ep.path = path
        ep.subtitles = subtitles
        return ep

    def _make_movie(
        self,
        radarr_id=1,
        path="/video/movie1.mkv",
        subtitles="[['en', '/subs/movie1.en.srt'], ['hu', '/subs/movie1.hu.srt']]",
    ):
        movie = MagicMock()
        movie.radarrId = radarr_id
        movie.path = path
        movie.subtitles = subtitles
        return movie

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_skips_episode_when_target_lang_exists(
        self, mock_settings, mock_db, mock_path_map, mock_isfile
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_settings.general.use_sonarr = False
        mock_settings.general.use_radarr = False
        mock_path_map.path_replace.side_effect = lambda x: x

        # Episode already has 'hu' subtitle
        episode = self._make_episode()
        mock_db.execute.return_value.all.return_value = [episode]

        items = [{"type": "episode", "sonarrEpisodeId": 1}]
        # Translate to 'hu' which already exists
        collected, skipped = _collect_subtitle_items(
            items, "translate", {"to_lang": "hu"}
        )

        assert len(collected) == 0
        assert skipped == 1

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_collects_episode_when_target_lang_missing(
        self, mock_settings, mock_db, mock_path_map, mock_isfile
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_settings.general.use_sonarr = False
        mock_settings.general.use_radarr = False
        mock_path_map.path_replace.side_effect = lambda x: x

        # Episode has 'en' but NOT 'hu'
        episode = self._make_episode(subtitles="[['en', '/subs/ep1.en.srt']]")
        mock_db.execute.return_value.all.return_value = [episode]

        items = [{"type": "episode", "sonarrEpisodeId": 1}]
        collected, skipped = _collect_subtitle_items(
            items, "translate", {"to_lang": "hu"}
        )

        assert len(collected) == 1
        assert skipped == 0

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_skips_movie_when_target_lang_exists(
        self, mock_settings, mock_db, mock_path_map, mock_isfile
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_settings.general.use_sonarr = False
        mock_settings.general.use_radarr = False
        mock_path_map.path_replace_movie.side_effect = lambda x: x

        movie = self._make_movie()
        mock_db.execute.return_value.all.return_value = [movie]

        items = [{"type": "movie", "radarrId": 1}]
        collected, skipped = _collect_subtitle_items(
            items, "translate", {"to_lang": "hu"}
        )

        assert len(collected) == 0
        assert skipped == 1


class TestTranslateSourceLanguageFilter:
    """Test that batch translate only queues subtitles matching the requested source language."""

    def _make_episode(
        self,
        ep_id=1,
        series_id=10,
        path="/video/ep1.mkv",
        subtitles="[['en', '/subs/ep1.en.srt'], ['fr', '/subs/ep1.fr.srt']]",
    ):
        ep = MagicMock()
        ep.sonarrEpisodeId = ep_id
        ep.sonarrSeriesId = series_id
        ep.path = path
        ep.subtitles = subtitles
        return ep

    def _make_movie(
        self,
        radarr_id=10,
        path="/video/movie.mkv",
        subtitles="[['en', '/subs/movie.en.srt'], ['fr', '/subs/movie.fr.srt']]",
    ):
        movie = MagicMock()
        movie.radarrId = radarr_id
        movie.path = path
        movie.subtitles = subtitles
        return movie

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_translate_only_queues_source_language_episodes(
        self, mock_settings, mock_db, mock_path_map, mock_isfile
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_settings.general.use_sonarr = False
        mock_settings.general.use_radarr = False
        mock_path_map.path_replace.side_effect = lambda x: x

        # Episode has both EN and FR subtitles
        episode = self._make_episode()
        mock_db.execute.return_value.all.return_value = [episode]

        items = [{"type": "episode", "sonarrEpisodeId": 1}]
        # Request EN->HU translation: only EN subtitle should be queued
        collected, skipped = _collect_subtitle_items(
            items, "translate", {"from_lang": "en", "to_lang": "hu"}
        )

        assert len(collected) == 1
        assert collected[0]["srt_lang"] == "en"
        assert skipped == 1  # FR subtitle skipped

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_translate_only_queues_source_language_movies(
        self, mock_settings, mock_db, mock_path_map, mock_isfile
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_settings.general.use_sonarr = False
        mock_settings.general.use_radarr = False
        mock_path_map.path_replace_movie.side_effect = lambda x: x

        # Movie has both EN and FR subtitles
        movie = self._make_movie()
        mock_db.execute.return_value.all.return_value = [movie]

        items = [{"type": "movie", "radarrId": 10}]
        # Request EN->HU: only EN should be queued
        collected, skipped = _collect_subtitle_items(
            items, "translate", {"from_lang": "en", "to_lang": "hu"}
        )

        assert len(collected) == 1
        assert collected[0]["srt_lang"] == "en"
        assert skipped == 1  # FR skipped

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_translate_without_source_lang_queues_all(
        self, mock_settings, mock_db, mock_path_map, mock_isfile
    ):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_settings.general.use_sonarr = False
        mock_settings.general.use_radarr = False
        mock_path_map.path_replace.side_effect = lambda x: x

        episode = self._make_episode()
        mock_db.execute.return_value.all.return_value = [episode]

        items = [{"type": "episode", "sonarrEpisodeId": 1}]
        # No from_lang specified: all subtitles should be queued
        collected, skipped = _collect_subtitle_items(
            items, "translate", {"to_lang": "hu"}
        )

        assert len(collected) == 2
        assert skipped == 0


class TestTranslateDefaultOptions:
    """Test translate action uses defaults when options omit from_lang/to_lang."""

    @patch("subtitles.tools.translate.main.translate_subtitles_file", return_value=True)
    def test_translate_default_options(self, mock_translate):
        from subtitles.mass_operations import _process_subtitle_item

        item = {
            "video_path": "/video/test.mkv",
            "srt_path": "/subs/test.en.srt",
            "srt_lang": "en",
            "forced": False,
            "hi": False,
            "sonarr_series_id": 10,
            "sonarr_episode_id": 1,
            "radarr_id": None,
            "max_offset_seconds": "60",
            "no_fix_framerate": True,
            "gss": True,
            "metadata": MagicMock(),
        }
        result = _process_subtitle_item(item, "translate", {}, "test_job")
        assert result is True
        call_kwargs = mock_translate.call_args[1]
        # from_lang defaults to item's srt_lang
        assert call_kwargs["from_lang"] == "en"
        # to_lang defaults to 'en'
        assert call_kwargs["to_lang"] == "en"


class TestMediaActionEpisodeType:
    """Test scan-disk with type='episode'."""

    @patch("subtitles.mass_operations.series_scan_subtitles")
    @patch("subtitles.mass_operations.jobs_queue")
    def test_scan_disk_episode_type(self, mock_jobs_queue, mock_scan):
        from subtitles.mass_operations import _process_media_action

        items = [{"type": "episode", "sonarrSeriesId": 5}]
        result = _process_media_action(items, action="scan-disk", job_id="test")

        mock_scan.assert_called_once_with(5)
        assert result["queued"] == 1
        assert result["skipped"] == 0


class TestSchedulerIntegration:
    """Test scheduler integration when items=None."""

    @patch("subtitles.mass_operations._collect_subtitle_items")
    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations.settings")
    def test_items_none_with_job_id_syncs_entire_library(
        self, mock_settings, mock_jobs_queue, mock_collect
    ):
        from subtitles.mass_operations import mass_batch_operation

        mock_settings.general.use_sonarr = True
        mock_settings.general.use_radarr = True
        mock_collect.return_value = ([], 0)

        result = mass_batch_operation(items=None, action="sync", job_id="test")  # noqa: F841

        # When items=None, _collect_subtitle_items should be called with items=None
        mock_collect.assert_called_once()
        args = mock_collect.call_args
        assert args[0][0] is None  # items arg should be None

    @patch("subtitles.mass_operations.jobs_queue")
    def test_no_job_id_requeues_via_jobs_queue(self, mock_jobs_queue):
        """When called without job_id (e.g. from scheduler), should re-queue itself
        via add_job_from_function instead of processing inline."""
        from subtitles.mass_operations import mass_batch_operation

        result = mass_batch_operation(items=None, action="sync", job_id=None)

        # Should return None (re-queued, no inline processing)
        assert result is None
        # Should have called add_job_from_function to re-queue with a real job_id
        mock_jobs_queue.add_job_from_function.assert_called_once()
        call_args = mock_jobs_queue.add_job_from_function.call_args
        assert "Mass Sync" in call_args[0][0]
        assert call_args[1]["is_progress"] is True


class TestCollectPerInstancePathMapping:
    """F7 regression: _collect_episodes and _collect_movies must use
    path_replace_instance, not the global path_replace / path_replace_movie.

    Before the fix the collected video_path and srt_path were derived via the
    global mapping even though ep.arr_instance_id / movie.arr_instance_id was
    available on the row; per-instance path_mappings configured on the owning
    instance were silently ignored.
    """

    def _make_episode(
        self,
        path="/remote/tv/ep.mkv",
        subtitles="[['en', '/remote/tv/ep.en.srt']]",
        arr_instance_id=7,
    ):
        ep = MagicMock()
        ep.sonarrEpisodeId = 1
        ep.sonarrSeriesId = 10
        ep.path = path
        ep.subtitles = subtitles
        ep.arr_instance_id = arr_instance_id
        return ep

    def _make_movie(
        self,
        path="/remote/movies/film.mkv",
        subtitles="[['en', '/remote/movies/film.en.srt']]",
        arr_instance_id=8,
    ):
        movie = MagicMock()
        movie.radarrId = 20
        movie.path = path
        movie.subtitles = subtitles
        movie.arr_instance_id = arr_instance_id
        return movie

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_collect_episodes_calls_path_replace_instance_with_owner_id(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        """path_replace_instance must be called with the row's arr_instance_id."""
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_settings.general.use_embedded_subs = True
        mock_path_map.path_replace_instance.side_effect = lambda p, *a, **kw: p.replace(
            "/remote", "/local"
        )
        mock_path_map.path_replace_reverse_instance.side_effect = lambda p, *a, **kw: p

        episode = self._make_episode(arr_instance_id=7)
        mock_db.execute.return_value.all.return_value = [episode]

        items_list = [{"type": "episode", "sonarrEpisodeId": 1}]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert skipped == 0
        assert len(items) == 1
        # Both video_path and srt_path must have gone through the per-instance mapping
        assert items[0]["video_path"] == "/local/tv/ep.mkv", (
            "video_path must use the per-instance mapping, not the global one"
        )
        assert items[0]["srt_path"] == "/local/tv/ep.en.srt", (
            "srt_path must use the per-instance mapping, not the global one"
        )

        # Assert path_replace_instance was called with the row's arr_instance_id (7)
        calls = mock_path_map.path_replace_instance.call_args_list
        assert any(c.args[1] == 7 for c in calls), (
            "path_replace_instance must be called with the owning arr_instance_id=7"
        )

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_collect_movies_calls_path_replace_instance_with_owner_id(
        self,
        mock_settings,
        mock_db,
        mock_synced_mov,
        mock_synced_ep,
        mock_path_map,
        mock_isfile,
    ):
        """path_replace_instance must be called with the movie row's arr_instance_id."""
        from subtitles.mass_operations import _collect_subtitle_items

        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_settings.general.use_embedded_subs = True
        mock_path_map.path_replace_instance.side_effect = lambda p, *a, **kw: p.replace(
            "/remote", "/local"
        )
        mock_path_map.path_replace_reverse_instance.side_effect = lambda p, *a, **kw: p

        movie = self._make_movie(arr_instance_id=8)
        mock_db.execute.return_value.all.return_value = [movie]

        items_list = [{"type": "movie", "radarrId": 20}]
        items, skipped = _collect_subtitle_items(items_list, action="sync", options={})

        assert skipped == 0
        assert len(items) == 1
        assert items[0]["video_path"] == "/local/movies/film.mkv", (
            "video_path must use the per-instance mapping, not the global one"
        )
        assert items[0]["srt_path"] == "/local/movies/film.en.srt", (
            "srt_path must use the per-instance mapping, not the global one"
        )

        calls = mock_path_map.path_replace_instance.call_args_list
        assert any(c.args[1] == 8 for c in calls), (
            "path_replace_instance must be called with the owning arr_instance_id=8"
        )


class TestMassBatchOperationProcessing:
    """Test mass_batch_operation end-to-end processing loop."""

    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._process_subtitle_item", return_value=True)
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_processes_collected_items(self, mock_collect, mock_process, mock_jq):
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = (
            [
                {"srt_path": "/subs/test.srt", "video_path": "/video/test.mkv"},
            ],
            0,
        )
        result = mass_batch_operation(
            items=[{"type": "movie", "radarrId": 1}],
            action="remove_HI",
            job_id="test",
        )
        assert result["queued"] == 1
        assert result["skipped"] == 0
        mock_process.assert_called_once()

    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_sync_progress_does_not_complete_before_item_finishes(
        self, mock_collect, mock_jq
    ):
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = (
            [
                {"srt_path": "/subs/test.srt", "video_path": "/video/test.mkv"},
            ],
            0,
        )
        progress_calls_before_processing = []

        def process_item(*args, **kwargs):
            progress_calls_before_processing.extend(
                mock_jq.update_job_progress.call_args_list
            )
            return True

        with patch(
            "subtitles.mass_operations._process_subtitle_item", side_effect=process_item
        ):
            result = mass_batch_operation(
                items=[{"type": "movie", "radarrId": 1}],
                action="sync",
                job_id="test",
            )

        assert result["queued"] == 1
        assert any(
            progress_call.kwargs.get("progress_value") == 0
            and progress_call.kwargs.get("progress_message") == "sync: test.srt (1/1)"
            for progress_call in progress_calls_before_processing
        )
        assert not any(
            progress_call.kwargs.get("progress_value") == 1
            for progress_call in progress_calls_before_processing
        )

    @patch("subtitles.mass_operations.jobs_queue")
    @patch(
        "subtitles.mass_operations._process_subtitle_item",
        side_effect=Exception("failed"),
    )
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_handles_processing_errors(self, mock_collect, mock_process, mock_jq):
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = (
            [
                {"srt_path": "/subs/test.srt", "video_path": "/video/test.mkv"},
            ],
            0,
        )
        from app.jobs_queue import JobFailed

        with pytest.raises(JobFailed) as raised:
            mass_batch_operation(
                items=[{"type": "movie", "radarrId": 1}],
                action="remove_HI",
                job_id="test",
            )
        assert "Mass remove_HI: 1 of 1 items failed (0 done, 0 skipped)" in str(
            raised.value
        )
        assert "test.srt (" in str(raised.value)

    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._process_subtitle_item", return_value=False)
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_counts_failed_processing(self, mock_collect, mock_process, mock_jq):
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = (
            [
                {"srt_path": "/subs/test.srt", "video_path": "/video/test.mkv"},
            ],
            0,
        )
        from app.jobs_queue import JobFailed

        # When _process_subtitle_item returns False the item failed, and the
        # batch job fails naming it.
        with pytest.raises(JobFailed) as raised:
            mass_batch_operation(
                items=[{"type": "movie", "radarrId": 1}],
                action="sync",
                job_id="test",
            )
        assert "test.srt (no sync engine produced output)" in str(raised.value)

    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._process_subtitle_item", return_value=True)
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_processes_multiple_items(self, mock_collect, mock_process, mock_jq):
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = (
            [
                {"srt_path": "/subs/test1.srt", "video_path": "/video/test1.mkv"},
                {"srt_path": "/subs/test2.srt", "video_path": "/video/test2.mkv"},
                {"srt_path": "/subs/test3.srt", "video_path": "/video/test3.mkv"},
            ],
            2,
        )
        result = mass_batch_operation(
            items=[{"type": "episode", "sonarrEpisodeId": 1}],
            action="sync",
            job_id="test",
        )
        assert result["queued"] == 3
        assert result["skipped"] == 2  # the 2 skipped from _collect_subtitle_items
        assert mock_process.call_count == 3


class TestMassTranslateFromEmbeddedTracks:
    """Mass translate sourcing from an embedded track.

    A user with anime libraries whose only English subtitles are inside the
    container could translate one episode at a time but not a series: the
    collector kept only entries carrying a path, and the indexer records an
    embedded track as ``[language, None, None]``.
    """

    def _episode(self, ep_id=1, series_id=10, path="/video/ep1.mkv", subtitles=None):
        ep = MagicMock()
        ep.sonarrEpisodeId = ep_id
        ep.sonarrSeriesId = series_id
        ep.path = path
        ep.subtitles = subtitles if subtitles is not None else "[['en', None, None]]"
        return ep

    def _collect(self, mock_db, episode, action="translate", options=None):
        from subtitles.mass_operations import _collect_subtitle_items

        mock_db.execute.return_value.all.return_value = [episode]
        return _collect_subtitle_items(
            [{"type": "episode", "sonarrEpisodeId": episode.sonarrEpisodeId}],
            action=action,
            options=options
            if options is not None
            else {"from_lang": "en", "to_lang": "nl"},
        )

    @staticmethod
    def _wire(mock_settings, mock_path_map):
        mock_settings.subsync.max_offset_seconds = 60
        mock_settings.subsync.gss = True
        mock_settings.subsync.no_fix_framerate = True
        mock_settings.general.use_embedded_subs = True
        mock_path_map.path_replace_instance.side_effect = lambda p, *a, **kw: p
        mock_path_map.path_replace_reverse_instance.side_effect = lambda p, *a, **kw: p

    # --- collecting -------------------------------------------------------

    @patch("subtitles.mass_operations.os.path.isfile", return_value=False)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_an_embedded_track_becomes_a_translate_source(
        self, mock_settings, mock_db, _sm, _se, mock_path_map, _isfile
    ):
        self._wire(mock_settings, mock_path_map)

        items, skipped = self._collect(mock_db, self._episode())

        assert len(items) == 1
        assert items[0]["embedded"] is True
        assert items[0]["srt_path"] is None
        assert items[0]["srt_lang"] == "en"
        assert items[0]["video_path"] == "/video/ep1.mkv"

    @patch("subtitles.mass_operations.os.path.isfile", return_value=False)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_sync_never_sees_an_embedded_track_at_all(
        self, mock_settings, mock_db, _sm, _se, mock_path_map, _isfile
    ):
        """There is no file to sync and no useful one to produce, so an
        embedded track is not a candidate. It must not reach the skipped tally
        either: counting every in-container track of every episode would make
        a mass sync report thousands of skips it never had before."""
        self._wire(mock_settings, mock_path_map)

        items, skipped = self._collect(
            mock_db, self._episode(), action="sync", options={}
        )

        assert items == []
        assert skipped == 0

    @patch("subtitles.mass_operations.os.path.isfile", return_value=False)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_a_mod_action_never_sees_an_embedded_track_either(
        self, mock_settings, mock_db, _sm, _se, mock_path_map, _isfile
    ):
        self._wire(mock_settings, mock_path_map)

        items, skipped = self._collect(
            mock_db, self._episode(), action="remove_HI", options={}
        )

        assert items == []
        assert skipped == 0

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_a_real_file_wins_over_the_embedded_track_of_the_same_language(
        self, mock_settings, mock_db, _sm, _se, mock_path_map, _isfile
    ):
        """Queueing both would run the same translation twice into one output."""
        self._wire(mock_settings, mock_path_map)
        episode = self._episode(
            subtitles="[['en', None, None], ['en', '/subs/ep1.en.srt', 100]]"
        )

        items, _skipped = self._collect(mock_db, episode)

        assert len(items) == 1
        assert items[0]["srt_path"] == "/subs/ep1.en.srt"
        assert not items[0].get("embedded")

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_an_existing_target_language_file_still_skips_the_item(
        self, mock_settings, mock_db, _sm, _se, mock_path_map, _isfile
    ):
        self._wire(mock_settings, mock_path_map)
        episode = self._episode(
            subtitles="[['en', None, None], ['nl', '/subs/ep1.nl.srt', 12]]"
        )

        items, skipped = self._collect(mock_db, episode)

        assert items == []
        assert skipped == 1

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_an_embedded_track_in_the_target_language_does_not_skip_the_item(
        self, mock_settings, mock_db, _sm, _se, mock_path_map, _isfile
    ):
        """The user asked for a subtitle file. An in-container Dutch track,
        which may be signs-only or a bitmap the player cannot restyle, is not
        that, and before embedded entries were visible here it never blocked
        the run."""
        self._wire(mock_settings, mock_path_map)
        episode = self._episode(subtitles="[['en', None, None], ['nl', None, None]]")

        items, _skipped = self._collect(mock_db, episode)

        assert len(items) == 1
        assert items[0]["srt_lang"] == "en"

    @patch("subtitles.mass_operations.os.path.isfile", return_value=True)
    @patch("subtitles.mass_operations.path_mappings")
    @patch("subtitles.mass_operations._get_synced_episode_paths", return_value=set())
    @patch("subtitles.mass_operations._get_synced_movie_paths", return_value=set())
    @patch("subtitles.mass_operations.database")
    @patch("subtitles.mass_operations.settings")
    def test_embedded_tracks_are_ignored_when_the_user_turned_them_off(
        self, mock_settings, mock_db, _sm, _se, mock_path_map, _isfile
    ):
        """The rows outlive the setting until the next index, so consuming
        them has to check it too."""
        self._wire(mock_settings, mock_path_map)
        mock_settings.general.use_embedded_subs = False

        items, _skipped = self._collect(mock_db, self._episode())

        assert items == []

    # --- processing -------------------------------------------------------

    def _embedded_item(self, **overrides):
        item = {
            "video_path": "/video/ep1.mkv",
            "srt_path": None,
            "srt_lang": "en",
            "embedded": True,
            "forced": False,
            "hi": False,
            "sonarr_series_id": 10,
            "sonarr_episode_id": 1,
            "radarr_id": None,
            "arr_instance_id": None,
            "metadata": MagicMock(),
        }
        item.update(overrides)
        return item

    @patch("subtitles.tools.translate.main.translate_subtitles_file", return_value=True)
    @patch(
        "subtitles.tools.translate.batch.extract_embedded_subtitle",
        return_value="/config/extracted_subs/ep1.en.srt",
    )
    def test_the_track_is_extracted_when_the_item_runs_not_when_it_is_collected(
        self, mock_extract, mock_translate
    ):
        """A whole-library batch must not extract every track up front."""
        from subtitles.mass_operations import _process_subtitle_item

        assert (
            _process_subtitle_item(
                self._embedded_item(),
                "translate",
                {"from_lang": "en", "to_lang": "nl"},
                "job",
            )
            is True
        )

        mock_extract.assert_called_once_with(
            "/video/ep1.mkv",
            "en",
            "episode",
            hi=False,
            forced=False,
            arr_instance_id=None,
        )
        assert (
            mock_translate.call_args[1]["source_srt_file"]
            == "/config/extracted_subs/ep1.en.srt"
        )
        assert mock_translate.call_args[1]["to_lang"] == "nl"

    @patch("subtitles.tools.translate.main.translate_subtitles_file")
    @patch(
        "subtitles.tools.translate.batch.extract_embedded_subtitle", return_value=None
    )
    def test_a_track_that_cannot_be_extracted_fails_only_its_own_item(
        self, mock_extract, mock_translate
    ):
        """A bitmap track such as PGS cannot become an SRT. That is this item's
        problem, not the batch's."""
        from subtitles.mass_operations import _process_subtitle_item

        assert (
            _process_subtitle_item(
                self._embedded_item(),
                "translate",
                {"from_lang": "en", "to_lang": "nl"},
                "job",
            )
            is False
        )
        mock_translate.assert_not_called()

    @patch("subtitles.tools.translate.main.translate_subtitles_file", return_value=True)
    @patch(
        "subtitles.tools.translate.batch.extract_embedded_subtitle",
        return_value="/config/extracted_subs/movie.en.srt",
    )
    def test_a_movie_track_is_extracted_as_a_movie(self, mock_extract, mock_translate):
        from subtitles.mass_operations import _process_subtitle_item

        item = self._embedded_item(
            sonarr_series_id=None,
            sonarr_episode_id=None,
            radarr_id=5,
            video_path="/video/movie.mkv",
        )

        assert (
            _process_subtitle_item(
                item, "translate", {"from_lang": "en", "to_lang": "nl"}, "job"
            )
            is True
        )

        mock_extract.assert_called_once_with(
            "/video/movie.mkv",
            "en",
            "movies",
            hi=False,
            forced=False,
            arr_instance_id=None,
        )

    @patch("subtitles.tools.translate.main.translate_subtitles_file", return_value=True)
    @patch(
        "subtitles.tools.translate.batch.extract_embedded_subtitle",
        return_value="/config/extracted_subs/ep1.en.hi.srt",
    )
    def test_the_source_variant_flags_reach_the_extractor(
        self, mock_extract, _translate
    ):
        """The cache key encodes hi and forced, and the wrong track would be a
        silently different subtitle."""
        from subtitles.mass_operations import _process_subtitle_item

        item = self._embedded_item(hi=True, forced=False)
        _process_subtitle_item(
            item, "translate", {"from_lang": "en", "to_lang": "nl"}, "job"
        )

        mock_extract.assert_called_once_with(
            "/video/ep1.mkv",
            "en",
            "episode",
            hi=True,
            forced=False,
            arr_instance_id=None,
        )

    @patch("subtitles.tools.translate.main.translate_subtitles_file", return_value=True)
    @patch("subtitles.tools.translate.batch.extract_embedded_subtitle")
    def test_an_ordinary_file_item_never_reaches_the_extractor(
        self, mock_extract, mock_translate
    ):
        from subtitles.mass_operations import _process_subtitle_item

        item = self._embedded_item(embedded=False, srt_path="/subs/ep1.en.srt")

        assert (
            _process_subtitle_item(
                item, "translate", {"from_lang": "en", "to_lang": "nl"}, "job"
            )
            is True
        )
        mock_extract.assert_not_called()
        assert mock_translate.call_args[1]["source_srt_file"] == "/subs/ep1.en.srt"


class TestMassBatchOperationWithEmbeddedItems:
    """The batch driver, run against an item that has no subtitle file.

    The collector and the per-item processor were both covered, and the loop
    between them was not, which is where an embedded item's srt_path of None
    reached os.path.basename and took the whole job down.
    """

    @patch(
        "subtitles.mass_operations._extract_translate_source",
        return_value="/extracted/test.en.srt",
    )
    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._process_subtitle_item", return_value=True)
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_a_batch_of_embedded_items_runs_to_completion(
        self, mock_collect, mock_process, mock_jq, mock_extract
    ):
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = (
            [
                {
                    "srt_path": None,
                    "embedded": True,
                    "srt_lang": "en",
                    "video_path": "/video/ep1.mkv",
                },
                {
                    "srt_path": None,
                    "embedded": True,
                    "srt_lang": "en",
                    "video_path": "/video/ep2.mkv",
                },
            ],
            0,
        )

        result = mass_batch_operation(
            items=[{"type": "episode", "sonarrEpisodeId": 1}],
            action="translate",
            job_id="test",
        )

        assert result["queued"] == 2
        assert mock_process.call_count == 2
        assert mock_extract.call_count == 2

    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_a_gate_that_closes_mid_batch_stops_extracting_embedded_tracks(
        self, mock_collect, mock_jobs_queue, monkeypatch
    ):
        from concurrent.futures import Future
        from types import SimpleNamespace

        from app.jobs_queue import JobFailed
        from subtitles import mass_operations
        from subtitles.tools.translate import availability, batch, main

        gate_open = True
        extracted_after_close = []

        def gate():
            return availability.TranslationAvailability(
                gate_open, "" if gate_open else "Translation was switched off"
            )

        def extract(video_path, language, media_type, **kwargs):
            if not gate_open:
                extracted_after_close.append(video_path)
            return video_path.replace("/video/", "/extracted/").replace(
                ".mkv", ".en.srt"
            )

        def translate(**kwargs):
            nonlocal gate_open
            gate_open = False
            return True

        def submit(function, item):
            future = Future()
            try:
                future.set_result(function(item))
            except Exception as error:
                future.set_exception(error)
            return future

        # Finish each submission inline so a refill after the first translation
        # always observes the closed gate, without relying on thread timing.
        executor = MagicMock()
        executor.submit.side_effect = submit
        monkeypatch.setattr(
            mass_operations, "ThreadPoolExecutor", lambda **kwargs: executor
        )
        monkeypatch.setattr(
            mass_operations,
            "settings",
            SimpleNamespace(general=SimpleNamespace(mass_embedded_extract_workers=1)),
        )
        monkeypatch.setattr(availability, "translation_available", gate)
        mock_extract = MagicMock(side_effect=extract)
        mock_translate = MagicMock(side_effect=translate)
        monkeypatch.setattr(batch, "extract_embedded_subtitle", mock_extract)
        monkeypatch.setattr(main, "translate_subtitles_file", mock_translate)
        mock_collect.return_value = (
            [
                {
                    "video_path": f"/video/ep{number}.mkv",
                    "srt_path": None,
                    "srt_lang": "en",
                    "embedded": True,
                    "forced": False,
                    "hi": False,
                    "sonarr_series_id": 10,
                    "sonarr_episode_id": number,
                    "radarr_id": None,
                    "metadata": None,
                }
                for number in range(1, 4)
            ],
            0,
        )

        with pytest.raises(JobFailed, match="Translation was switched off") as failure:
            mass_operations.mass_batch_operation(
                items=[{"type": "series", "sonarrSeriesId": 10}],
                action="translate",
                options={"from_lang": "en", "to_lang": "hu"},
                job_id="test",
            )

        mock_translate.assert_called_once()
        assert mock_translate.call_args.kwargs["sonarr_episode_id"] == 1
        assert "2 of 3 items failed (1 done, 0 skipped)" in str(failure.value)
        assert "ep2.mkv (en track) (Translation was switched off)" in str(failure.value)
        assert "ep3.mkv (en track) (Translation was switched off)" in str(failure.value)
        assert not extracted_after_close, extracted_after_close

    @patch(
        "subtitles.tools.translate.batch.extract_embedded_subtitle",
        return_value="/extracted/ep1.en.srt",
    )
    @patch("subtitles.tools.translate.main.translate_subtitles_file", return_value=True)
    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_a_gate_that_reopens_before_consuming_an_embedded_item_extracts_inline(
        self, mock_collect, mock_jobs_queue, mock_translate, mock_extract, monkeypatch
    ):
        from subtitles.mass_operations import mass_batch_operation
        from subtitles.tools.translate.availability import TranslationAvailability

        open_gate = TranslationAvailability(True, "")
        answers = iter(
            [
                open_gate,
                TranslationAvailability(False, "Translation was switched off"),
                open_gate,
                open_gate,
            ]
        )
        monkeypatch.setattr(
            "subtitles.tools.translate.availability.translation_available",
            MagicMock(side_effect=lambda *a, **k: next(answers, open_gate)),
        )
        mock_collect.return_value = (
            [TestMassTranslateFromEmbeddedTracks()._embedded_item()],
            0,
        )

        result = mass_batch_operation(
            items=[{"type": "episode", "sonarrEpisodeId": 1}],
            action="translate",
            options={"from_lang": "en", "to_lang": "hu"},
            job_id="test",
        )

        assert result == {"queued": 1, "skipped": 0, "errors": []}
        mock_extract.assert_called_once_with(
            "/video/ep1.mkv",
            "en",
            "episode",
            hi=False,
            forced=False,
            arr_instance_id=None,
        )
        assert (
            mock_translate.call_args.kwargs["source_srt_file"]
            == "/extracted/ep1.en.srt"
        )

    @patch(
        "subtitles.mass_operations._extract_translate_source",
        return_value="/extracted/test.en.srt",
    )
    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._process_subtitle_item", return_value=True)
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_the_progress_message_names_the_video_for_an_embedded_item(
        self, mock_collect, mock_process, mock_jq, mock_extract
    ):
        """There is no subtitle file to name, so the video plus the track's
        language is the only thing that identifies what is being worked on."""
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = (
            [
                {
                    "srt_path": None,
                    "embedded": True,
                    "srt_lang": "en",
                    "video_path": "/video/Show.S01E01.mkv",
                },
            ],
            0,
        )

        mass_batch_operation(
            items=[{"type": "episode", "sonarrEpisodeId": 1}],
            action="translate",
            job_id="test",
        )

        messages = [
            c.kwargs.get("progress_message", "")
            for c in mock_jq.update_job_progress.call_args_list
        ]
        assert any("Show.S01E01.mkv" in m and "en" in m for m in messages), messages
        assert not any("None" in m for m in messages), messages
        assert mock_extract.call_count == 1

    @patch("subtitles.mass_operations.jobs_queue")
    @patch("subtitles.mass_operations._process_subtitle_item", return_value=True)
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_a_file_item_still_names_the_subtitle(
        self, mock_collect, mock_process, mock_jq
    ):
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = (
            [
                {"srt_path": "/subs/ep1.en.srt", "video_path": "/video/ep1.mkv"},
            ],
            0,
        )

        mass_batch_operation(
            items=[{"type": "episode", "sonarrEpisodeId": 1}],
            action="sync",
            job_id="test",
        )

        messages = [
            c.kwargs.get("progress_message", "")
            for c in mock_jq.update_job_progress.call_args_list
        ]
        assert any("ep1.en.srt" in m for m in messages), messages

    @patch(
        "subtitles.mass_operations._extract_translate_source",
        return_value="/extracted/test.en.srt",
    )
    @patch("subtitles.mass_operations.jobs_queue")
    @patch(
        "subtitles.mass_operations._process_subtitle_item",
        side_effect=RuntimeError("boom"),
    )
    @patch("subtitles.mass_operations._collect_subtitle_items")
    def test_an_embedded_item_that_raises_is_counted_not_fatal(
        self, mock_collect, mock_process, mock_jq, mock_extract
    ):
        from subtitles.mass_operations import mass_batch_operation

        mock_collect.return_value = (
            [
                {
                    "srt_path": None,
                    "embedded": True,
                    "srt_lang": "en",
                    "video_path": "/video/ep1.mkv",
                },
                {
                    "srt_path": None,
                    "embedded": True,
                    "srt_lang": "en",
                    "video_path": "/video/ep2.mkv",
                },
            ],
            0,
        )

        from app.jobs_queue import JobFailed

        with pytest.raises(JobFailed) as raised:
            mass_batch_operation(
                items=[{"type": "episode", "sonarrEpisodeId": 1}],
                action="translate",
                job_id="test",
            )

        # Every item still ran; the batch fails at the end with both named.
        assert mock_process.call_count == 2
        assert mock_extract.call_count == 2
        assert "2 of 2 items failed" in str(raised.value)
        assert "ep1.mkv (en track)" in str(raised.value)
        assert "ep2.mkv (en track)" in str(raised.value)


class TestSubtitleVariantParsing:
    """A track can be both hearing-impaired and forced.

    The indexer writes `en:hi:forced` for one, appending hi and then forced.
    `languages_from_colon_seperated_string` reads only the first modifier, so
    it reports such a track as hi and not forced, which both lets it past the
    forced guard and mis-selects the stream at extraction time.
    """

    def test_both_modifiers_are_read_not_just_the_first(self):
        from subtitles.mass_operations import _subtitle_variant_key

        assert _subtitle_variant_key("en:hi:forced") == ("en", True, True)
        assert _subtitle_variant_key("en:forced:hi") == ("en", True, True)

    def test_a_single_modifier_still_reads_the_way_it_always_did(self):
        from subtitles.mass_operations import _subtitle_variant_key

        assert _subtitle_variant_key("en") == ("en", False, False)
        assert _subtitle_variant_key("en:hi") == ("en", True, False)
        assert _subtitle_variant_key("en:forced") == ("en", False, True)

    def test_an_unrelated_modifier_does_not_set_a_flag(self):
        from subtitles.mass_operations import _subtitle_variant_key

        assert _subtitle_variant_key("en:sync-ffsubsync") == ("en", False, False)
        assert _subtitle_variant_key("en:combined-hu") == ("en", False, False)

    def test_a_forced_and_hi_embedded_track_is_not_queued_for_translation(self):
        """The forced guard has to fire for it, the same as a plainly forced
        track: a forced subtitle is signs and songs, not dialogue."""
        from unittest.mock import MagicMock, patch

        with (
            patch("subtitles.mass_operations.settings") as settings,
            patch("subtitles.mass_operations.database") as db,
            patch("subtitles.mass_operations.path_mappings") as paths,
            patch(
                "subtitles.mass_operations._get_synced_episode_paths",
                return_value=set(),
            ),
            patch(
                "subtitles.mass_operations._get_synced_movie_paths", return_value=set()
            ),
        ):
            from subtitles.mass_operations import _collect_subtitle_items

            settings.subsync.max_offset_seconds = 60
            settings.subsync.gss = True
            settings.subsync.no_fix_framerate = True
            settings.general.use_embedded_subs = True
            paths.path_replace_instance.side_effect = lambda p, *a, **kw: p

            ep = MagicMock()
            ep.sonarrEpisodeId, ep.sonarrSeriesId = 1, 10
            ep.path = "/video/ep1.mkv"
            ep.subtitles = "[['en:hi:forced', None, None]]"
            db.execute.return_value.all.return_value = [ep]

            items, skipped = _collect_subtitle_items(
                [{"type": "episode", "sonarrEpisodeId": 1}],
                action="translate",
                options={"from_lang": "en", "to_lang": "nl"},
            )

        assert items == []
        assert skipped == 1


class TestEmbeddedExtractionCarriesTheOwningInstance:
    """#156: the collector maps forward per instance, so extraction must
    reverse with the same one. Without it every embedded item on a secondary
    instance fails, and the warning blames a bitmap codec."""

    @patch("subtitles.tools.translate.main.translate_subtitles_file", return_value=True)
    @patch(
        "subtitles.tools.translate.batch.extract_embedded_subtitle",
        return_value="/config/extracted_subs/ep.srt",
    )
    def test_the_owning_instance_reaches_the_extractor(self, mock_extract, _translate):
        from subtitles.mass_operations import _process_subtitle_item

        item = {
            "video_path": "/media4k/Show/ep.mkv",
            "srt_path": None,
            "srt_lang": "en",
            "embedded": True,
            "forced": False,
            "hi": False,
            "sonarr_series_id": 10,
            "sonarr_episode_id": 1,
            "radarr_id": None,
            "arr_instance_id": 4,
            "metadata": MagicMock(),
        }

        _process_subtitle_item(
            item, "translate", {"from_lang": "en", "to_lang": "nl"}, "job"
        )

        assert mock_extract.call_args.kwargs["arr_instance_id"] == 4


class TestDuplicateEmbeddedTracks:
    """A container often carries the same language twice.

    The indexer appends one entry per track with no de-duplication, so two
    English tracks become two identical pathless entries. Both would extract
    the same stream, translate it twice and overwrite one output, which on a
    paid translator is billed twice.
    """

    def test_identical_embedded_entries_collapse_to_one(self):
        from subtitles.mass_operations import _drop_embedded_duplicates

        subtitles = [("en", None), ("en", None), ("fr", None)]

        kept = _drop_embedded_duplicates(subtitles, lambda lang, path: True)

        assert kept == [("en", None), ("fr", None)]

    def test_different_variants_of_one_language_both_survive(self):
        """en and en:hi extract different streams and write different files."""
        from subtitles.mass_operations import _drop_embedded_duplicates

        subtitles = [("en", None), ("en:hi", None)]

        kept = _drop_embedded_duplicates(subtitles, lambda lang, path: True)

        assert kept == [("en", None), ("en:hi", None)]

    def test_a_file_still_beats_the_embedded_track_it_covers(self):
        from subtitles.mass_operations import _drop_embedded_duplicates

        subtitles = [("en", None), ("en", "/subs/a.en.srt"), ("en", None)]

        kept = _drop_embedded_duplicates(subtitles, lambda lang, path: True)

        assert kept == [("en", "/subs/a.en.srt")]

    def test_duplicate_files_are_left_alone(self):
        """Only the embedded side is de-duplicated here; two real files are
        somebody else's problem and were never touched by this."""
        from subtitles.mass_operations import _drop_embedded_duplicates

        subtitles = [("en", "/subs/a.en.srt"), ("en", "/subs/b.en.srt")]

        kept = _drop_embedded_duplicates(subtitles, lambda lang, path: True)

        assert len(kept) == 2


def test_the_failure_summary_counts_what_the_collection_left_out_in_its_total(
    monkeypatch,
):
    """Three of the five selected items were left out while collecting, and one of the two that ran
    failed: the summary is a share of five, not of two."""
    from types import SimpleNamespace

    from app.jobs_queue import JobFailed
    from subtitles import mass_operations

    monkeypatch.setattr(
        mass_operations,
        "jobs_queue",
        SimpleNamespace(
            update_job_progress=lambda **kwargs: None,
            update_job_name=lambda **kwargs: None,
        ),
    )
    monkeypatch.setattr(
        mass_operations,
        "_collect_subtitle_items",
        lambda items, action, options: (
            [{"type": "movie", "radarrId": 1}, {"type": "movie", "radarrId": 2}],
            3,
        ),
    )
    outcomes = iter([True, False])
    monkeypatch.setattr(
        mass_operations,
        "_process_subtitle_item",
        lambda item, action, options, job_id: next(outcomes),
    )
    monkeypatch.setattr(
        mass_operations, "_item_display_name", lambda item: f"movie {item['radarrId']}"
    )

    with pytest.raises(JobFailed) as raised:
        mass_operations.mass_batch_operation(
            [{"type": "movie", "radarrId": 1}], "sync", job_id=5
        )

    assert "Mass sync: 1 of 5 items failed (1 done, 3 skipped)" in str(raised.value)


def test_plugin_mass_batch_raises_job_failed_when_items_fail(monkeypatch):
    from types import SimpleNamespace

    from app.jobs_queue import JobFailed
    from provider_hub import contributions, host_ops
    from subtitles import mass_operations

    monkeypatch.setattr(
        mass_operations,
        "jobs_queue",
        SimpleNamespace(
            update_job_progress=lambda **kwargs: None,
            update_job_name=lambda **kwargs: None,
            raise_if_cancelled=lambda job_id: None,
        ),
    )
    monkeypatch.setattr(
        contributions,
        "get_plugin_contributions",
        lambda pid: {
            "subtitle_actions": [{"id": "repair", "op": "process", "label": "Repair"}]
        },
    )

    calls = []

    def fake_run(plugin_id, op, req_body, job_id=None):
        calls.append(req_body["target"]["id"])
        if req_body["target"]["id"] == 2:
            raise RuntimeError("worker refused")

    monkeypatch.setattr(host_ops, "run_queued_plugin_job", fake_run)

    with pytest.raises(JobFailed) as raised:
        mass_operations.mass_batch_operation(
            [
                {"type": "movie", "radarrId": 1},
                {"type": "movie", "radarrId": 2},
            ],
            "plugin_action",
            options={"plugin_id": "pp", "action_id": "repair", "language": "en"},
            job_id=9,
        )

    assert calls == [1, 2]
    assert "1 of 2 items failed (1 done, 0 skipped)" in str(raised.value)
    assert "movie:2: worker refused" in str(raised.value)
