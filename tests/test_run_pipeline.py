"""Оркестратор run_pipeline.py: возобновление, изоляция сбоев, повторы, адаптеры и CLI.

База и инструменты заменены: FakeDatabase хранит строки в памяти, FakeAdapter возвращает заготовленные
результаты по тому же контракту run(company) -> StageResult.
"""
import copy
import dataclasses
import json
import subprocess
import sys
import threading

import pytest

import run_pipeline
from pipeline import Company, StageResult

ADDRESS = {"postcode": "10115", "city": "Berlin", "street": "Main Street", "house_no": "12"}


def raw_company(company_id, name):
    """Только что импортированная компания: без адреса, видео и ссылки."""
    return Company(id=company_id, company_name=name)


def ready_company(company_id, name, **fields):
    """Компания с полным адресом, без видео и ссылки."""
    return Company(id=company_id, company_name=name, status=0, **{**ADDRESS, **fields})


class FakeDatabase:
    def __init__(self, *companies):
        self.companies = {company.id: company for company in companies}
        self.states = {}
        self.runs = {}
        self.history = []

    def update(self, company_id, **fields):
        self.companies[company_id] = dataclasses.replace(self.companies[company_id], **fields)

    def fetch_candidates(self, company=None, limit=None):
        rows = [row for _, row in sorted(self.companies.items()) if company in (None, row.company_name)]
        return rows[:limit]

    def fetch_company(self, company_id):
        return self.companies[company_id]

    def fetch_states(self):
        return copy.deepcopy(self.states)

    def save_state(self, company_id, stage, status, error=None, detail=None):
        self.states.setdefault(company_id, {})[stage] = {"status": status, "error": error, "detail": detail}
        self.history.append((company_id, stage, status))

    def open_run(self, total):
        run_id = len(self.runs) + 1
        self.runs[run_id] = {"status": "running", "total": total, "summary": None}
        return run_id

    def close_run(self, run_id, status, summary):
        self.runs[run_id].update(status=status, summary=summary)

    def close(self):
        pass

    def statuses(self, company_id):
        return {stage: row["status"] for stage, row in self.states[company_id].items()}


class ReadOnlyDatabase(FakeDatabase):
    def _refuse(self, *args, **kwargs):
        raise AssertionError("dry-run must not write to the database")

    save_state = open_run = close_run = _refuse


class FakeAdapter:
    """По умолчанию этап удаётся и меняет базу так же, как настоящий инструмент."""

    EFFECTS = {
        "enrich": lambda company: {"status": 0, **ADDRESS},
        "record": lambda company: {"video_url": "http://localhost:8000/media/%d.webm" % company.id},
        "link": lambda company: {"link_token": "token-%d" % company.id},
    }

    def __init__(self, stage, db, calls, outcomes):
        self.stage, self.db, self.calls, self.outcomes = stage, db, calls, outcomes

    def run(self, company):
        self.calls.append((company.company_name, self.stage))
        outcome = self.outcomes.get((company.company_name, self.stage))
        if callable(outcome):
            outcome = outcome(company)
        if isinstance(outcome, list):
            outcome = outcome.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome is not None:
            return outcome
        self.db.update(company.id, **self.EFFECTS[self.stage](company))
        return StageResult(self.stage, "done")


def failed(stage, message="broken", retryable=False):
    return StageResult(stage, "failed", message, {"retryable": retryable})


@pytest.fixture
def launch(tmp_path, monkeypatch):
    """Запускает оркестратор на фейках; возвращает (отчёт, вызовы адаптеров)."""
    monkeypatch.setenv("VIDEO_BASE_URL", "http://localhost:8000")
    sleeps = []
    monkeypatch.setattr(run_pipeline.time, "sleep", sleeps.append)

    def _launch(db, *argv, outcomes=None, connect=None):
        calls = []
        output = tmp_path / "pipeline_report.json"
        args = run_pipeline.parse_args(["--env-file", str(tmp_path / "none.env"), "--output", str(output), *argv])

        def make_adapters(worker_db):
            return {
                stage: FakeAdapter(stage, worker_db, calls, outcomes or {}) for stage in ("enrich", "record", "link")
            }

        launch.calls = calls
        run_pipeline.Orchestrator(args, connect or (lambda: db), make_adapters).run()
        return json.loads(output.read_text(encoding="utf-8")), calls

    launch = _launch
    launch.sleeps = sleeps
    launch.output = tmp_path / "pipeline_report.json"
    return launch


