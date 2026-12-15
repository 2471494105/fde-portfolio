-- gov_check_run：判据运行台账的权威建表语句（2026-12-12 起入库）
--
-- 为什么现在才把建表语句写进仓里
-- ------------------------------
-- 这张表一直只在本地库「手工建过一次」：`app/ds/runlog.py` 只写 INSERT，仓里
-- 没有任何 CREATE TABLE，于是「状态约束允许哪五个值」这件事在代码里查不到——
-- 后果是真的发生过：K-14 在 `runlog.STATUSES` 加了第五态 `skipped`，
-- 而库里 CHECK 还停在四个值，2026-12-12 实测一行 `skipped` 写不进
-- （CheckViolation：`gov_check_run_status_check`）。代码说得出口、库不认账，
-- 中间没有任何一处会红。这份文件就是那个缺失的对照物：改 `STATUSES` 必须同时改这里，
-- `tests/test_runlog.py` 里有一条测试逐字比对这两处（F-47）。
--
-- 口径（每个字段只说一件事）
--   red_count    红件数：severity 为 red / breaking 的**违约** finding（不含黄、不含 note）。
--                改名风险记录在 K-16：这张表里别的 check_id 把 red_count 当
--                「本判据报出来的件数」（如 alert_sweep 是推送条数、data_health 是
--                `len(issues)`）——那是各自 check 的口径，不是这一列的全局语义。
--                要「这一轮报了多少件问题」请用红 + 黄，`runlog.issue_count(row)`。
--   yellow_count 黄件数：severity 为 yellow 的违约 finding。
--                依据：dbt `run_results.json` 把 `status`（pass/fail/warn/error）与
--                `failures`（失败行数）分成两列；DataHub `AssertionResult` 把
--                `rowCount` / `unexpectedCount` / `missingCount` 拆成三个可选字段，
--                不合成一个「件数」。我们原先把红与黄挤在 `red_count` 里，
--                444 行逐行比 `red_count` 与 `details->>'red'`：相等的 **0 行**。
--   status       五态：ok / warn / fail / error / skipped（第五态见 `runlog.STATUSES`）。
--                依据：DataHub `AssertionResultType` 有 INIT、`AssertionResultErrorType`
--                有 INSUFFICIENT_DATA；Soda 把「判据自己跑不成」记 error。三家都不把
--                「没判」写成成功，也都不需要第六个状态。
--
-- 失效条件
--   若将来某个 check 要记「判了、合规、但值得记一笔」的第三类计数，不能复用
--   `yellow_count`（它是违约），要另开一列并在本注释登记口径。
--
-- 幂等：整份文件可以重复执行（IF NOT EXISTS + DROP/ADD CONSTRAINT）。

CREATE TABLE IF NOT EXISTS gov_check_run (
    run_id      BIGSERIAL PRIMARY KEY,
    check_id    TEXT        NOT NULL,
    ran_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    duration_ms INTEGER     NOT NULL CHECK (duration_ms >= 0),
    status      TEXT        NOT NULL,
    red_count   INTEGER     NOT NULL DEFAULT 0 CHECK (red_count >= 0),
    yellow_count INTEGER    NOT NULL DEFAULT 0 CHECK (yellow_count >= 0),
    dataset     TEXT,
    code_hash   TEXT,
    details     JSONB
);

-- 2026-12-12（K-16）：黄单列。历史行用 details->>'yellow' 回填，见
-- `scripts/backfill_yellow_count.py`；老行不一定有这个键，回填只能尽力，缺失按 0。
ALTER TABLE gov_check_run ADD COLUMN IF NOT EXISTS yellow_count INTEGER NOT NULL DEFAULT 0;
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conname = 'gov_check_run_yellow_count_check'
           AND conrelid = 'public.gov_check_run'::regclass
    ) THEN
        ALTER TABLE gov_check_run
            ADD CONSTRAINT gov_check_run_yellow_count_check CHECK (yellow_count >= 0);
    END IF;
END $$;

-- 2026-12-12：第五态 `skipped` 进约束。原来的四值约束把「跑完了但一条结论都没下」
-- 挡在库外，调用方只能看到一条 CheckViolation、台账少一行。
ALTER TABLE gov_check_run DROP CONSTRAINT IF EXISTS gov_check_run_status_check;
ALTER TABLE gov_check_run ADD CONSTRAINT gov_check_run_status_check
    CHECK (status = ANY (ARRAY['ok', 'warn', 'fail', 'error', 'skipped']));

-- 页面与告警都是「每个 check_id 取最近一行」，索引按这个查询形状建。
CREATE INDEX IF NOT EXISTS ix_check_run_recent ON gov_check_run (check_id, ran_at DESC);
