-- 四種日別的加班費差異（PostgreSQL）— 員工 EMP001、本月
--
-- 塞五天，工時完全一樣（09:00–20:00，扣午休 1 小時＝10 小時），
-- 差別只有日別，用來看同樣的時數在不同日別值多少錢。時薪 200 的話：
--
--     平日              底薪 1,600 ＋ 加班   533 = 2,133   前 8h 底薪，超過的 2h ×4/3
--     休息日            底薪     0 ＋ 加班 3,600 = 3,600   2h×4/3 + 6h×5/3 + 2h×8/3
--     例假（週日）      底薪     0 ＋ 加班 4,000 = 4,000   §40 加倍
--     國定假日          底薪     0 ＋ 加班 4,000 = 4,000   §39 加倍
--     休息日（未核准）  底薪 2,000 ＋ 加班     0 = 2,000   對照組
--
-- 最後一列是刻意的：同樣 10 小時，沒核准就只有 ×1。
-- 未核准不是不給錢，是沒有加成。
--
-- 五天都落在「本月 1 號到今天」之間，所以只要看一個月的薪資明細。
-- 要指定別的月份：把每一段的
--     date_trunc('month', now() AT TIME ZONE 'Asia/Taipei')::date
-- 換成 DATE '2026-11-01'，並把同一段的 today 換成 DATE '2026-11-30'。
--
--
-- ══ 這支 SQL 會動到誰 ═══════════════════════════════════════════
--
-- 打卡、加班申請：只有 EMP001。每一條 DELETE / INSERT 都綁
--                 employee_id = (SELECT id ... WHERE employee_id = 'EMP001')。
--
-- 國定假日：      attendance_holiday 沒有「屬於誰」這種欄位，一天被標成
--                 國定假日就是對全體員工生效。本月的平日裡，會自動挑
--                 「其他員工當天打卡數最少」的那天，最好的情況是 0 人
--                 —— 沒有出勤紀錄就產生不了加班費，誰都不受影響。
--                 第 1 段會把人數列出來；不是 0 就代表那幾位當天的薪資
--                 會暫時變成假日加倍，跑完第 4 段就會還原。
--
-- 會被蓋掉的：    EMP001 在那五天的既有打卡與加班申請會先清掉再寫。
--                 第 1 段的「EMP001該日已有打卡」不是 0 就表示會蓋到。
--
-- ══ 怎麼跑 ══════════════════════════════════════════════════════
--
-- ⚠ 分四段依序執行，不要整個檔案一次貼 —— 一次跑完等於寫進去又立刻刪掉。
--      1 預覽 → 2 寫入 → 3 確認 → 看完網頁 → 4 清除
--
-- 假設排班是週一到週五（週六＝休息日、週日＝例假）。
-- 已驗證：PostgreSQL 16，時區換算、重複執行、清除、不誤刪真實資料。


-- ════════════════ 1. 預覽：會塞哪五天，不寫入 ════════════════

WITH me AS (SELECT id FROM attendance_employee WHERE employee_id = 'EMP001'),
cal AS (
    SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today,
           date_trunc('month', now() AT TIME ZONE 'Asia/Taipei')::date AS m1
),
pool AS (                       -- 本月 1 號到今天
    SELECT g::date AS d, EXTRACT(ISODOW FROM g)::int AS dow
    FROM cal, generate_series(cal.m1, cal.today, INTERVAL '1 day') g
),
free AS (                       -- 還不是國定假日的上班日
    SELECT d FROM pool
    WHERE dow <= 5
      AND d NOT IN (SELECT date FROM attendance_holiday
                     WHERE name <> '測試用國定假日（示範資料）')
),
others AS (                     -- 每個候選日，其他員工當天有幾筆打卡
    SELECT free.d,
           (SELECT count(*) FROM attendance_attendancerecord r, me
             WHERE r.employee_id <> me.id
               AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date = free.d) AS n
    FROM free WHERE free.d <> (SELECT max(d) FROM free)
),
hol AS (                        -- 影響最小的那天拿來當國定假日
    SELECT d, n FROM others ORDER BY n ASC, d DESC LIMIT 1
),
pick AS (
    SELECT
      (SELECT max(d) FROM free)                            AS weekday1,
      (SELECT d FROM hol)                                  AS weekday2,
      (SELECT max(d) FROM pool WHERE dow = 6)              AS sat1,
      (SELECT max(d) FROM pool WHERE dow = 6
        AND d < (SELECT max(d) FROM pool WHERE dow = 6))   AS sat2,
      (SELECT max(d) FROM pool WHERE dow = 7)              AS sun1
),
plan(d, kind, approve, make_holiday) AS (
            SELECT weekday1, '平日',             true,  false FROM pick
  UNION ALL SELECT weekday2, '國定假日',         true,  true  FROM pick
  UNION ALL SELECT sat1,     '休息日',           true,  false FROM pick
  UNION ALL SELECT sun1,     '例假',             true,  false FROM pick
  UNION ALL SELECT sat2,     '休息日（未核准）', false, false FROM pick
)
SELECT COALESCE(plan.d::text, '⚠ 本月挑不到') AS "日期",
       to_char(plan.d, 'Dy')                  AS "星期",
       plan.kind                              AS "日別",
       CASE WHEN plan.approve THEN '核准' ELSE '不核准（對照組）' END AS "加班申請",
       (SELECT count(*) FROM attendance_attendancerecord r, me
         WHERE r.employee_id = me.id
           AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date = plan.d)
                                              AS "EMP001該日已有打卡",
       CASE WHEN plan.make_holiday
            THEN (SELECT n FROM hol)::text
            ELSE '—' END                      AS "其他員工該日打卡"