# --- Порядок и идемпотентность ------------------------------------------------

def test_raw_company_goes_through_all_stages_to_a_watch_link(launch):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    report, calls = launch(db)
    assert calls == [("ACME GmbH", "enrich"), ("ACME GmbH", "record"), ("ACME GmbH", "link")]
    assert report["status"] == "completed"
    assert report["companies"] == [{
        "company_name": "ACME GmbH",
        "stages": {"enrich": "done", "record": "done", "link": "done"},
        "video_url": "http://localhost:8000/media/1.webm",
        "watch_url": "http://localhost:8000/watch?id=token-1",
    }]


def test_each_stage_passes_through_pending_and_running(launch):
    db = FakeDatabase(ready_company(1, "ACME GmbH", video_url="v"))
    launch(db)
    assert [status for _, stage, status in db.history if stage == "link"] == ["pending", "running", "done"]


def test_complete_address_skips_enrich(launch):
    db = FakeDatabase(ready_company(1, "ACME GmbH"))
    report, calls = launch(db)
    assert calls == [("ACME GmbH", "record"), ("ACME GmbH", "link")]
    assert report["companies"][0]["stages"]["enrich"] == "skipped"


def test_company_with_video_and_link_is_skipped_entirely(launch):
    db = FakeDatabase(ready_company(1, "ACME GmbH", video_url="v", link_token="t"))
    report, calls = launch(db)
    assert calls == []
    assert report["companies"][0]["stages"] == {"enrich": "skipped", "record": "skipped", "link": "skipped"}


def test_rerun_executes_nothing_and_keeps_states(launch):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    launch(db)
    before = copy.deepcopy(db.states)
    _, calls = launch(db)
    assert calls == []
    assert db.states == before


def test_interrupted_batch_resumes_with_unfinished_stages_only(launch):
    db = FakeDatabase(raw_company(1, "First"), raw_company(2, "Second"))
    with pytest.raises(KeyboardInterrupt):
        launch(db, outcomes={("Second", "record"): KeyboardInterrupt()})
    assert db.runs[1]["status"] == "aborted"
    assert db.states[2]["record"]["status"] == "running"

    report, calls = launch(db)
    assert calls == [("Second", "record"), ("Second", "link")]
    assert report["status"] == "completed"


def test_stage_finished_by_the_tool_before_a_crash_is_not_repeated(launch):
    db = FakeDatabase(ready_company(1, "ACME GmbH", video_url="v"))
    db.save_state(1, "record", "running")
    _, calls = launch(db)
    assert calls == [("ACME GmbH", "link")]
    assert db.states[1]["record"]["status"] == "skipped"


# --- Сбои ----------------------------------------------------------------------

def test_failed_company_does_not_stop_the_batch_and_blocks_its_next_stages(launch):
    db = FakeDatabase(raw_company(1, "Broken GmbH"), raw_company(2, "ACME GmbH"))
    report, calls = launch(db, outcomes={("Broken GmbH", "enrich"): failed("enrich", "status=1")})
    assert calls == [("Broken GmbH", "enrich"), ("ACME GmbH", "enrich"), ("ACME GmbH", "record"), ("ACME GmbH", "link")]
    assert report["companies"][0] == {
        "company_name": "Broken GmbH",
        "stages": {"enrich": "failed", "record": "blocked", "link": "blocked"},
        "error": "status=1",
    }
    assert report["summary"]["record"] == {"done": 1, "skipped": 0, "failed": 0, "blocked": 1}
    assert db.states[1]["record"] == {"status": "skipped", "error": None, "detail": {"reason": "blocked"}}


def test_link_is_not_attempted_after_a_failed_record(launch):
    db = FakeDatabase(ready_company(1, "ACME GmbH"))
    report, calls = launch(db, outcomes={("ACME GmbH", "record"): failed("record")})
    assert calls == [("ACME GmbH", "record")]
    assert report["companies"][0]["stages"]["link"] == "blocked"


def test_next_run_retries_the_failed_stage_but_not_the_blocked_ones(launch):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    launch(db, outcomes={("ACME GmbH", "enrich"): failed("enrich")})
    report, calls = launch(db)
    assert calls == [("ACME GmbH", "enrich")]
    assert report["companies"][0]["stages"] == {"enrich": "done", "record": "blocked", "link": "blocked"}


