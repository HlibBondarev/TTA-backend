"""``studio-analyze`` and ``studio-reattribute`` CLI commands without any model (#279)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.protocol_support import lineup_id
from tests.studio_analysis_support import GEMINI_KEY, period_map, presence, protocol_of
from tests.studio_support import make_clip, source_file
from tests.studio_workspace import FakeStudio, VisionGate
from video_analyzer import cli_studio, cli_studio_analysis
from video_analyzer.cli import main as cli_main
from video_analyzer.studio import job_manager
from video_analyzer.studio.draft_models import StudioAnalysisDraft
from video_analyzer.studio.project_models import StudioProjectPatchRequest

BENCH_SEVEN = [presence(lineup_id(1, number), 0.0, 600.0) for number in range(1, 7)]


@pytest.fixture
def studio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeStudio:
    """The projects folder of the commands, which run in the parent folder of it."""
    studio = FakeStudio(tmp_path / "projects")
    monkeypatch.setattr(
        cli_studio_analysis,
        "build_analysis_manager",
        lambda _settings, _ffmpeg, analyses: studio.build_manager(analyses),
    )
    monkeypatch.setattr(cli_studio, "_POLL_INTERVAL_SEC", 0.002)
    (tmp_path / "test.env").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return studio


@pytest.fixture
def project_id(studio: FakeStudio) -> UUID:
    return studio.add_project()


def _run(command: str, project_id: UUID, *args: str) -> int:
    options = ["--projects-dir", "projects", "--env-file", "test.env"]
    return cli_main([command, "--project-id", str(project_id), *options, *args])


def _analyze(project_id: UUID, *args: str) -> int:
    return _run("studio-analyze", project_id, *args)


def _reattribute(project_id: UUID, *args: str) -> int:
    return _run("studio-reattribute", project_id, *args)


def _write_json(path: str, document: Any) -> str:
    Path(path).write_text(json.dumps(document), encoding="utf-8")
    return path


def _players(draft: StudioAnalysisDraft) -> dict[str, UUID | None]:
    return {event.team_side: event.match_lineup_id for event in draft.events}


# --------------------------------------------------------------------- studio-analyze


def test_analyze_saves_and_summarizes_the_draft(
    studio: FakeStudio, project_id: UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    exit_code = _analyze(project_id, "--json-out", "out/draft.json")

    assert exit_code == 0
    lines = capsys.readouterr().out.splitlines()
    draft = studio.analyses.draft(project_id)
    stages = lines[: lines.index("[100%] completed")]
    # Which of the stages before are printed depends on how fast they pass.
    assert all(re.fullmatch(r"\[ *\d+%\] [a-z][a-z0-9_]*", line) for line in stages)
    start = lines.index(f"projectId: {project_id}")
    assert lines[start + 1 : start + 7] == [
        f"draftId: {draft.draft_id} (revision 1)",
        "Events: 2 (home 1, guest 1), 0 to review",
        "Players: 2 found, 0 open",
        "Protocol events: 0 seen in the video, 0 with an estimated time, 0 outside the video",
        "Dropped, not in the protocol: goals 0, other events 0, goal stoppages 0",
        "Off-camera substitutions: none",
    ]
    warnings = draft.diagnostics.warnings
    assert lines[start + 7 : -1] == [f"Warnings: {len(warnings)}", *(f"  {w}" for w in warnings)]
    assert lines[-1].startswith("Gemini usage: ")
    saved = StudioAnalysisDraft.model_validate_json(Path("out/draft.json").read_bytes())
    assert saved == draft


def test_analyze_options_reach_the_analysis(studio: FakeStudio, project_id: UUID) -> None:
    options = ["--skip-pass2", "--home-cap-color=blue", "--period1-home-defended-side=left"]

    assert _analyze(project_id, *options) == 0

    draft = studio.analyses.draft(project_id)
    assert (draft.cap_colors.home_cap_color, draft.cap_colors.source) == ("blue", "hint")
    assert studio.resolver.calls == []


def test_the_summary_names_what_needs_attention(
    studio: FakeStudio, project_id: UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    goal = protocol_of([(1, "7:10", "white", 7, "Г")])
    patch = StudioProjectPatchRequest(protocol=goal, presences=BENCH_SEVEN)
    studio.store.patch(project_id, patch)

    assert _analyze(project_id) == 0

    output = capsys.readouterr().out
    assert "Off-camera substitutions: 1\n  " in output
    assert "1 with an estimated time" in output


def test_an_interrupted_analysis_is_started_again(studio: FakeStudio, project_id: UUID) -> None:
    other = studio.add_project()
    for crashed in (project_id, other):
        studio.store.update(crashed, lambda project: project.with_analysis(status="processing"))

    assert _analyze(project_id) == 0

    assert studio.store.get(project_id).analysis_state.status == "completed"
    # The server may still work on other projects.
    assert studio.store.get(other).analysis_state.status == "processing"


def test_a_failed_analysis_exits_with_1(
    studio: FakeStudio, project_id: UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    studio.vision.error = RuntimeError(f"rejected {GEMINI_KEY}")

    assert _analyze(project_id, "--json-out", "draft.json") == 1

    captured = capsys.readouterr()
    assert "rejected [REDACTED]" in captured.err
    assert GEMINI_KEY not in captured.err + captured.out
    assert not Path("draft.json").exists()


@pytest.mark.parametrize("cancel_wait_sec", [10.0, 0.0])
def test_ctrl_c_cancels_the_analysis(
    studio: FakeStudio,
    project_id: UUID,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cancel_wait_sec: float,
) -> None:
    gate = VisionGate(studio)
    sleep = cli_studio.time.sleep
    monkeypatch.setattr(job_manager, "_CANCEL_WAIT_SEC", cancel_wait_sec)

    def press_ctrl_c(_: float) -> None:
        gate.wait_until_reached()
        monkeypatch.setattr(cli_studio.time, "sleep", sleep)
        gate.open_when_cancelled()
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_studio.time, "sleep", press_ctrl_c)

    exit_code = _analyze(project_id)

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "analysis cancelled" in captured.err
    assert "Cancelling..." in captured.out
    assert studio.store.get(project_id).analysis_state.status == "cancelled"


def test_analyze_needs_a_stitched_project_and_a_key(
    studio: FakeStudio, project_id: UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    unstitched = studio.add_project()
    studio.store.update(unstitched, lambda project: project.with_stitch(segment_map=None))

    assert _analyze(uuid4()) == 2
    assert "was not found" in capsys.readouterr().err
    assert _analyze(unstitched) == 2
    assert "stitch its clips first" in capsys.readouterr().err
    studio.vision.missing = "GEMINI_API_KEY is not configured."
    assert _analyze(project_id) == 2
    assert "GEMINI_API_KEY" in capsys.readouterr().err


@pytest.mark.parametrize("command", [_analyze, _reattribute])
def test_the_json_file_never_overwrites_the_footage_or_the_project(
    studio: FakeStudio, command: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    clip = source_file(Path("clips").resolve(), "1.mov")
    # The review video was made of this one; the clips have changed since then.
    replaced = source_file(clip.parent, "p1-0.mov")
    timeline = period_map((1, 600.0), folder=str(clip.parent))
    project_id = studio.add_project(timeline, clips=[make_clip(clip)])
    footage = [path.read_bytes() for path in (clip, replaced)]
    folder = studio.store.project_dir(project_id)
    before = sorted(folder.rglob("*"))

    destinations = [clip, replaced, "test.env", "clips", folder / "new" / "draft.json"]
    for destination in destinations:
        assert command(project_id, "--json-out", str(destination)) == 2
        assert "--json-out" in capsys.readouterr().err

    assert [path.read_bytes() for path in (clip, replaced)] == footage
    assert sorted(folder.rglob("*")) == before
    assert not studio.vision.prompts


# --------------------------------------------------------------------- studio-reattribute


@pytest.mark.parametrize("is_wrapped", [False, True])
def test_presences_from_a_file_are_saved_and_used(
    studio: FakeStudio, project_id: UUID, is_wrapped: bool
) -> None:
    before = studio.analyze(project_id)
    presences = [item.model_dump(mode="json", by_alias=True) for item in BENCH_SEVEN]
    document = {"notes": "a saved project", "presences": presences} if is_wrapped else presences
    path = _write_json("presences.json", document)

    exit_code = _reattribute(project_id, "--presences-json", path, "--json-out", "draft.json")

    assert exit_code == 0
    assert _players(before)["home"] == lineup_id(1, 7)
    draft = StudioAnalysisDraft.model_validate_json(Path("draft.json").read_bytes())
    assert draft == studio.analyses.draft(project_id)
    assert (draft.revision, _players(draft)["home"]) == (2, None)
    assert studio.store.get(project_id).presences == BENCH_SEVEN


def test_unresolved_crops_are_read_again_on_request(
    studio: FakeStudio, project_id: UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    studio.store.patch(project_id, StudioProjectPatchRequest(presences=BENCH_SEVEN))
    studio.analyze(project_id)
    studio.resolver.caps["white"] = 4
    calls = len(studio.resolver.calls)

    assert _reattribute(project_id) == 0
    assert "Players: 1 found, 1 open" in capsys.readouterr().out
    assert len(studio.resolver.calls) == calls
    assert _reattribute(project_id, "--rescan-unresolved-crops") == 0

    assert "Players: 2 found, 0 open" in capsys.readouterr().out
    assert _players(studio.analyses.draft(project_id))["home"] == lineup_id(1, 4)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{", "is not a JSON file"),
        ("[1]", "--presences-json is not usable: 0: "),
        ('{"events": []}', "--presences-json is not usable: presences: "),
        ('[{"id": "x"}]', "--presences-json is not usable: 0.id: "),
    ],
)
def test_unusable_presences_change_nothing(
    studio: FakeStudio,
    project_id: UUID,
    capsys: pytest.CaptureFixture[str],
    content: str,
    message: str,
) -> None:
    draft = studio.analyze(project_id)
    Path("presences.json").write_text(content, encoding="utf-8")

    assert _reattribute(project_id, "--presences-json", "presences.json") == 2

    assert message in capsys.readouterr().err
    assert studio.analyses.draft(project_id) == draft


def test_reattribute_needs_a_draft_and_readable_files(
    studio: FakeStudio, project_id: UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _reattribute(uuid4()) == 2
    assert "was not found" in capsys.readouterr().err
    assert _reattribute(project_id) == 2
    assert "has no draft yet" in capsys.readouterr().err
    assert _reattribute(project_id, "--presences-json", "missing.json") == 2
    assert "missing.json" in capsys.readouterr().err
    path = _write_json("presences.json", [])
    assert _reattribute(project_id, "--presences-json", path, "--json-out", path) == 2
    assert "must not overwrite an input file" in capsys.readouterr().err
    assert Path(path).read_text(encoding="utf-8") == "[]"


def test_an_unwritable_json_file_is_reported_after_the_update(
    studio: FakeStudio,
    project_id: UUID,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio.analyze(project_id)

    def refuse(*_: Any, **__: Any) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "write_text", refuse)

    assert _reattribute(project_id, "--json-out", "draft.json") == 2

    captured = capsys.readouterr()
    assert "cannot write the draft JSON" in captured.err
    assert "(revision 2)" in captured.out
