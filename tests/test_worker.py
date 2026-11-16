"""The Toft worker: which slot is due, one run around the unchanged job, and no slot run twice."""
from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import psycopg
import pytest
from fastapi.testclient import TestClient

from api import migrate, worker
from api.ledgers import CsvLedgers, PostgresLedgers
from api.main import from_env
from tests.conftest import ContractClient


def utc(day: int, hour: int, minute: int = 0) -> datetime:
    # 2026-02-10 is a Tuesday. In the past: paper_runs refuses a slot that finished before it began.
    return datetime(2026, 2, day, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize("now, due, nxt", [
    (utc(9, 0), utc(6, 7), utc(10, 7)),             # Monday: last Friday's slot, next is Tuesday
    (utc(10, 6, 59), utc(6, 7), utc(10, 7)),        # Tuesday before 07:00
    (utc(10, 7), utc(10, 7), utc(13, 7)),           # exactly on the slot
    (utc(11, 12), utc(10, 7), utc(13, 7)),          # Wednesday
    (utc(13, 23, 59), utc(13, 7), utc(17, 7)),      # Friday night: next is Tuesday
    (utc(15, 7), utc(13, 7), utc(17, 7)),           # Sunday
])
def test_slots(now: datetime, due: datetime, nxt: datetime):
    assert worker.due_slot(now) == due
    assert worker.next_slot(now) == nxt


@pytest.fixture
def pg(pg_url: str) -> PostgresLedgers:
    migrate.up(pg_url)
    return PostgresLedgers(pg_url)


def fake_job(ledger_dir: Path, exit_code: int = 0) -> list[str]:
    """Stands in for `python -m model.paper weekly`: notes how many 1X2 rows the export gave it, then leaves
    the full fixture ledgers in model/paper, as the real job leaves its rewritten CSVs."""
    script = (
        "import pathlib, shutil, sys\n"
        "paper = pathlib.Path('model/paper')\n"
        "old = paper / 'ledger_1x2.csv'            # absent while the database's ledger is empty\n"
        "pathlib.Path('seen').write_text(str(len(old.read_text().splitlines()) - 1 if old.exists() else 0))\n"
        f"for f in pathlib.Path({str(ledger_dir)!r}).glob('ledger_*.csv'):\n"
        "    shutil.copy(f, paper / f.name)\n"
        f"sys.exit({exit_code})\n"
    )
    return [sys.executable, "-c", script]


def seed_unsettled(pg: PostgresLedgers, ledger_dir: Path, keep: int) -> None:
    """The first `keep` 1X2 fixtures, none settled yet."""
    df = CsvLedgers(ledger_dir).read("1x2").head(keep)
    df = df.assign(result=np.nan, close_h=np.nan, close_d=np.nan, close_a=np.nan, hg=np.nan, ag=np.nan)
    df["result"] = df.result.astype("str")
    pg.save("1x2", df)


@pytest.mark.parametrize("exit_code", [0, 1])
def test_run_once_exports_runs_and_writes_back(pg: PostgresLedgers, ledger_dir, tmp_path, exit_code: int):
    full = {s: CsvLedgers(ledger_dir).read(s) for s in ("1x2", "ou25")}
    seed_unsettled(pg, ledger_dir, keep=10)

    assert worker.run_once(pg, tmp_path, fake_job(ledger_dir, exit_code)) is (exit_code == 0)

    assert (tmp_path / "seen").read_text() == "10"                  # the job started from the database's rows
    assert (tmp_path / "model" / "paper.py").exists()               # ... in a copy of the image's model/
    backup = CsvLedgers(tmp_path / "backup")
    for s, want in full.items():                                    # saved even when the job failed
        got = pg.read(s)
        assert len(got) == len(want)
        assert got[want.columns[-1]].notna().sum() == want[want.columns[-1]].notna().sum()
        assert len(backup.read(s)) == len(want)

    # The site's "last checked": what this run changed per strategy, and whether the job ran clean.
    assert outcome(pg) == {"1x2": (len(full["1x2"]) - 10, 10, exit_code == 0),
                           "ou25": (len(full["ou25"]), 0, exit_code == 0)}
    assert all(abs(datetime.now(UTC) - r["finished_at"]) < timedelta(minutes=1) for r in pg.last_runs().values())
    worker.run_once(pg, tmp_path, fake_job(ledger_dir))             # nothing new: still a run, and the latest
    assert outcome(pg) == {"1x2": (0, 0, True), "ou25": (0, 0, True)}


def outcome(pg: PostgresLedgers) -> dict[str, tuple[int, int, bool]]:
    return {s: (r["added"], r["settled"], r["ok"]) for s, r in pg.last_runs().items()}


def test_a_run_with_no_fixtures_at_all_is_still_a_run(pg: PostgresLedgers, tmp_path):
    assert pg.last_runs() == {}                                     # before the first run
    assert worker.run_once(pg, tmp_path, [sys.executable, "-c", "pass"])
    assert outcome(pg) == {"1x2": (0, 0, True), "ou25": (0, 0, True)}


def test_a_database_one_migration_behind_has_no_runs_to_show(pg: PostgresLedgers, pg_url: str):
    migrate.down(pg_url)            # a web service deployed before the worker applied 0009
    assert pg.last_runs() == {}


def runs(url: str) -> list[datetime]:
    with psycopg.connect(url) as conn:
        return [r[0] for r in conn.execute("SELECT slot FROM paper_runs ORDER BY slot")]


def test_tick_runs_a_slot_once(pg: PostgresLedgers, pg_url: str, ledger_dir, tmp_path):
    now = utc(11, 12)
    worker.tick(pg_url, tmp_path, now, fake_job(ledger_dir))
    assert runs(pg_url) == [utc(10, 7)]
    assert len(pg.read("1x2")) == len(CsvLedgers(ledger_dir).read("1x2"))

    # A restart inside the same slot: the job must not start again.
    (tmp_path / "seen").unlink()
    worker.tick(pg_url, tmp_path, now + timedelta(hours=5), fake_job(ledger_dir))
    assert not (tmp_path / "seen").exists()

    # The next slot runs, also when the worker wakes late.
    worker.tick(pg_url, tmp_path, utc(14, 3), fake_job(ledger_dir))
    assert runs(pg_url) == [utc(10, 7), utc(13, 7)]


def test_a_job_that_exits_non_zero_is_saved_and_not_run_again(pg: PostgresLedgers, pg_url: str, ledger_dir, tmp_path):
    now = utc(11, 12)
    worker.tick(pg_url, tmp_path, now, fake_job(ledger_dir, exit_code=1))
    assert runs(pg_url) == [utc(10, 7)]
    assert len(pg.read("1x2")) == len(CsvLedgers(ledger_dir).read("1x2"))
    (tmp_path / "seen").unlink()
    worker.tick(pg_url, tmp_path, now + worker.RETRY, fake_job(ledger_dir))
    assert not (tmp_path / "seen").exists()


def test_a_run_that_could_not_be_recorded_is_still_done(pg: PostgresLedgers, pg_url: str, ledger_dir, tmp_path,
                                                        monkeypatch):
    def fails(*args):
        raise psycopg.OperationalError("the connection dropped")
    monkeypatch.setattr(PostgresLedgers, "record_run", fails)
    worker.tick(pg_url, tmp_path, utc(11, 12), fake_job(ledger_dir))
    assert runs(pg_url) == [utc(10, 7)]             # not due again: an hourly repeat would log at odd hours
    assert len(pg.read("1x2")) == len(CsvLedgers(ledger_dir).read("1x2"))


def test_a_job_killed_by_the_timeout_writes_nothing_back_and_stays_due(pg: PostgresLedgers, pg_url: str, ledger_dir,
                                                                       tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "JOB_TIMEOUT", 1)
    hangs = fake_job(ledger_dir)
    hangs[-1] = hangs[-1].replace("sys.exit(0)", "import time; time.sleep(60)")
    now = utc(11, 12)
    with pytest.raises(subprocess.TimeoutExpired):
        worker.tick(pg_url, tmp_path, now, hangs)
    assert (tmp_path / "seen").exists()             # it had left its CSVs in model/paper before it hung
    assert pg.read("1x2").empty
    assert runs(pg_url) == [] and pg.last_runs() == {}
    worker.tick(pg_url, tmp_path, now + worker.RETRY, fake_job(ledger_dir))
    assert runs(pg_url) == [utc(10, 7)]


def test_app_reads_postgres_when_database_url_is_set(pg_ledger_url: str, ledger_dir, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg_ledger_url)
    monkeypatch.setattr("api.main.GithubLedgers", lambda *a, **k: pytest.fail("read the ledgers from GitHub"))
    catalog = TestClient(from_env()).get("/api/v1/catalog").json()
    assert {s["id"]: s["ledger"]["matches"] for s in catalog["strategies"]} == {
        s: len(CsvLedgers(ledger_dir).read(s)) for s in ("ou25", "1x2")}


def test_catalog_says_when_the_job_last_ran_and_runs_next(pg: PostgresLedgers, pg_url: str, ledger_dir, tmp_path,
                                                          monkeypatch):
    monkeypatch.setenv("DATABASE_URL", pg_url)
    seed_unsettled(pg, ledger_dir, keep=10)
    worker.run_once(pg, tmp_path, fake_job(ledger_dir, exit_code=1))
    before = datetime.now(UTC)
    catalog = ContractClient(from_env(), raise_server_exceptions=False).get("/api/v1/catalog").json()
    last = {s["id"]: s["ledger"]["last_run"] for s in catalog["strategies"]}
    assert {k: v for k, v in last["1x2"].items() if k != "finished_at"} == {"added": 70, "settled": 10, "ok": False}
    assert datetime.fromisoformat(last["1x2"]["finished_at"]) == pg.last_runs()["1x2"]["finished_at"]
    assert last["ou25"]["added"] == 72
    # The worker's own schedule, not a second copy of it.
    assert datetime.fromisoformat(catalog["next_run_at"]) in (worker.next_slot(before),
                                                              worker.next_slot(datetime.now(UTC)))


ODDS = worker.INGEST["odds"]


@pytest.mark.parametrize("now, due, nxt", [
    (utc(10, 6, 29), utc(9, 18, 30), utc(10, 6, 30)),      # before the day's first: yesterday's last
    (utc(10, 6, 30), utc(10, 6, 30), utc(10, 11)),         # exactly on a slot
    (utc(10, 16), utc(10, 15), utc(10, 18, 30)),
    (utc(10, 23, 59), utc(10, 18, 30), utc(11, 6, 30)),
])
def test_ingest_slots(now: datetime, due: datetime, nxt: datetime):
    assert worker.due_slot(now, worker.DAILY, ODDS) == due
    assert worker.next_slot(now, worker.DAILY, ODDS) == nxt


def test_no_ingest_job_runs_on_a_paper_slot():
    # The previous worker looks a paper slot up without its job: another job's row there would skip a paper run.
    assert all(timedelta(hours=worker.HOUR) not in times for times in worker.INGEST.values())


def test_football_data_budget_leaves_room_for_its_last_file():
    from ingest import __main__ as cli
    assert cli.FD_BUDGET + 3 * 60 <= worker.INGEST_TIMEOUT       # a file: a 60 s fetch timeout, then its import


def ingest_runs(url: str) -> list[tuple[str, datetime]]:
    with psycopg.connect(url) as conn:
        return conn.execute("SELECT job, slot FROM paper_runs ORDER BY job, slot").fetchall()


def note(path: Path, code: int = 0, sleep: int = 0) -> list[str]:
    """Stands in for `python -m ingest <job>`: leaves a file behind, then exits with `code`."""
    return [sys.executable, "-c", f"import pathlib, sys, time; pathlib.Path({str(path)!r}).touch();"
                                  f" time.sleep({sleep}); sys.exit({code})"]


def test_ingest_tick_runs_a_slot_once_and_leaves_paper_alone(pg: PostgresLedgers, pg_url: str, tmp_path):
    ran = tmp_path / "ran"
    worker.ingest_tick(pg_url, "odds", utc(10, 12), note(ran, code=1))     # exit 1: logged, recorded
    assert ran.exists() and ingest_runs(pg_url) == [("odds", utc(10, 11))]
    ran.unlink()
    worker.ingest_tick(pg_url, "odds", utc(10, 14), note(ran))             # same slot after a restart
    assert not ran.exists()
    worker.ingest_tick(pg_url, "espn", utc(10, 14), note(ran))             # another job, its own slot
    assert ran.exists() and ingest_runs(pg_url) == [("espn", utc(10, 6)), ("odds", utc(10, 11))]
    assert runs_paper(pg_url) == []


def runs_paper(url: str) -> list[datetime]:
    with psycopg.connect(url) as conn:
        return [r[0] for r in conn.execute("SELECT slot FROM paper_runs WHERE job = 'paper'")]


def test_an_ingest_job_killed_by_the_timeout_waits_for_its_next_slot(pg: PostgresLedgers, pg_url: str, tmp_path,
                                                                     monkeypatch):
    monkeypatch.setattr(worker, "INGEST_TIMEOUT", 1)
    worker.ingest_tick(pg_url, "espn", utc(10, 12), note(tmp_path / "ran", sleep=60))
    assert ingest_runs(pg_url) == [("espn", utc(10, 6))]