def test_stop_on_first_aborts_the_run_after_a_failure(launch):
    db = FakeDatabase(raw_company(1, "Broken GmbH"), raw_company(2, "ACME GmbH"))
    report, calls = launch(db, "--stop-on-first", outcomes={("Broken GmbH", "enrich"): failed("enrich")})
    assert calls == [("Broken GmbH", "enrich")]
    assert report["status"] == db.runs[1]["status"] == "aborted"


def test_transient_failure_is_retried_with_growing_backoff(launch):
    db = FakeDatabase(ready_company(1, "ACME GmbH"))
    transient = failed("record", retryable=True)
    report, calls = launch(db, "--retries", "2", outcomes={("ACME GmbH", "record"): [transient, transient, None]})
    assert calls == [("ACME GmbH", "record")] * 3 + [("ACME GmbH", "link")]
    assert launch.sleeps == [2, 4]
    assert report["companies"][0]["stages"]["record"] == "done"


def test_one_retry_by_default(launch):
    db = FakeDatabase(ready_company(1, "ACME GmbH"))
    _, calls = launch(db, outcomes={("ACME GmbH", "record"): failed("record", retryable=True)})
    assert calls == [("ACME GmbH", "record")] * 2


def test_permanent_failure_is_not_retried(launch):
    db = FakeDatabase(ready_company(1, "ACME GmbH"))
    _, calls = launch(db, "--retries", "5", outcomes={("ACME GmbH", "record"): failed("record")})
    assert calls == [("ACME GmbH", "record")]
    assert launch.sleeps == []


# --- Отбор и принудительный запуск ----------------------------------------------

def test_company_and_limit_restrict_the_batch(launch):
    companies = [raw_company(1, "First"), raw_company(2, "Second"), raw_company(3, "Third")]
    report, _ = launch(FakeDatabase(*companies), "--company", "Second")
    assert [row["company_name"] for row in report["companies"]] == ["Second"]
    report, _ = launch(FakeDatabase(*companies), "--limit", "2")
    assert [row["company_name"] for row in report["companies"]] == ["First", "Second"]
    assert report["total"] == 2


@pytest.mark.parametrize("argv", [("--from-stage", "record"), ("--stages", "record,link")])
def test_dropped_enrich_is_neither_run_nor_recorded_as_skipped(launch, argv):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    _, calls = launch(db, *argv)
    assert calls == [("ACME GmbH", "record"), ("ACME GmbH", "link")]
    assert "enrich" not in db.states[1]


def test_force_reruns_every_stage_including_blocked_ones(launch):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    launch(db, outcomes={("ACME GmbH", "enrich"): failed("enrich")})
    _, calls = launch(db, "--force")
    assert [stage for _, stage in calls] == ["enrich", "record", "link"]
    assert db.statuses(1) == {"enrich": "done", "record": "done", "link": "done"}


def test_force_stage_reruns_only_the_named_stage(launch):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    launch(db)
    _, calls = launch(db, "--force-stage", "enrich")
    assert calls == [("ACME GmbH", "enrich")]
    # Адрес не изменился: зависимые этапы остаются завершёнными.
    assert db.statuses(1) == {"enrich": "done", "record": "done", "link": "done"}


def test_dependent_stages_are_replanned_when_forced_output_changed(launch):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    launch(db, outcomes={("ACME GmbH", "enrich"): failed("enrich")})
    launch(db, "--force-stage", "enrich")
    assert db.statuses(1) == {"enrich": "done", "record": "pending", "link": "pending"}
    _, calls = launch(db)
    assert calls == [("ACME GmbH", "record"), ("ACME GmbH", "link")]


# --- dry-run, отчёт, параллельность -----------------------------------------------

def test_dry_run_prints_the_plan_without_writes_or_adapters(launch, capsys):
    db = ReadOnlyDatabase(raw_company(1, "Raw GmbH"), ready_company(2, "Done GmbH", video_url="v", link_token="t"))
    report, calls = launch(db, "--dry-run")
    assert calls == []
    printed = capsys.readouterr().out
    assert "Raw GmbH: enrich -> record -> link" in printed
    assert "Done GmbH: nothing to do" in printed
    assert report["run_id"] is None and report["status"] == "dry-run"
    assert report["companies"][0]["stages"] == {"enrich": "pending", "record": "pending", "link": "pending"}
    assert report["companies"][1]["stages"] == {"enrich": "skipped", "record": "skipped", "link": "skipped"}


