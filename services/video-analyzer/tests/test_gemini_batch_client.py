"""The Gemini batch client: uploads, jobs, every job state, errors and cancellation (#291)."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from google import genai
from google.genai import errors, types

from tests.studio_analysis_support import GEMINI_KEY
from tests.studio_batch_support import FakeGemini, Reply, key_of
from video_analyzer.gemini.batch_client import (
    ENDED_STATES,
    BatchRequest,
    GeminiBatchCancelledError,
    GeminiBatchClient,
    GeminiBatchError,
    GeminiBatchLostError,
    SubmittedBatch,
    partition_requests,
)
from video_analyzer.gemini.request_config import build_generate_content_config

MODEL = "gemini-test"
CONFIG = build_generate_content_config(
    types,
    thinking_level="low",
    response_mime_type="application/json",
    response_schema=types.Schema(type=types.Type.OBJECT),
    temperature=0.1,
)
NEVER = threading.Event()


def _client(gemini: Any, **options: Any) -> GeminiBatchClient:
    defaults = {"poll_interval_sec": 0.001, "retry_base_sec": 0.001}
    return GeminiBatchClient(GEMINI_KEY, client=gemini, **(defaults | options))


def _echo(request: types.InlinedRequest, _: Path | None) -> Reply:
    return {"key": key_of(request)}


def _request(key: str, **content: Any) -> BatchRequest:
    return BatchRequest(key, f"Question {key}", CONFIG, **content)


def _status(code: int, message: str = "no") -> errors.APIError:
    return errors.APIError(code, {"error": {"message": message, "code": code}})


def _ignore(_: str) -> None:
    """Take no notice of the state of a job."""


# --------------------------------------------------------------------- a job


def test_requests_are_distributed_by_their_size() -> None:
    requests = [_request(str(i), image_jpeg=b"x" * size) for i, size in enumerate([40, 40, 200, 9])]

    parts = partition_requests(requests, max_bytes=110)

    # The prompt counts as well, and a single request that is too large is still sent.
    assert [[item.key for item in part] for part in parts] == [["0", "1"], ["2"], ["3"]]
    assert partition_requests([]) == []
    assert requests[0].size_bytes == 40 + len("Question 0")


def test_videos_and_images_become_one_job_with_their_keys(tmp_path: Path) -> None:
    gemini = FakeGemini(_echo)
    client = _client(gemini)
    requests = [
        _request("video-1", video=tmp_path / "a.mp4", fps=4.0),
        _request("video-2", video=tmp_path / "b.mp4"),
        _request("image-1", image_jpeg=b"jpeg"),
    ]
    states: list[str] = []

    batch = client.submit(MODEL, requests, NEVER)
    answers = client.wait(batch, NEVER, states.append)

    (job,) = gemini.jobs.values()
    assert (job.model, batch.name) == (MODEL, "batches/0")
    assert set(batch.uploaded_file_names) == set(gemini.uploads)
    first, second, image = (request.contents for request in job.requests)
    assert first[0].video_metadata == types.VideoMetadata(fps=4.0)
    assert (second[0].video_metadata, second[1]) == (None, "Question video-2")
    assert (image[0].inline_data.data, image[0].inline_data.mime_type) == (b"jpeg", "image/jpeg")
    assert all(request.config == CONFIG for request in job.requests)
    assert [json.loads(answer.response.text)["key"] for answer in answers] == [
        "video-1",
        "video-2",
        "image-1",
    ]
    assert states == ["JOB_STATE_SUCCEEDED"]
    assert gemini.deleted == [], "the caller still has to remember the answers"


def test_the_sdk_sends_everything_that_a_request_needs(tmp_path: Path) -> None:
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"name": "batches/7"})

    http = httpx.Client(transport=httpx.MockTransport(handle))
    sdk = genai.Client(api_key=GEMINI_KEY, http_options=types.HttpOptions(httpx_client=http))
    fake = FakeGemini(_echo)
    gemini: Any = type("Gemini", (), {"batches": sdk.batches, "files": fake.files})

    batch = _client(gemini).submit(
        MODEL, [_request("chunk-1", video=tmp_path / "a.mp4", fps=4.0)], NEVER
    )

    assert batch.name == "batches/7"
    (request,) = sent
    assert request.url.path.endswith(f"{MODEL}:batchGenerateContent")
    ((item,),) = [json.loads(request.content)["batch"]["inputConfig"]["requests"]["requests"]]
    video, question = item["request"]["contents"][0]["parts"]
    assert video["videoMetadata"] == {"fps": 4.0}
    assert video["fileData"]["file_uri"] == "https://example.test/files/0"
    assert question == {"text": "Question chunk-1"}
    assert item["metadata"] == {"key": "chunk-1"}
    config = item["request"]["generationConfig"]
    assert config["thinkingConfig"] == {"thinking_level": "LOW"}
    assert config["responseMimeType"] == "application/json"
    assert config["responseSchema"] == {"type": "OBJECT"}


@pytest.mark.parametrize("state", list(types.JobState))
def test_every_job_state_is_known(state: types.JobState) -> None:
    gemini = FakeGemini(_echo)
    gemini.end_state = state
    client, cancelled = _client(gemini), threading.Event()
    batch = client.submit(MODEL, [_request("a")], NEVER)
    states: list[str] = []

    def note(name: str) -> None:
        states.append(name)
        if len(states) == 3:
            cancelled.set()

    if state.name in ENDED_STATES:
        (answer,) = client.wait(batch, cancelled, note)
        assert answer.response is not None, "whatever was answered is paid for"
        assert states == [state.name]
    else:
        with pytest.raises(GeminiBatchCancelledError):
            client.wait(batch, cancelled, note)
        assert states == [state.name] * 3


def test_answers_that_are_missing_or_failed_are_explained() -> None:
    def answer(request: types.InlinedRequest, _: Path | None) -> Reply:
        replies: dict[str, Reply] = {
            "good": {"ok": True},
            "refused": types.JobError(code=3, message=f"Bad video for {GEMINI_KEY}"),
        }
        return replies.get(key_of(request))

    gemini = FakeGemini(answer)
    gemini.end_state = types.JobState.JOB_STATE_PARTIALLY_SUCCEEDED
    client = _client(gemini)
    batch = client.submit(MODEL, [_request(key) for key in ("lost", "good", "refused")], NEVER)

    lost, good, refused = client.wait(batch, NEVER, _ignore)

    assert (good.key, good.error) == ("good", None)
    assert (lost.key, lost.response) == ("lost", None)
    assert "JOB_STATE_PARTIALLY_SUCCEEDED without an answer" in str(lost.error)
    assert "Bad video for" in str(refused.error)
    assert GEMINI_KEY not in str(refused.error)


def test_answers_without_metadata_are_told_apart_by_their_position() -> None:
    gemini = FakeGemini(_echo)
    client = _client(gemini)
    client.submit(MODEL, [_request("a"), _request("b")], NEVER)
    get = gemini.batches.get

    def without_metadata(*, name: str) -> types.BatchJob:
        job = get(name=name)
        for item in job.dest.inlined_responses:
            item.metadata = None
        return job

    gemini.batches.get = without_metadata

    first, second = client.wait(SubmittedBatch("batches/0", ("a", "b")), NEVER, _ignore)

    assert (json.loads(first.response.text), json.loads(second.response.text)) == (
        {"key": "a"},
        {"key": "b"},
    )


def test_the_reason_of_a_failed_job_is_told() -> None:
    gemini = FakeGemini(_echo)
    client = _client(gemini)
    batch = client.submit(MODEL, [_request("a")], NEVER)
    gemini.batches.get = lambda name: types.BatchJob(
        name=name,
        state=types.JobState.JOB_STATE_FAILED,
        error=types.JobError(message=f"Quota of {GEMINI_KEY}"),
    )

    (answer,) = client.wait(batch, NEVER, _ignore)

    assert answer.error == (
        "The batch job ended as JOB_STATE_FAILED without an answer: Quota of [REDACTED]"
    )


# --------------------------------------------------------------------- errors


def test_a_lost_connection_does_not_end_the_waiting(caplog: pytest.LogCaptureFixture) -> None:
    gemini = FakeGemini(_echo)
    client = _client(gemini)
    batch = client.submit(MODEL, [_request("a")], NEVER)
    gemini.poll_errors = [
        httpx.ConnectError(f"no route for {GEMINI_KEY}"),
        _status(503),
        _status(429),
        *(ValueError("strange") for _ in range(4)),
    ]

    with caplog.at_level(logging.DEBUG):
        (answer,) = client.wait(batch, NEVER, _ignore)

    assert answer.response is not None
    assert "no route for [REDACTED]" in caplog.text
    assert GEMINI_KEY not in caplog.text


@pytest.mark.parametrize(
    ("failures", "expected"),
    [
        ([_status(404)], GeminiBatchLostError),
        ([_status(403, f"bad key {GEMINI_KEY}")], GeminiBatchError),
        ([ValueError("strange")] * 5, GeminiBatchError),
    ],
)
def test_a_hopeless_error_ends_the_waiting(
    failures: list[Exception], expected: type[Exception]
) -> None:
    gemini = FakeGemini(_echo)
    client = _client(gemini)
    batch = client.submit(MODEL, [_request("a")], NEVER)
    gemini.poll_errors = list(failures)

    with pytest.raises(expected) as caught:
        client.wait(batch, NEVER, _ignore)

    assert type(caught.value) is expected
    assert GEMINI_KEY not in str(caught.value)
    assert caught.value.__context__ is None, "a traceback would show the original error"


def test_a_job_is_only_created_again_if_google_has_refused_it(tmp_path: Path) -> None:
    gemini = FakeGemini(_echo)
    client = _client(gemini)
    gemini.create_errors = [_status(429), _status(503)]
    assert client.submit(MODEL, [_request("a")], NEVER).name == "batches/0"

    requests = [_request("b", video=tmp_path / "b.mp4")]
    for error in (httpx.ReadTimeout("slow"), _status(504), _status(400)):
        gemini.create_errors = [error]
        with pytest.raises(GeminiBatchError, match="batches.create failed"):
            client.submit(MODEL, requests, NEVER)

    assert list(gemini.jobs) == ["batches/0"]
    assert gemini.open_uploads == set(), "nobody needs the videos of a job that does not exist"


def test_an_upload_is_repeated_and_reported() -> None:
    gemini = FakeGemini(_echo)
    client = _client(gemini)
    upload, failures = gemini.files.upload, [_status(500), httpx.ReadTimeout("slow")]

    def flaky(*, file: str) -> types.File:
        if failures:
            raise failures.pop()
        return upload(file=file)

    gemini.files.upload = flaky
    batch = client.submit(MODEL, [_request("a", video=Path("a.mp4"))], NEVER)
    assert batch.uploaded_file_names == ("files/0",)

    gemini.files.get = lambda name: types.File(name=name, state=types.FileState.FAILED)
    requests = [_request("b", video=Path("b.mp4"))]
    with pytest.raises(GeminiBatchError, match="cannot use the uploaded video"):
        client.submit(MODEL, requests, NEVER)
    assert gemini.deleted == ["files/1"]


def test_an_upload_that_is_never_ready_is_given_up() -> None:
    gemini = FakeGemini(_echo)
    gemini.files.get = lambda name: types.File(name=name, state=types.FileState.PROCESSING)

    client, requests = _client(gemini, timeout_sec=0.01), [_request("a", video=Path("a.mp4"))]
    with pytest.raises(GeminiBatchError, match="PROCESSING"):
        client.submit(MODEL, requests, NEVER)


# --------------------------------------------------------------------- cancellation


def test_the_waiting_ends_at_once() -> None:
    gemini = FakeGemini(_echo)
    gemini.held = {"a"}
    client, cancelled = _client(gemini, poll_interval_sec=60.0), threading.Event()
    batch = client.submit(MODEL, [_request("a")], NEVER)
    threading.Timer(0.05, cancelled.set).start()

    started = time.monotonic()
    with pytest.raises(GeminiBatchCancelledError):
        client.wait(batch, cancelled, _ignore)

    assert time.monotonic() - started < 5.0
    assert gemini.cancelled == [], "only the caller knows whether the job is still needed"


def test_a_cancelled_submission_leaves_nothing_behind() -> None:
    gemini = FakeGemini(_echo)
    client, cancelled = _client(gemini), threading.Event()
    upload = gemini.files.upload

    def cancel_afterwards(*, file: str) -> types.File:
        cancelled.set()
        return upload(file=file)

    gemini.files.upload = cancel_afterwards

    requests = [_request("a", video=Path("a.mp4"))]
    with pytest.raises(GeminiBatchCancelledError):
        client.submit(MODEL, requests, cancelled)

    assert gemini.jobs == {}
    assert gemini.open_uploads == set()


PRECONDITION_FAILED = _status(400, "FAILED_PRECONDITION: the job is not running")


@pytest.mark.parametrize(
    ("error", "state", "is_over"),
    [
        (None, "JOB_STATE_RUNNING", True),
        (_status(404, "not found"), "JOB_STATE_RUNNING", True),
        (PRECONDITION_FAILED, "JOB_STATE_SUCCEEDED", True),
        (PRECONDITION_FAILED, "JOB_STATE_CANCELLED", True),
        (PRECONDITION_FAILED, "JOB_STATE_RUNNING", False),
        (_status(403, "no access"), "JOB_STATE_RUNNING", False),
        (TimeoutError("timed out"), "JOB_STATE_SUCCEEDED", False),
        (_status(429, "slow down"), "JOB_STATE_RUNNING", False),
        (_status(503, "overloaded"), "JOB_STATE_RUNNING", False),
        (ValueError("a surprise"), "JOB_STATE_RUNNING", False),
    ],
)
def test_a_job_counts_as_cancelled_only_if_it_certainly_does_not_go_on(
    error: Exception | None, state: str, is_over: bool
) -> None:
    gemini = FakeGemini(_echo)
    gemini.cancel_errors = [error] if error is not None else []
    gemini.batches.get = lambda *, name: types.BatchJob(name=name, state=types.JobState(state))

    assert _client(gemini).cancel("batches/0") is is_over


@pytest.mark.parametrize(
    ("error", "is_over"), [(_status(404, "not found"), True), (TimeoutError("timed out"), False)]
)
def test_a_job_that_cannot_be_looked_at_may_still_be_running(
    error: Exception, is_over: bool
) -> None:
    gemini = FakeGemini(_echo)
    gemini.cancel_errors = [PRECONDITION_FAILED]

    def fail(*, name: str) -> types.BatchJob:
        raise error

    gemini.batches.get = fail

    assert _client(gemini).cancel("batches/0") is is_over


def test_cleaning_up_never_fails(caplog: pytest.LogCaptureFixture) -> None:
    gemini = FakeGemini(_echo)

    def fail(*, name: str) -> None:
        raise _status(500, f"{name} {GEMINI_KEY}")

    gemini.batches.cancel = gemini.files.delete = fail
    client = _client(gemini)

    with caplog.at_level(logging.DEBUG):
        client.cancel("batches/0")
        client.delete_files(["files/0", "files/1"])

    assert "batches/0 could not be cancelled" in caplog.text
    assert "files/1 is still there" in caplog.text
    assert GEMINI_KEY not in caplog.text


def test_a_job_needs_an_api_key() -> None:
    assert GeminiBatchClient(" ").unavailable_reason is not None
    assert GeminiBatchClient("key").unavailable_reason is None
    assert _client(FakeGemini(_echo)).unavailable_reason is None
