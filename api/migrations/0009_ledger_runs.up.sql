-- One row per strategy for every run of the paper job that got as far as saving the ledgers: a scheduled slot or
-- `python -m api.worker once`. What the site shows as "last checked" (api.ledgers.PostgresLedgers.last_runs).
-- paper_runs stays the slot bookkeeping: a run by hand has no slot, and a slot has no counts.
--
-- `added` and `settled` are what PostgresLedgers.save returned; `ok` is the job's exit status, one for the whole
-- run (the job does not say which strategy failed), so a run's rows all carry it.
-- No index: the one query reads the latest row per strategy, and the table grows by 2 rows a run (~4 a week).

CREATE TABLE ledger_runs (
    id          bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    strategy    text        NOT NULL CHECK (strategy IN ('1x2', 'ou25')),      -- the ledger_* tables
    finished_at timestamptz NOT NULL DEFAULT now(),
    added       integer     NOT NULL CHECK (added >= 0),
    settled     integer     NOT NULL CHECK (settled >= 0),
    ok          boolean     NOT NULL
);