def test_run_row_stores_the_same_summary_as_the_report(launch):
    db = FakeDatabase(raw_company(1, "ACME GmbH"), ready_company(2, "Other"))
    report, _ = launch(db)
    assert db.runs == {1: {"status": "completed", "total": 2, "summary": report["summary"]}}


def test_company_without_a_website_is_skipped_with_a_note(launch):
    db = FakeDatabase(Company(id=1, company_name="Offline GmbH", status=5))
    report, calls = launch(db)
    assert calls == []
    assert db.states[1]["enrich"]["detail"] == {"reason": "no_website"}
    assert report["companies"][0]["stages"] == {"enrich": "skipped", "record": "skipped", "link": "blocked"}


def test_workers_run_enrich_in_parallel_and_record_serially(launch):
    db = FakeDatabase(*(raw_company(n, "C%d" % n) for n in range(1, 4)))
    together = threading.Barrier(3)
    recording = threading.Lock()

    def enrich(company):
        together.wait(timeout=10)  # пройдёт, только если все три enrich идут одновременно

    def record(company):
        assert recording.acquire(blocking=False), "two record stages at the same time"
        assert threading.current_thread() is threading.main_thread()
        recording.release()

    outcomes = {("C%d" % n, "enrich"): enrich for n in range(1, 4)}
    outcomes.update({("C%d" % n, "record"): record for n in range(1, 4)})
    connections = []
    report, _ = launch(db, "--workers", "3", outcomes=outcomes, connect=lambda: connections.append(1) or db)
    assert report["summary"]["link"]["done"] == 3
    assert len(connections) == 4  # основной поток и по одному соединению на воркер


def test_record_does_not_wait_for_enrich_of_another_company(launch):
    db = FakeDatabase(raw_company(1, "Slow"), raw_company(2, "Fast"))
    fast_recorded = threading.Event()

    def slow_enrich(company):
        assert fast_recorded.wait(timeout=10), "record of Fast waited for enrich of Slow"

    outcomes = {("Slow", "enrich"): slow_enrich, ("Fast", "record"): lambda company: fast_recorded.set()}
    report, _ = launch(db, "--workers", "2", outcomes=outcomes)
    assert report["summary"]["link"]["done"] == 2


def test_parallel_enrich_failure_blocks_only_its_company(launch):
    db = FakeDatabase(raw_company(1, "Broken GmbH"), raw_company(2, "ACME GmbH"))
    report, _ = launch(db, "--workers", "2", outcomes={("Broken GmbH", "enrich"): failed("enrich")})
    assert [row["stages"] for row in report["companies"]] == [
        {"enrich": "failed", "record": "blocked", "link": "blocked"},
        {"enrich": "done", "record": "done", "link": "done"},
    ]


# --- Адаптеры: инструмент запускается, результат проверяется по базе ----------------

@pytest.fixture
def tool(monkeypatch):
    """Подменяет subprocess.run: запоминает команду и меняет базу, как это сделал бы инструмент."""
    def _install(db, exit_code=0, **changes):
        commands = []

        def fake_run(command, check=False, **kwargs):
            commands.append(command)
            if changes:
                db.update(1, **changes)
            if check and exit_code:
                raise subprocess.CalledProcessError(exit_code, command)

        monkeypatch.setattr(run_pipeline.subprocess, "run", fake_run)
        return commands

    return _install


def test_enrich_calls_the_tool_in_the_same_environment(tool):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    commands = tool(db, status=0, **ADDRESS)
    result = run_pipeline.EnrichAdapter(db).run(db.fetch_company(1))
    assert commands == [[sys.executable, "enrich_companies.py", "--company", "ACME GmbH"]]
    assert result.status == "done"


def test_enrich_is_done_when_impressum_is_ok_but_address_columns_are_empty(tool):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    commands = tool(db, status=0)
    assert run_pipeline.EnrichAdapter(db).run(db.fetch_company(1)).status == "done"
    assert commands == [[sys.executable, "enrich_companies.py", "--company", "ACME GmbH"]]


def test_enrich_is_done_when_the_address_is_complete_whatever_the_status(tool):
    db = FakeDatabase(ready_company(1, "ACME GmbH"))
    tool(db, status=4)
    assert run_pipeline.EnrichAdapter(db).run(db.fetch_company(1)).status == "done"


