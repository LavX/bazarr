# coding=utf-8
"""The published API reference must say when a route answers with a job.

Scan disk on a series or movie now queues a job and answers 202 with its id,
but the Swagger spec still promised a bare 204, and GET system/jobs was
documented as 204 while it returns the job list with a 200. A client built
from the spec had no way to learn that there was a job id to follow.

The spec here comes from the API's own swagger.json endpoint, the same
document the API docs page renders.
"""

import pytest
from flask import Flask


@pytest.fixture(scope="module")
def spec():
    from api import api_bp

    app = Flask(__name__)
    app.register_blueprint(api_bp)
    response = app.test_client().get("/api/swagger.json")
    assert response.status_code == 200
    return response.get_json()


def _schema_ref(response):
    return response["schema"]["$ref"].rsplit("/", 1)[-1]


def test_series_and_movie_actions_document_the_scan_job(spec):
    for path in ("/series", "/movies"):
        responses = spec["paths"][path]["patch"]["responses"]
        # Queued actions expose their job; synchronous actions still answer 204.
        assert {"202", "204"} <= set(responses), path
        model = spec["definitions"][_schema_ref(responses["202"])]
        # An identical job already queued answers with a null id.
        assert model["properties"]["job_id"]["type"] == "integer"
        assert model["properties"]["job_id"]["x-nullable"] is True


def _model(spec, path, method, code):
    response = spec["paths"][path][method]["responses"][code]
    return spec["definitions"][_schema_ref(response)]


@pytest.mark.parametrize(
    "path,method",
    [
        ("/series", "patch"),
        ("/movies", "patch"),
        ("/discover/search", "post"),
        ("/discover/download", "post"),
        ("/system/health", "post"),
        ("/providers/episodes/search", "post"),
        ("/providers/movies/search", "post"),
        # The sports routes are declared with a leading slash of their own.
        ("//sports/events/{event_id}/search", "post"),
        ("/system/media-server-instances/{instance_id}/retry-pending", "post"),
    ],
)
def test_a_route_that_queues_a_job_documents_the_job_and_its_session(
    spec, path, method
):
    # Job ids restart with the backend, so a client names a job by its id and
    # the backend run that owns it. The 202 says both.
    properties = _model(spec, path, method, "202")["properties"]
    assert properties["job_id"]["type"] == "integer"
    assert properties["session"]["type"] == "string"


def test_the_peaks_route_documents_the_session_of_the_job_it_started(spec):
    # The body already carries jobSession; the model a client reads must name it.
    properties = _model(spec, "/editor/peaks", "get", "202")["properties"]
    assert properties["jobId"]["type"] == "integer"
    assert properties["jobSession"]["type"] == "string"


def test_retrying_pending_refreshes_documents_how_many_were_waiting(spec):
    path = "/system/media-server-instances/{instance_id}/retry-pending"
    assert (
        _model(spec, path, "post", "202")["properties"]["queued"]["type"] == "integer"
    )


def test_listing_jobs_documents_the_list_it_returns(spec):
    responses = spec["paths"]["/system/jobs"]["get"]["responses"]
    assert "204" not in responses
    envelope = spec["definitions"][_schema_ref(responses["200"])]
    jobs = envelope["properties"]["data"]
    assert jobs["type"] == "array"
    job = spec["definitions"][jobs["items"]["$ref"].rsplit("/", 1)[-1]]
    assert {"job_id", "status"} <= set(job["properties"])
    assert job["properties"]["last_run_time"]["type"] == "string"
    assert job["properties"]["last_run_time"]["format"] == "date-time"


def test_the_jobs_list_documents_the_fields_a_new_job_sends_as_null(spec):
    # A job that has not failed has no error, one that offers nothing has no
    # action, and only a retry has retry_of. The list sends all three as null.
    from flask_restx import marshal

    from api.system.jobs import SystemJobs
    from app.jobs_queue import Job

    sent = marshal(
        [vars(Job(job_id=1, job_name="Example", module="m", func="f"))],
        SystemJobs.get_response_model,
    )[0]
    assert (
        sent["error"],
        sent["action"],
        sent["severity"],
        sent["retry_of"],
        sent["duration"],
    ) == (
        None,
        None,
        None,
        None,
        None,
    )

    responses = spec["paths"]["/system/jobs"]["get"]["responses"]
    envelope = spec["definitions"][_schema_ref(responses["200"])]
    job = spec["definitions"][
        envelope["properties"]["data"]["items"]["$ref"].rsplit("/", 1)[-1]
    ]
    for name in ("error", "action", "severity", "retry_of", "duration"):
        assert job["properties"][name]["x-nullable"] is True, name
    assert job["properties"]["error"]["type"] == "object"
    assert job["properties"]["action"]["type"] == "object"
    assert job["properties"]["severity"]["type"] == "string"
    assert job["properties"]["retry_of"]["type"] == "integer"
    assert job["properties"]["duration"]["type"] == "integer"


