-- CI 沙盒的客户库最小集：只建 prove_gates 里 time_alignment 变异体真正读的那张表。
--
-- 为什么不是整个 fde_client：客户库的建模属于 mock-mes 那一侧，本仓库只消费它的输出；
-- 在 CI 里复制一份客户模型，等于把两边的 DDL 变成两份要同步的真相。
-- 这条变异体需要的只有一件事——「一张业务时间在 2026-01 的表」，
-- 用来验证「与参考窗口零行重叠必须判 disjoint」，不验证客户库本身对不对。
--
-- 时段为什么是 1 月：参考线取 fde_rag.defect_logs 的 [min,max]（种子是 2026-11-18~12-01），
-- 工单全在 1 月，与它一行都不重叠——这是最干净的错位样本（同 prove_gates 里那条的注释）。
-- 失效条件：种子把 defect_logs 挪到 1 月（或跨到 1 月），这条就会变成 aligned，
-- 变异体随即「变异后也绿」而报未证明。那时要换一张真的落在窗口外的表，
-- 不是把这里的时间往前挪——挪到「刚好差一天」就把集合判定写成了阈值判定。

create table if not exists biz_work_order (
    wo_id     text primary key,
    device_id text,
    opened_at timestamptz not null,
    status    text
);

insert into biz_work_order (wo_id, device_id, opened_at, status) values
    ('WO-CI-0001', 'CX-101', timestamptz '2026-01-06 09:12:00+08', '已完成'),
    ('WO-CI-0002', 'CX-102', timestamptz '2026-01-09 14:35:00+08', '已完成'),
    ('WO-CI-0003', 'CX-103', timestamptz '2026-01-15 08:05:00+08', '已完成'),
    ('WO-CI-0004', 'CX-104', timestamptz '2026-01-21 16:48:00+08', '已完成'),
    ('WO-CI-0005', 'CX-105', timestamptz '2026-01-28 11:20:00+08', '已完成')
on conflict (wo_id) do nothing;