FROM plan ORDER BY plan.d;

-- 看三件事再決定要不要往下跑：
--   「日期」沒有 ⚠            —— 本月到今天湊不齊五天，等月底再跑或改月份
--   「EMP001該日已有打卡」= 0 —— 不是 0 的話，那天的真實打卡會被蓋掉
--   「其他員工該日打卡」      —— 0 最好；不是 0 代表那幾位當天的薪資會暫時
--                                變成假日加倍，第 4 段跑完就還原。期間不要
--                                結算那個月的薪資。


-- ════════════════ 2. 寫入 ════════════════

BEGIN;

-- ── 2a. 打卡（只動 EMP001）──
WITH me AS (SELECT id FROM attendance_employee WHERE employee_id = 'EMP001'),
cal AS (
    SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today,
           date_trunc('month', now() AT TIME ZONE 'Asia/Taipei')::date AS m1
),
pool AS (
    SELECT g::date AS d, EXTRACT(ISODOW FROM g)::int AS dow
    FROM cal, generate_series(cal.m1, cal.today, INTERVAL '1 day') g
),
free AS (
    SELECT d FROM pool
    WHERE dow <= 5
      AND d NOT IN (SELECT date FROM attendance_holiday
                     WHERE name <> '測試用國定假日（示範資料）')
),
others AS (
    SELECT free.d,
           (SELECT count(*) FROM attendance_attendancerecord r, me
             WHERE r.employee_id <> me.id
               AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date = free.d) AS n
    FROM free WHERE free.d <> (SELECT max(d) FROM free)
),
hol AS (SELECT d FROM others ORDER BY n ASC, d DESC LIMIT 1),
pick AS (
    SELECT
      (SELECT max(d) FROM free)                            AS weekday1,
      (SELECT d FROM hol)                                  AS weekday2,
      (SELECT max(d) FROM pool WHERE dow = 6)              AS sat1,
      (SELECT max(d) FROM pool WHERE dow = 6
        AND d < (SELECT max(d) FROM pool WHERE dow = 6))   AS sat2,
      (SELECT max(d) FROM pool WHERE dow = 7)              AS sun1
),
plan(d) AS (
            SELECT weekday1 FROM pick
  UNION ALL SELECT weekday2 FROM pick
  UNION ALL SELECT sat1     FROM pick
  UNION ALL SELECT sun1     FROM pick
  UNION ALL SELECT sat2     FROM pick
),
wipe AS (
    DELETE FROM attendance_attendancerecord r USING me
     WHERE r.employee_id = me.id
       AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date IN (SELECT d FROM plan)
    RETURNING r.id
),
wipe_ot AS (
    DELETE FROM attendance_overtimerequest o USING me
     WHERE o.employee_id = me.id AND o.date IN (SELECT d FROM plan)
    RETURNING o.id
),
punches(kind, t) AS (
            SELECT 'clock_in',    TIME '09:00'
  UNION ALL SELECT 'break_start', TIME '12:00'
  UNION ALL SELECT 'break_end',   TIME '13:00'
  UNION ALL SELECT 'clock_out',   TIME '20:00'
)
INSERT INTO attendance_attendancerecord
    (employee_id, record_type, timestamp, latitude, longitude,
     is_valid, distance_meters, source)
SELECT me.id, punches.kind,
       ((plan.d + punches.t) AT TIME ZONE 'Asia/Taipei'),
       0, 0, true, 0, 'manual'