def test_job_severity_rejects_and_clears_on_cancellation(monkeypatch):
    import importlib
    from types import SimpleNamespace

    from app import jobs_queue as jq
    from app.jobs_queue import Job, JobCancelled, JobsQueue

    monkeypatch.setattr(JobsQueue, "_flush_progress_loop", lambda self: None)
    monkeypatch.setattr(jq, "_job_event", lambda *a, **kw: None)
    monkeypatch.setattr(jq, "_release_database_session", lambda: None)

    queue = JobsQueue()
    running = Job(
        job_id=42,
        job_name="Scan",
        module="fake_mod",
        func="cancel_me",
        args=[],
        kwargs={},
    )

    def cancel_me(job_id):
        assert queue.set_job_severity(job_id, "warning") is True
        assert running.severity == "warning"
        running.cancelled = True
        assert queue.set_job_severity(job_id, "error") is False
        assert running.severity == "warning"
        raise JobCancelled("stopped", job_id=job_id)

    real_import = importlib.import_module
    monkeypatch.setattr(
        importlib,
        "import_module",
        lambda name, *a, **kw: (
            SimpleNamespace(cancel_me=cancel_me)
            if name == "fake_mod"
            else real_import(name, *a, **kw)
        ),
    )
    queue.jobs_running_queue.append(running)
    assert queue._run_job(running) is False
    assert running.status == "cancelled"
    assert running.stopped is True
    assert running.severity is None


def test_the_jobs_list_documents_who_started_the_job(spec):
    # 'user' for a job an authenticated request enqueued, 'scheduled' for one
    # the scheduler's task pool ran, null when nothing knows.
    from flask_restx import marshal

    from api.system.jobs import SystemJobs
    from app import activity
    from app.jobs_queue import Job

    with activity.user_action():
        users = marshal(
            [vars(Job(job_id=1, job_name="Example", module="m", func="f"))],
            SystemJobs.get_response_model,
        )[0]
    with activity.scheduler_run("example_task"):
        scheduled = marshal(
            [vars(Job(job_id=2, job_name="Example", module="m", func="f"))],
            SystemJobs.get_response_model,
        )[0]
    bare = marshal(
        [vars(Job(job_id=3, job_name="Example", module="m", func="f"))],
        SystemJobs.get_response_model,
    )[0]
    assert (users["origin"], scheduled["origin"], bare["origin"]) == (
        "user",
        "scheduled",
        None,
    )

    responses = spec["paths"]["/system/jobs"]["get"]["responses"]
    envelope = spec["definitions"][_schema_ref(responses["200"])]
    job = spec["definitions"][
        envelope["properties"]["data"]["items"]["$ref"].rsplit("/", 1)[-1]
    ]
    assert job["properties"]["origin"]["type"] == "string"
    assert job["properties"]["origin"]["x-nullable"] is True


def test_episode_download_documents_the_job_to_follow(spec):
    responses = spec["paths"]["/episodes/subtitles"]["patch"]["responses"]
    assert "202" in responses
    assert "204" not in responses
    model = spec["definitions"][_schema_ref(responses["202"])]
    assert model["properties"]["job_id"]["type"] == "integer"


@pytest.mark.parametrize(
    "path,method", [("/providers/episodes", "post"), ("/subtitles", "patch")]
)
def test_manual_actions_document_the_job_to_follow(spec, path, method):
    responses = spec["paths"][path][method]["responses"]
    assert "202" in responses
    model = spec["definitions"][_schema_ref(responses["202"])]
    assert model["properties"]["job_id"]["type"] == "integer"
    if path == "/subtitles":
        assert (
            "204" in responses
        )  # Movie and sports sync/translation keep their existing response.


def test_exclude_documents_the_replacement_search_to_follow(spec):
    responses = spec["paths"]["/episodes/blacklist"]["post"]["responses"]
    assert "200" in responses
    model = spec["definitions"][_schema_ref(responses["200"])]
    assert model["properties"]["job_id"]["type"] == "integer"
    assert model["properties"]["job_id"]["x-nullable"] is True


def test_the_subtitles_answer_is_its_own_model_not_the_one_series_and_movies_use(spec):
    # Models are registered by name and the last one wins, so a shared name made
    # series and movies advertise a path they never send.
    names = {
        route: spec["paths"][route]["patch"]["responses"]["202"]["schema"][
            "$ref"
        ].rsplit("/", 1)[-1]
        for route in ("/series", "/movies", "/subtitles")
    }
    assert names["/subtitles"] != names["/series"]
    for route in ("/series", "/movies"):
        properties = spec["definitions"][names[route]]["properties"]
        assert "path" not in properties, route
        assert {"job_id", "session"} <= set(properties), route


def test_the_subtitles_answer_says_which_answers_carry_a_session_and_a_path(spec):
    model = spec["definitions"][
        spec["paths"]["/subtitles"]["patch"]["responses"]["202"]["schema"][
            "$ref"
        ].rsplit("/", 1)[-1]
    ]
    properties = model["properties"]
    assert {"job_id", "session", "path"} <= set(properties)
    # Sync and subtitle mods answer with the job id alone, so neither of the
    # others can be required.
    assert model.get("required", []) == []
    assert "sync" in properties["session"]["description"].lower()
