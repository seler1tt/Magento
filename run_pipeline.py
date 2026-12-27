"""Весь путь компании одной командой: enrich -> record -> link.

    python run_pipeline.py [--company "ACME GmbH"] [--limit N]
                           [--stages enrich,record,link] [--from-stage record]
                           [--force] [--force-stage record]
                           [--retries N] [--stop-on-first]
                           [--workers N] [--dry-run]
                           [--output pipeline_report.json] [--env-file .env]

Этапы выполняют готовые инструменты (enrich_companies.py, capture_address_video.py, make_video_links.py),
каждый запускается с --company. Удался ли этап, определяется по базе, а не по коду возврата.
Состояние каждого этапа хранится в pipeline_state, поэтому повторный запуск продолжает с места остановки.
"""
import argparse
import json
import logging
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from dotenv import load_dotenv
from psycopg2.extras import Json

import enrich_companies
from pipeline import (
    BLOCKED,
    DONE,
    FAILED,
    PENDING,
    RUNNING,
    SKIPPED,
    STAGES,
    TERMINAL,
    Company,
    StageResult,
    address_complete,
    blocked_by_failed_predecessor,
    build_report,
    check_transition,
    plan_stages,
    reported_status,
    skip_reason,
    stage_output,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUTPUT = "pipeline_report.json"
# Паузы между повторами: 2 с, 4 с, 8 с, ...
RETRY_BACKOFF_S = 2

log = logging.getLogger("pipeline")


# --- База данных ------------------------------------------------------------

class Database:
    """Чтение компаний и запись состояния. Соединение psycopg2 у каждого потока своё."""

    CANDIDATES_SQL = """
        SELECT c.id, c.company_name, c.status,
               c.postcode, c.city, c.street, c.house_no,
               c.link_token, v.video_url
        FROM companies c
        LEFT JOIN videos v ON v.company_name = c.company_name
    """

    def __init__(self, read_only=False):
        self.conn = enrich_companies.connect()
        if read_only:
            self.conn.set_session(readonly=True)

    def close(self):
        self.conn.close()

    def _fetch(self, sql, params=()):
        with self.conn, self.conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def fetch_candidates(self, company=None, limit=None):
        sql, params = self.CANDIDATES_SQL, []
        if company:
            sql += " WHERE c.company_name = %s"
            params.append(company)
        sql += " ORDER BY c.id"
        if limit is not None:
            sql += " LIMIT %s"
            params.append(limit)
        return [Company(**row) for row in self._fetch(sql, params)]

    def fetch_company(self, company_id):
        return Company(**self._fetch(self.CANDIDATES_SQL + " WHERE c.id = %s", (company_id,))[0])

    def fetch_states(self):
        """{company_id: {stage: {"status", "error", "detail"}}}; без таблицы (dry-run до миграции) — пусто."""
        if self._fetch("SELECT to_regclass('pipeline_state') AS name")[0]["name"] is None:
            return {}
        states = {}
        for row in self._fetch("SELECT company_id, stage, status, error, detail FROM pipeline_state"):
            states.setdefault(row["company_id"], {})[row["stage"]] = {
                "status": row["status"], "error": row["error"], "detail": row["detail"],
            }
        return states

    def save_state(self, company_id, stage, status, error=None, detail=None):
        with self.conn, self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO pipeline_state (company_id, stage, status, started_at, finished_at, error, detail)
                VALUES (%s, %s, %s, CASE WHEN %s THEN NOW() END, CASE WHEN %s THEN NOW() END, %s, %s)
                ON CONFLICT (company_id, stage) DO UPDATE SET
                    status      = EXCLUDED.status,
                    started_at  = CASE WHEN EXCLUDED.finished_at IS NULL
                                       THEN EXCLUDED.started_at ELSE pipeline_state.started_at END,
                    finished_at = EXCLUDED.finished_at,
                    error       = EXCLUDED.error,
                    detail      = EXCLUDED.detail
                """,
                (company_id, stage, status, status == RUNNING, status in (DONE, SKIPPED, FAILED),
                 error, Json(detail) if detail else None),
            )

    def open_run(self, total):
        with self.conn, self.conn.cursor() as cur:
            cur.execute("INSERT INTO pipeline_runs (status, total) VALUES ('running', %s) RETURNING id", (total,))
            return cur.fetchone()["id"]

    def close_run(self, run_id, status, summary):
        with self.conn, self.conn.cursor() as cur:
            cur.execute(
                "UPDATE pipeline_runs SET status = %s, summary = %s, finished_at = NOW() WHERE id = %s",
                (status, Json(summary), run_id),
            )


# --- Адаптеры этапов ----------------------------------------------------------

class ToolAdapter:
    """run(company) -> StageResult: запускает инструмент и проверяет результат по перечитанной строке."""

    stage = None
    script = None

    def __init__(self, db, forced=False):
        self.db = db
        self.forced = forced

    def run(self, company):
        try:
            # sys.executable: инструмент работает в том же виртуальном окружении.
            subprocess.run([sys.executable, self.script, *self.arguments(company)], check=True, cwd=BASE_DIR)
            return self.verify(company, self.db.fetch_company(company.id))
        except subprocess.CalledProcessError as exc:
            return self.failure(f"{self.script} exited with code {exc.returncode}", self.db.fetch_company(company.id))
        except Exception as exc:  # noqa: BLE001 - сбой одной компании не останавливает пакет
            return StageResult(self.stage, FAILED, f"{type(exc).__name__}: {exc}", {"retryable": False})

    def arguments(self, company):
        return ["--company", company.company_name]

    def verify(self, before, after):
        raise NotImplementedError

    def failure(self, message, row):
        # Временный сбой — только сеть/API (status = 4), остальные коды при повторе не изменятся.
        return StageResult(self.stage, FAILED, message, {"retryable": row.status == enrich_companies.Status.ERROR})


class EnrichAdapter(ToolAdapter):
    stage = "enrich"
    script = "enrich_companies.py"

    def arguments(self, company):
        arguments = super().arguments(company)
        if self.forced and company.status == enrich_companies.Status.OK:
            # Без --status инструмент пропускает компании, у которых status уже 0.
            arguments += ["--status", str(int(enrich_companies.Status.OK))]
        return arguments

    def verify(self, before, after):
        if address_complete(after):
            return StageResult(self.stage, DONE, "address complete")
        if after.status == enrich_companies.Status.OK:
            # enrich_companies.py хранит адрес в postal_address и raw_json; отдельные колонки
            # заполняет capture_address_video.py на этапе record.
            return StageResult(self.stage, DONE, "Impressum address complete")
        if after.status == enrich_companies.Status.ERROR:
            return self.failure("transport/API error", after)
        return self.failure(f"status={after.status}", after)


class RecordAdapter(ToolAdapter):
    stage = "record"
    script = "capture_address_video.py"

    def verify(self, before, after):
        if not after.video_url:
            return self.failure(f"no video was uploaded, status={after.status}", after)
        if before.video_url:
            return StageResult(self.stage, SKIPPED, f"{self.script} skips companies with a video",
                               {"reason": "video_exists"})
        return StageResult(self.stage, DONE, "video uploaded")


class LinkAdapter(ToolAdapter):
    stage = "link"
    script = "make_video_links.py"

    def arguments(self, company):
        arguments = super().arguments(company) + ["--base-url", os.environ.get("VIDEO_BASE_URL", "")]
        return arguments + ["--force"] if self.forced else arguments

    def verify(self, before, after):
        if after.link_token:
            return StageResult(self.stage, DONE, "link created")
        return self.failure("link_token is not set", after)


def make_adapters(db, force=()):
    return {cls.stage: cls(db, forced=cls.stage in force) for cls in (EnrichAdapter, RecordAdapter, LinkAdapter)}


# --- Оркестратор ----------------------------------------------------------------

class Orchestrator:
    """connect() открывает базу (по одному соединению на поток), make_adapters(db) — адаптеры для неё."""

    def __init__(self, args, connect, make_adapters):
        self.args = args
        self.connect = connect
        self.make_adapters = make_adapters
        self.states = {}

    def run(self):
        db = self.connect()
        try:
            companies = db.fetch_candidates(self.args.company, self.args.limit)
            self.states = db.fetch_states()
            plans = {
                company.id: plan_stages(company, self.states.get(company.id, {}), self.args.stages, self.args.force)
                for company in companies
            }
            if self.args.dry_run:
                return self._dry_run(companies, plans)
            return self._run_batch(db, companies, plans)
        finally:
            db.close()

    def _dry_run(self, companies, plans):
        for company in companies:
            print(f"{company.company_name}: {' -> '.join(plans[company.id]) or 'nothing to do'}")
            states = self.states.setdefault(company.id, {})
            for stage, status, reason in self._initial_states(company, plans[company.id]):
                states[stage] = {"status": status, "error": None, "detail": {"reason": reason}}
        return self._write_report(build_report(None, "dry-run", companies, self.states, self._base_url()))

    def _run_batch(self, db, companies, plans):
        run_id = db.open_run(len(companies))
        status = "aborted"
        try:
            for company in companies:
                for stage, initial, reason in self._initial_states(company, plans[company.id]):
                    self._mark(db, company, stage, initial, detail={"reason": reason} if reason else None)
            if self._process(db, companies, plans):
                status = "completed"
        finally:
            # Выполняется и после Ctrl-C: прерванный запуск получает статус aborted и отчёт.
            companies = [db.fetch_company(company.id) for company in companies]
            report = build_report(run_id, status, companies, db.fetch_states(), self._base_url())
            db.close_run(run_id, status, report["summary"])
            self._write_report(report)
        return report

    def _initial_states(self, company, plan):
        """(этап, состояние, причина) для выбранных этапов, которые ещё не завершены."""
        states = self.states.get(company.id, {})
        for stage in self.args.stages:
            if stage in plan:
                yield stage, PENDING, None
            elif states.get(stage, {}).get("status") not in TERMINAL:
                yield stage, SKIPPED, skip_reason(stage, company)

    def _process(self, db, companies, plans):
        """False — запуск остановлен из-за --stop-on-first."""
        adapters = self.make_adapters(db)
        if self.args.workers == 1:
            return all(self._run_stages(db, adapters, company, plans[company.id]) for company in companies)

        # Параллельно идёт только enrich. record и link выполняет основной поток, по одной компании.
        worker = threading.local()
        worker_dbs = []

        def open_worker():
            worker.db = self.connect()
            worker_dbs.append(worker.db)
            worker.adapters = self.make_adapters(worker.db)

        def enrich(company):
            return self._run_stage(worker.db, worker.adapters["enrich"], company, plans[company.id])

        pool = ThreadPoolExecutor(max_workers=self.args.workers, initializer=open_worker)
        try:
            futures = {pool.submit(enrich, company): company for company in companies if "enrich" in plans[company.id]}
            for company in companies:
                if "enrich" not in plans[company.id]:
                    if not self._run_stages(db, adapters, company, plans[company.id]):
                        return False
            for future in as_completed(futures):
                company = futures[future]
                failed = {"enrich"} if future.result().status == FAILED else set()
                if failed and self.args.stop_on_first:
                    return False
                if not self._run_stages(db, adapters, db.fetch_company(company.id), plans[company.id][1:], failed):
                    return False
            return True
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
            for worker_db in worker_dbs:
                worker_db.close()

    def _run_stages(self, db, adapters, company, plan, failed=()):
        failed = set(failed)
        for stage in plan:
            if blocked_by_failed_predecessor(stage, company, failed):
                self._mark(db, company, stage, SKIPPED, detail={"reason": BLOCKED})
                continue
            result = self._run_stage(db, adapters[stage], company, plan)
            if result.status == FAILED:
                if self.args.stop_on_first:
                    return False
                failed.add(stage)
            company = db.fetch_company(company.id)
        return True

    def _run_stage(self, db, adapter, company, plan):
        stage = adapter.stage
        self._mark(db, company, stage, RUNNING)
        for attempt in range(self.args.retries + 1):
            result = adapter.run(company)
            if result.status != FAILED or not result.detail.get("retryable") or attempt == self.args.retries:
                break
            delay = RETRY_BACKOFF_S * 2 ** attempt
            log.info("%s / %s / retry in %d s: %s", company.company_name, stage, delay, result.message)
            time.sleep(delay)
        self._mark(db, company, stage, result.status, result.message, result.detail)
        if stage in self.args.force and result.status == DONE:
            self._replan_dependents(db, company, stage, plan)
        return result

    def _replan_dependents(self, db, company, stage, plan):
        """Результат --force-stage изменился: зависимые этапы снова попадут в план следующего запуска."""
        if stage_output(stage, db.fetch_company(company.id)) == stage_output(stage, company):
            return
        for dependent in STAGES[STAGES.index(stage) + 1:]:
            state = self.states.get(company.id, {}).get(dependent)
            if dependent not in plan and state and state["status"] in TERMINAL:
                self._mark(db, company, dependent, PENDING)

    def _mark(self, db, company, stage, status, message="", detail=None):
        states = self.states.setdefault(company.id, {})
        check_transition(states.get(stage, {}).get("status"), status)
        error = message if status == FAILED else None
        db.save_state(company.id, stage, status, error, detail)
        states[stage] = {"status": status, "error": error, "detail": detail}
        log.info("%s / %s / %s%s", company.company_name, stage, reported_status(states[stage]),
                 f": {message}" if message else "")

    def _base_url(self):
        return os.environ.get("VIDEO_BASE_URL", "").strip()

    def _write_report(self, report):
        with open(self.args.output, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        print(f"Run {report['run_id']}: {report['status']}, companies: {report['total']}")
        for stage, counts in report["summary"].items():
            print(f"  {stage:<7}" + "  ".join(f"{name}={count}" for name, count in counts.items()))
        print(f"Report: {self.args.output}")
        return report


# --- CLI --------------------------------------------------------------------------

def _stage_list(value):
    names = {name.strip() for name in value.split(",") if name.strip()}
    if not names or not names <= set(STAGES):
        raise argparse.ArgumentTypeError(f"expected a comma-separated list of {', '.join(STAGES)}")
    return tuple(stage for stage in STAGES if stage in names)


def _int_from(minimum):
    def parse(value):
        number = int(value)
        if number < minimum:
            raise argparse.ArgumentTypeError(f"must be at least {minimum}")
        return number
    parse.__name__ = "int"
    return parse


def _env(name, default):
    return os.environ.get(name, "").strip() or default


def parse_args(argv=None):
    # .env читается до того, как argparse возьмёт значения по умолчанию из окружения.
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--env-file", default=_env("PIPELINE_ENV_FILE", ".env"), help="path to .env file")
    pre_args, _ = pre_parser.parse_known_args(argv)
    load_dotenv(pre_args.env_file)

    parser = argparse.ArgumentParser(
        parents=[pre_parser], description="Drive every company through enrich -> record -> link."
    )
    parser.add_argument("--company", help="process only this company")
    parser.add_argument("--limit", type=_int_from(1), help="process at most N companies")
    parser.add_argument("--stages", type=_stage_list, default=_env("PIPELINE_STAGES", ",".join(STAGES)),
                        help="comma-separated stages to run")
    parser.add_argument("--from-stage", choices=STAGES, help="drop the stages before this one")
    parser.add_argument("--force", action="store_true", help="re-run every stage of every selected company")
    parser.add_argument("--force-stage", choices=STAGES, help="re-run only this stage")
    parser.add_argument("--retries", type=_int_from(0), default=_env("PIPELINE_RETRIES", "1"),
                        help="retries of a transient failure")
    parser.add_argument("--stop-on-first", action="store_true",
                        default=_env("PIPELINE_STOP_ON_FIRST", "").lower() in ("1", "true", "yes", "on"),
                        help="abort the run after the first failure")
    parser.add_argument("--workers", type=_int_from(1), default=_env("PIPELINE_WORKERS", "1"),
                        help="parallel workers of the enrich stage; record and link stay serial")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, change nothing in the database")
    parser.add_argument("--output", default=_env("PIPELINE_OUTPUT", DEFAULT_OUTPUT), help="report JSON file")
    args = parser.parse_args(argv)

    if args.from_stage:
        args.stages = tuple(s for s in args.stages if STAGES.index(s) >= STAGES.index(args.from_stage))
    # Дальше force — набор этапов, которые выполняются независимо от гейтов и состояния.
    forced = args.stages if args.force else ()
    args.force = tuple(s for s in args.stages if s in forced or s == args.force_stage)
    return args


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Кодировка консоли Windows вмещает не все названия компаний.
    sys.stdout.reconfigure(errors="replace")
    args = parse_args(argv)
    orchestrator = Orchestrator(
        args,
        connect=lambda: Database(read_only=args.dry_run),
        make_adapters=lambda db: make_adapters(db, args.force),
    )
    try:
        report = orchestrator.run()
    except KeyboardInterrupt:
        sys.exit(130)
    if report["status"] == "aborted":
        sys.exit(1)


if __name__ == "__main__":
    main()