FROM me, plan, punches,
     (SELECT count(*) FROM wipe) _w, (SELECT count(*) FROM wipe_ot) _o;

-- ── 2b. 國定假日（全體生效，所以挑影響最小的那天）──
WITH me AS (SELECT id FROM attendance_employee WHERE employee_id = 'EMP001'),
cal AS (
    SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today,
           date_trunc('month', now() AT TIME ZONE 'Asia/Taipei')::date AS m1
),
pool AS (
    SELECT g::date AS d, EXTRACT(ISODOW FROM g)::int AS dow
    FROM cal, generate_series(cal.m1, cal.today, INTERVAL '1 day') g
),
free AS (
    SELECT d FROM pool
    WHERE dow <= 5
      AND d NOT IN (SELECT date FROM attendance_holiday
                     WHERE name <> '測試用國定假日（示範資料）')
),
others AS (
    SELECT free.d,
           (SELECT count(*) FROM attendance_attendancerecord r, me
             WHERE r.employee_id <> me.id
               AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date = free.d) AS n
    FROM free WHERE free.d <> (SELECT max(d) FROM free)
)
INSERT INTO attendance_holiday (date, name)
SELECT d, '測試用國定假日（示範資料）'
FROM (SELECT d FROM others ORDER BY n ASC, d DESC LIMIT 1) hol
ON CONFLICT (date) DO UPDATE SET name = EXCLUDED.name;

-- ── 2c. 加班申請：四天核准，對照組那天不建（只動 EMP001）──
-- day_class 只是申請當下的快照，計薪時系統會自己重新判定日別。
-- 平日只有超過 8 小時的 2 小時算加班；其餘日別整日 600 分鐘都是加班。
WITH me AS (SELECT id FROM attendance_employee WHERE employee_id = 'EMP001'),
cal AS (
    SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today,
           date_trunc('month', now() AT TIME ZONE 'Asia/Taipei')::date AS m1
),
pool AS (
    SELECT g::date AS d, EXTRACT(ISODOW FROM g)::int AS dow
    FROM cal, generate_series(cal.m1, cal.today, INTERVAL '1 day') g
),
free AS (
    SELECT d FROM pool
    WHERE dow <= 5
      AND d NOT IN (SELECT date FROM attendance_holiday
                     WHERE name <> '測試用國定假日（示範資料）')
),
others AS (
    SELECT free.d,
           (SELECT count(*) FROM attendance_attendancerecord r, me
             WHERE r.employee_id <> me.id
               AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date = free.d) AS n
    FROM free WHERE free.d <> (SELECT max(d) FROM free)
),
hol AS (SELECT d FROM others ORDER BY n ASC, d DESC LIMIT 1),
pick AS (
    SELECT
      (SELECT max(d) FROM free)                 AS weekday1,
      (SELECT d FROM hol)                       AS weekday2,
      (SELECT max(d) FROM pool WHERE dow = 6)   AS sat1,
      (SELECT max(d) FROM pool WHERE dow = 7)   AS sun1
),
plan(d, mins, cls) AS (
            SELECT weekday1, 120, '平日'      FROM pick
  UNION ALL SELECT weekday2, 600, '國定假日'  FROM pick
  UNION ALL SELECT sat1,     600, '休息日'    FROM pick
  UNION ALL SELECT sun1,     600, '例假'      FROM pick
)
INSERT INTO attendance_overtimerequest
    (employee_id, date, day_class, detected_minutes, minutes,
     status, source, requested_at, revision, processed_at)
SELECT me.id, plan.d, plan.cls, plan.mins, plan.mins,
       'approved', 'admin', now(), 1, now()
FROM me, plan;

COMMIT;


-- ════════════════ 3. 確認資料進去了 ════════════════
--
-- 金額請到網頁上看（薪資明細會逐日列出底薪／加班費）：
--     /dashboard/salary/<員工pk>/detail/?year=本年&month=本月
--     /dashboard/overtime/?year=本年&month=本月&show=all

SELECT o.date AS "日期", to_char(o.date, 'Dy') AS "星期",
       o.day_class AS "日別", o.minutes AS "核准分鐘", o.status AS "狀態"
FROM attendance_overtimerequest o
JOIN attendance_employee e ON e.id = o.employee_id
WHERE e.employee_id = 'EMP001'
  AND o.date >= date_trunc('month', now() AT TIME ZONE 'Asia/Taipei')::date
ORDER BY o.date;


-- ════════════════ 4. 清除（看完一定要跑）════════════════

BEGIN;

