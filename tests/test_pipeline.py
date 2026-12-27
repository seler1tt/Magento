"""Модель этапов pipeline.py: гейты, план, блокировка, переходы состояний и отчёт."""
import pytest

import pipeline
from pipeline import Company

VIDEO = "http://localhost:8000/media/ACME_GmbH.webm"


def make_company(**fields):
    """Компания с полным адресом, без видео и без ссылки."""
    values = {
        "id": 1,
        "company_name": "ACME GmbH",
        "status": 0,
        "postcode": "10115",
        "city": "Berlin",
        "street": "Main Street",
        "house_no": "12",
        "link_token": None,
        "video_url": None,
    }
    values.update(fields)
    return Company(**values)


def state(status, reason=None):
    return {"status": status, "error": None, "detail": {"reason": reason} if reason else None}


# --- Гейты ------------------------------------------------------------------

def test_enrich_is_not_due_for_ok_status_and_complete_address():
    assert pipeline.is_due("enrich", make_company()) is False


@pytest.mark.parametrize("field", ["postcode", "city", "street", "house_no"])
@pytest.mark.parametrize("value", [None, ""])
def test_enrich_is_due_when_any_address_field_is_empty(field, value):
    assert pipeline.is_due("enrich", make_company(**{field: value})) is True


@pytest.mark.parametrize("status", [None, 1, 2, 3, 4, 5])
def test_enrich_is_due_when_status_is_not_ok(status):
    assert pipeline.is_due("enrich", make_company(status=status)) is True


def test_record_is_due_only_without_a_video():
    assert pipeline.is_due("record", make_company()) is True
    assert pipeline.is_due("record", make_company(video_url=VIDEO)) is False


@pytest.mark.parametrize(
    "video_url, link_token, due",
    [(None, None, False), (VIDEO, None, True), (VIDEO, "t", False), (None, "t", False)],
)
def test_link_is_due_only_with_a_video_and_without_a_token(video_url, link_token, due):
    assert pipeline.is_due("link", make_company(video_url=video_url, link_token=link_token)) is due


def test_unknown_stage_is_rejected():
    with pytest.raises(ValueError):
        pipeline.is_due("publish", make_company())


# --- План -------------------------------------------------------------------

def test_incomplete_address_plans_enrich_before_record_and_link():
    assert pipeline.plan_stages(make_company(status=None, city=None), {}) == ["enrich", "record", "link"]


def test_complete_address_without_video_plans_only_record_and_link():
    assert pipeline.plan_stages(make_company(), {}) == ["record", "link"]


def test_video_without_token_plans_only_link():
    assert pipeline.plan_stages(make_company(video_url=VIDEO), {}) == ["link"]


def test_company_with_video_and_token_is_skipped_entirely_even_if_enrich_is_due():
    assert pipeline.plan_stages(make_company(status=4, video_url=VIDEO, link_token="t"), {}) == []


@pytest.mark.parametrize("finished", ["done", "skipped"])
def test_finished_stage_is_dropped_from_the_plan(finished):
    company = make_company(status=4)
    assert pipeline.plan_stages(company, {"enrich": state(finished)}) == ["record", "link"]


@pytest.mark.parametrize("unfinished", ["pending", "running", "failed"])
def test_unfinished_stage_is_planned_again(unfinished):
    company = make_company(status=4)
    assert pipeline.plan_stages(company, {"enrich": state(unfinished)}) == ["enrich", "record", "link"]


def test_blocked_stages_are_terminal_like_any_skipped_stage():
    states = {"enrich": state("failed"), "record": state("skipped", "blocked"), "link": state("skipped", "blocked")}
    assert pipeline.plan_stages(make_company(status=4), states) == ["enrich"]


def test_company_without_a_website_is_neither_enriched_nor_recorded():
    assert pipeline.plan_stages(make_company(status=5, city=None), {}) == []


def test_only_selected_stages_are_planned():
    company = make_company(status=None, city=None)
    assert pipeline.plan_stages(company, {}, stages=("record", "link")) == ["record", "link"]


