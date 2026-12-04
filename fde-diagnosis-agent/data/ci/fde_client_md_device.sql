-- CI 夹具：客户库的 MES 设备台账（md_line / md_station / md_device）
--
-- 这不是"编一份能让判据变绿的数据"，是把本机 fde_client 里已有的 5 行原样搬过来，
-- 好让 CI 跑的是仓库自带的那条派生链：
--
--     md_device  --(scripts/align_client_mes.py --apply)-->  fde_rag.devices
--     md_device  --(scripts/load_stg_devices.py  --apply)-->  fde_rag.stg.devices
--
-- 为什么必须走链条而不是直接往 stg.devices 里塞投影结果（2026-12-05 实测记录）：
--
--   `data/seed/002_data.sql` 里 devices 的 line/station 是 `3号线 / 1-3号工位`、
--   `4号线 / 1-2号工位`——那是 QMS 侧的旧写法，而 `data/mapping/device_display.json`
--   只登记 `产线A→A线`、`产线A-01→1号工位`。seed 状态直接派生 stg，station 映射不到
--   字典，投影出来是 NULL，判据报 unprojectable 必红。换句话说 seed 本身就是
--   "还没对齐"的状态（D-81 复位链那条病），拿它当 CI 起点，判据没有可判的同一性。
--
--   直接 UPDATE devices 成对齐后状态也能绿，但那是把派生结果手抄进夹具：链条一旦
--   坏掉（映射改了、列名改了、脚本读错表），CI 照样绿——夹具变成了第二个真相。
--   跑真链条则反过来：链条断了 CI 就红，且红在源头。
--
-- 口径来源：本机 fde_client.md_device 的 CX-101..CX-105 五行，2026-12-05 逐列抄录。
-- 三者关系（刻意保留的三套叫法，见 align_client_mes.py 的模块注释）：
--     MES 编码    station_no  = 产线A-01
--     MES 正式名  station_name= 产线A第1工位
--     QMS 口语    devices.station = 1号工位   ← 由 align_client_mes.py 写死产出
--
-- 失效条件（写清楚，免得以后当成永久真理）：
--   1. MES 侧 CX-101..105 的工位归属变了 → align_client_mes.py 的 QMS_STATION 要改，
--      本夹具也要跟着改，否则链条会写出与本机不一致的 devices.station。
--   2. 真实客户库的 md_device 加了 not null 列 → 这里的 DDL 会缺列而 insert 失败，
--      属于想要的失败（缺列该报出来，不该悄悄放过）。
--   3. 只建 产线A 与 产线A-01/02：够这 5 台的外键用。要让夹具覆盖全产线，别在这里
--      加，去换 mock-mes 仓库那份完整台账——两张表各存一份就要同步，那是缺陷不是覆盖。

create table if not exists md_line (
    line_no   text    not null primary key,
    line_name text    not null,
    workshop  text    not null,
    is_active boolean not null default true,
    constraint ck_line_no check (line_no <> '')
);

create table if not exists md_station (
    station_no   text     not null primary key,
    line_no      text     not null references md_line(line_no),
    station_name text     not null,
    seq          smallint not null,
    station_id   text     not null unique,
    constraint md_station_seq_check check (seq > 0),
    constraint md_station_line_no_seq_key unique (line_no, seq)
);

create table if not exists md_device (
    equip_no     text     not null primary key,
    prod_line    text     not null references md_line(line_no),
    work_station text     not null references md_station(station_no),
    cam_model    text     not null,
    lens_spec    text     not null,
    lamp_type    text     not null,
    install_dt   date     not null,
    maint_cycle  smallint not null,
    constraint ck_equip_no check (equip_no ~ '^CX-[0-9]{3}$'),
    constraint md_device_maint_cycle_check check (maint_cycle >= 1 and maint_cycle <= 3650)
);

insert into md_line (line_no, line_name, workshop, is_active) values
    ('产线A', 'A 线（后段装配）', '一车间', true)
on conflict (line_no) do nothing;

insert into md_station (station_no, line_no, station_name, seq, station_id) values
    ('产线A-01', '产线A', '产线A第1工位', 1, 'S-A01'),
    ('产线A-02', '产线A', '产线A第2工位', 2, 'S-A02')
on conflict (station_no) do nothing;

insert into md_device
    (equip_no, prod_line, work_station, cam_model, lens_spec, lamp_type, install_dt, maint_cycle)
values
    ('CX-101', '产线A', '产线A-01', 'Basler acA2440-75um',     '16mm', '环形白', '2023-01-05', 30),
    ('CX-102', '产线A', '产线A-01', 'Hikvision MV-CA050-10GM', '25mm', '条形红', '2023-01-06', 60),
    ('CX-103', '产线A', '产线A-01', 'Dalsa Linea 2k',          '35mm', '穹顶',   '2023-01-07', 90),
    ('CX-104', '产线A', '产线A-02', 'Basler acA2440-75um',     '16mm', '环形白', '2023-01-08', 30),
    ('CX-105', '产线A', '产线A-02', 'Hikvision MV-CA050-10GM', '25mm', '条形红', '2023-01-09', 60)
on conflict (equip_no) do nothing;