-- 加班申請：只刪那五天的，不是「本月 source='admin' 的全部」——
-- 老闆真的代登過的申請不能被這支 SQL 掃掉。
-- 示範用的國定假日這時還在，所以挑出來的日子跟第 2 段一樣。
WITH me AS (SELECT id FROM attendance_employee WHERE employee_id = 'EMP001'),
cal AS (
    SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today,
           date_trunc('month', now() AT TIME ZONE 'Asia/Taipei')::date AS m1
),
pool AS (
    SELECT g::date AS d, EXTRACT(ISODOW FROM g)::int AS dow
    FROM cal, generate_series(cal.m1, cal.today, INTERVAL '1 day') g
),
free AS (
    SELECT d FROM pool
    WHERE dow <= 5
      AND d NOT IN (SELECT date FROM attendance_holiday
                     WHERE name <> '測試用國定假日（示範資料）')
),
others AS (
    SELECT free.d,
           (SELECT count(*) FROM attendance_attendancerecord r, me
             WHERE r.employee_id <> me.id
               AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date = free.d) AS n
    FROM free WHERE free.d <> (SELECT max(d) FROM free)
),
hol AS (SELECT d FROM others ORDER BY n ASC, d DESC LIMIT 1),
pick AS (
    SELECT
      (SELECT max(d) FROM free)                            AS weekday1,
      (SELECT d FROM hol)                                  AS weekday2,
      (SELECT max(d) FROM pool WHERE dow = 6)              AS sat1,
      (SELECT max(d) FROM pool WHERE dow = 6
        AND d < (SELECT max(d) FROM pool WHERE dow = 6))   AS sat2,
      (SELECT max(d) FROM pool WHERE dow = 7)              AS sun1
),
plan(d) AS (
            SELECT weekday1 FROM pick
  UNION ALL SELECT weekday2 FROM pick
  UNION ALL SELECT sat1     FROM pick
  UNION ALL SELECT sun1     FROM pick
  UNION ALL SELECT sat2     FROM pick
)
DELETE FROM attendance_overtimerequest o USING me
 WHERE o.employee_id = me.id
   AND o.source = 'admin'
   AND o.date IN (SELECT d FROM plan);

-- 打卡：限定那五天，而且只刪時間正好是 09:00 / 12:00 / 13:00 / 20:00 的。
-- 兩個條件缺一不可 —— 只看時間的話，會掃掉其他日子裡剛好九點上班的
-- 真實補登紀錄。
WITH me AS (SELECT id FROM attendance_employee WHERE employee_id = 'EMP001'),
cal AS (
    SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today,
           date_trunc('month', now() AT TIME ZONE 'Asia/Taipei')::date AS m1
),
pool AS (
    SELECT g::date AS d, EXTRACT(ISODOW FROM g)::int AS dow
    FROM cal, generate_series(cal.m1, cal.today, INTERVAL '1 day') g
),
free AS (
    SELECT d FROM pool
    WHERE dow <= 5
      AND d NOT IN (SELECT date FROM attendance_holiday
                     WHERE name <> '測試用國定假日（示範資料）')
),
others AS (
    SELECT free.d,
           (SELECT count(*) FROM attendance_attendancerecord r, me
             WHERE r.employee_id <> me.id
               AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date = free.d) AS n
    FROM free WHERE free.d <> (SELECT max(d) FROM free)
),
hol AS (SELECT d FROM others ORDER BY n ASC, d DESC LIMIT 1),
pick AS (
    SELECT
      (SELECT max(d) FROM free)                            AS weekday1,
      (SELECT d FROM hol)                                  AS weekday2,
      (SELECT max(d) FROM pool WHERE dow = 6)              AS sat1,
      (SELECT max(d) FROM pool WHERE dow = 6
        AND d < (SELECT max(d) FROM pool WHERE dow = 6))   AS sat2,
      (SELECT max(d) FROM pool WHERE dow = 7)              AS sun1
),
plan(d) AS (
            SELECT weekday1 FROM pick
  UNION ALL SELECT weekday2 FROM pick
  UNION ALL SELECT sat1     FROM pick
  UNION ALL SELECT sun1     FROM pick
  UNION ALL SELECT sat2     FROM pick
)
DELETE FROM attendance_attendancerecord r USING me
WHERE r.employee_id = me.id
  AND r.source = 'manual'
  AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date IN (SELECT d FROM plan)
  AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::time
      IN (TIME '09:00', TIME '12:00', TIME '13:00', TIME '20:00');

-- 國定假日：只刪這個名字的，真正的國定假日不會動到
DELETE FROM attendance_holiday WHERE name = '測試用國定假日（示範資料）';

COMMIT;