def test_forced_stages_are_planned_regardless_of_gate_and_state():
    company = make_company(video_url=VIDEO, link_token="t")
    states = {stage: state("done") for stage in pipeline.STAGES}
    assert pipeline.plan_stages(company, states, force=pipeline.STAGES) == ["enrich", "record", "link"]
    assert pipeline.plan_stages(company, states, force=("record",)) == ["record"]


# --- Причина пропуска и блокировка --------------------------------------------

def test_skip_reason_distinguishes_satisfied_no_website_and_blocked():
    assert pipeline.skip_reason("enrich", make_company()) == "satisfied"
    assert pipeline.skip_reason("record", make_company(video_url=VIDEO)) == "satisfied"
    no_website = make_company(status=5, city=None)
    assert pipeline.skip_reason("enrich", no_website) == "no_website"
    assert pipeline.skip_reason("record", no_website) == "no_website"
    assert pipeline.skip_reason("link", no_website) == "blocked"


def test_every_stage_after_a_failed_one_is_blocked():
    company = make_company(video_url=VIDEO)
    assert pipeline.blocked_by_failed_predecessor("record", company, {"enrich"}) is True
    assert pipeline.blocked_by_failed_predecessor("link", company, {"enrich"}) is True
    assert pipeline.blocked_by_failed_predecessor("enrich", company, set()) is False
    assert pipeline.blocked_by_failed_predecessor("link", company, set()) is False


def test_link_is_blocked_while_there_is_no_video():
    assert pipeline.blocked_by_failed_predecessor("link", make_company(), set()) is True


# --- Переходы состояний -------------------------------------------------------

@pytest.mark.parametrize(
    "old, new",
    [
        (None, "pending"), ("pending", "running"), ("running", "done"), ("running", "failed"),
        ("running", "skipped"), ("pending", "skipped"), ("failed", "pending"),
        ("running", "pending"),  # запуск прервали посреди этапа
        ("done", "pending"), ("skipped", "pending"),  # --force
    ],
)
def test_allowed_transitions(old, new):
    pipeline.check_transition(old, new)


@pytest.mark.parametrize(
    "old, new",
    [("pending", "done"), ("pending", "failed"), ("done", "running"), ("done", "failed"),
     ("skipped", "running"), ("failed", "done")],
)
def test_forbidden_transitions(old, new):
    with pytest.raises(ValueError):
        pipeline.check_transition(old, new)


# --- Отчёт --------------------------------------------------------------------

def test_report_separates_blocked_from_skipped_and_failed():
    ok = make_company(video_url=VIDEO, link_token="abc")
    broken = make_company(id=2, company_name="Broken GmbH", status=4)
    states = {
        1: {"enrich": state("skipped", "satisfied"), "record": state("done"), "link": state("done")},
        2: {
            "enrich": {"status": "failed", "error": "transport/API error", "detail": {"retryable": True}},
            "record": state("skipped", "blocked"),
            "link": state("skipped", "blocked"),
        },
    }
    assert pipeline.build_report(7, "completed", [ok, broken], states, "http://localhost:8000/") == {
        "run_id": 7,
        "status": "completed",
        "total": 2,
        "summary": {
            "enrich": {"done": 0, "skipped": 1, "failed": 1, "blocked": 0},
            "record": {"done": 1, "skipped": 0, "failed": 0, "blocked": 1},
            "link": {"done": 1, "skipped": 0, "failed": 0, "blocked": 1},
        },
        "companies": [
            {
                "company_name": "ACME GmbH",
                "stages": {"enrich": "skipped", "record": "done", "link": "done"},
                "video_url": VIDEO,
                "watch_url": "http://localhost:8000/watch?id=abc",
            },
            {
                "company_name": "Broken GmbH",
                "stages": {"enrich": "failed", "record": "blocked", "link": "blocked"},
                "error": "transport/API error",
            },
        ],
    }


def test_stage_without_a_state_row_is_reported_as_pending():
    report = pipeline.build_report(1, "completed", [make_company()], {}, "")
    assert report["companies"][0]["stages"] == {"enrich": "pending", "record": "pending", "link": "pending"}
    assert report["summary"]["record"] == {"done": 0, "skipped": 0, "failed": 0, "blocked": 0}