@pytest.mark.parametrize("status, retryable", [(4, True), (1, False), (2, False), (3, False), (5, False)])
def test_only_status_error_is_retryable(tool, status, retryable):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    tool(db, status=status)
    result = run_pipeline.EnrichAdapter(db).run(db.fetch_company(1))
    assert (result.status, result.detail) == ("failed", {"retryable": retryable})


@pytest.mark.parametrize("adapter", ["EnrichAdapter", "RecordAdapter", "LinkAdapter"])
def test_exit_code_zero_without_a_database_change_is_a_failure(tool, adapter):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    tool(db)
    assert getattr(run_pipeline, adapter)(db).run(db.fetch_company(1)).status == "failed"


@pytest.mark.parametrize("adapter", ["EnrichAdapter", "RecordAdapter", "LinkAdapter"])
def test_crashed_tool_is_an_ordinary_failure(tool, adapter):
    db = FakeDatabase(raw_company(1, "ACME GmbH"))
    tool(db, exit_code=3)
    result = getattr(run_pipeline, adapter)(db).run(db.fetch_company(1))
    assert result.status == "failed"
    assert "code 3" in result.message


def test_record_is_done_when_the_video_row_appeared(tool):
    db = FakeDatabase(ready_company(1, "ACME GmbH"))
    commands = tool(db, video_url="http://localhost:8000/media/1.webm")
    assert run_pipeline.RecordAdapter(db).run(db.fetch_company(1)).status == "done"
    assert commands == [[sys.executable, "capture_address_video.py", "--company", "ACME GmbH"]]


def test_forced_record_reports_that_the_tool_skips_an_existing_video(tool):
    db = FakeDatabase(ready_company(1, "ACME GmbH", video_url="v"))
    tool(db)
    result = run_pipeline.RecordAdapter(db, forced=True).run(db.fetch_company(1))
    assert result.status == "skipped"


def test_link_passes_the_base_url(tool, monkeypatch):
    monkeypatch.setenv("VIDEO_BASE_URL", "http://example.test")
    db = FakeDatabase(ready_company(1, "ACME GmbH", video_url="v"))
    commands = tool(db, link_token="t")
    assert run_pipeline.LinkAdapter(db).run(db.fetch_company(1)).status == "done"
    assert commands == [[
        sys.executable, "make_video_links.py", "--company", "ACME GmbH", "--base-url", "http://example.test",
    ]]


def test_forced_tools_get_their_own_flags_for_finished_companies(tool):
    db = FakeDatabase(ready_company(1, "ACME GmbH", video_url="v", link_token="t"))
    commands = tool(db)
    run_pipeline.EnrichAdapter(db, forced=True).run(db.fetch_company(1))
    run_pipeline.LinkAdapter(db, forced=True).run(db.fetch_company(1))
    assert commands[0][-2:] == ["--status", "0"]
    assert commands[1][-1] == "--force"


# --- CLI -----------------------------------------------------------------------------

def test_env_file_is_loaded_before_defaults_are_read(tmp_path, monkeypatch):
    # setenv + delenv: monkeypatch вернёт прежнее окружение после load_dotenv.
    for name in ("PIPELINE_WORKERS", "PIPELINE_RETRIES", "PIPELINE_STAGES"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    env_file = tmp_path / "custom.env"
    env_file.write_text("PIPELINE_WORKERS=4\nPIPELINE_RETRIES=3\nPIPELINE_STAGES=enrich\n", encoding="utf-8")
    args = run_pipeline.parse_args(["--env-file", str(env_file), "--retries", "0"])
    assert (args.workers, args.retries, args.stages) == (4, 0, ("enrich",))


def test_defaults_match_the_documentation(tmp_path, monkeypatch):
    for name in ("WORKERS", "RETRIES", "STAGES", "STOP_ON_FIRST", "OUTPUT"):
        monkeypatch.delenv("PIPELINE_" + name, raising=False)
    args = run_pipeline.parse_args(["--env-file", str(tmp_path / "none.env")])
    assert (args.workers, args.retries, args.output) == (1, 1, "pipeline_report.json")
    assert args.stages == ("enrich", "record", "link")
    assert not (args.force or args.stop_on_first or args.dry_run)


@pytest.mark.parametrize("argv", [["--stages", "enrich,publish"], ["--workers", "0"], ["--retries", "-1"]])
def test_invalid_arguments_are_rejected(tmp_path, argv):
    with pytest.raises(SystemExit):
        run_pipeline.parse_args(["--env-file", str(tmp_path / "none.env"), *argv])
