"""Модель пайплайна enrich -> record -> link: гейты, план этапов, переходы состояний и отчёт.

Только чистые функции: ни базы, ни подпроцессов. Их выполняет run_pipeline.py.
"""
from dataclasses import dataclass, field
from typing import Optional

from enrich_companies import Status

STAGES = ("enrich", "record", "link")

PENDING = "pending"
RUNNING = "running"
DONE = "done"
SKIPPED = "skipped"
FAILED = "failed"

# Завершённые этапы не выполняются снова (кроме --force). failed сюда не входит: его повторяет следующий запуск.
TERMINAL = (DONE, SKIPPED)

# Значения detail.reason у пропущенного этапа. В отчёте blocked показывается отдельно от skipped.
SATISFIED = "satisfied"
NO_WEBSITE = "no_website"
BLOCKED = "blocked"

ADDRESS_FIELDS = ("postcode", "city", "street", "house_no")

TRANSITIONS = {
    None: (PENDING, SKIPPED),
    PENDING: (PENDING, RUNNING, SKIPPED),
    # running -> pending/skipped: прошлый запуск прервали посреди этапа.
    RUNNING: (DONE, FAILED, SKIPPED, PENDING),
    FAILED: (PENDING, SKIPPED),
    # Только --force, --force-stage и перепланирование зависимых этапов.
    DONE: (PENDING,),
    SKIPPED: (PENDING,),
}


@dataclass(frozen=True)
class Company:
    """Строка companies вместе с video_url из videos (None — видео нет)."""

    id: int
    company_name: str
    status: Optional[int] = None
    postcode: Optional[str] = None
    city: Optional[str] = None
    street: Optional[str] = None
    house_no: Optional[str] = None
    link_token: Optional[str] = None
    video_url: Optional[str] = None


@dataclass
class StageResult:
    stage: str
    status: str  # 'done' | 'skipped' | 'failed'
    message: str = ""
    detail: dict = field(default_factory=dict)


def address_complete(company):
    return all(getattr(company, name) not in (None, "") for name in ADDRESS_FIELDS)


def is_due(stage, company):
    """Нужен ли этап. Зависит только от актуальной строки компании, pipeline_state не читается."""
    if stage == "enrich":
        return company.status != Status.OK or not address_complete(company)
    if stage == "record":
        return company.video_url is None
    if stage == "link":
        return company.video_url is not None and company.link_token is None
    raise ValueError(f"Unknown stage {stage!r}")


def plan_stages(company, states, stages=STAGES, force=()):
    """Упорядоченный список этапов, которые нужно выполнить для компании.

    states — строки pipeline_state этой компании: {stage: {"status": ...}}."""
    complete = company.video_url is not None and company.link_token is not None
    plan = []
    for stage in STAGES:
        if stage not in stages:
            continue
        if stage in force:
            plan.append(stage)
            continue
        if complete or states.get(stage, {}).get("status") in TERMINAL:
            continue
        if company.status == Status.NO_WEBSITE and stage != "link":
            continue
        # Видео появится в этом же запуске, поэтому link планируется вместе с record.
        after_record = stage == "link" and "record" in plan and company.link_token is None
        if is_due(stage, company) or after_record:
            plan.append(stage)
    return plan


def skip_reason(stage, company):
    """Почему незавершённый этап не попал в план."""
    if stage == "link" and company.link_token is None and company.video_url is None:
        return BLOCKED
    if stage != "link" and company.status == Status.NO_WEBSITE and is_due(stage, company):
        return NO_WEBSITE
    return SATISFIED


def blocked_by_failed_predecessor(stage, company, failed):
    """failed — этапы компании, упавшие в этом запуске; company — строка, перечитанная после них."""
    if any(previous in failed for previous in STAGES[: STAGES.index(stage)]):
        return True
    return stage == "link" and company.video_url is None


def check_transition(old, new):
    if new not in TRANSITIONS[old]:
        raise ValueError(f"Illegal stage transition {old} -> {new}")


def stage_output(stage, company):
    """Результат этапа в строке компании: по нему видно, изменил ли его принудительный запуск."""
    if stage == "enrich":
        return (company.status,) + tuple(getattr(company, name) for name in ADDRESS_FIELDS)
    return company.video_url if stage == "record" else company.link_token


def reported_status(state):
    if state is None:
        return PENDING
    if state["status"] == SKIPPED and (state["detail"] or {}).get("reason") == BLOCKED:
        return BLOCKED
    return state["status"]


def build_report(run_id, status, companies, states, base_url):
    """Содержимое pipeline_report.json; states — {company_id: {stage: строка pipeline_state}}."""
    summary = {stage: {DONE: 0, SKIPPED: 0, FAILED: 0, BLOCKED: 0} for stage in STAGES}
    rows = []
    for company in companies:
        company_states = states.get(company.id, {})
        row = {"company_name": company.company_name, "stages": {}}
        for stage in STAGES:
            value = reported_status(company_states.get(stage))
            row["stages"][stage] = value
            if value in summary[stage]:
                summary[stage][value] += 1
        if company.video_url:
            row["video_url"] = company.video_url
        if company.video_url and company.link_token and base_url:
            row["watch_url"] = f"{base_url.rstrip('/')}/watch?id={company.link_token}"
        errors = [state["error"] for state in company_states.values() if state["status"] == FAILED and state["error"]]
        if errors:
            row["error"] = errors[0]
        rows.append(row)
    return {"run_id": run_id, "status": status, "total": len(rows), "summary": summary, "companies": rows}
