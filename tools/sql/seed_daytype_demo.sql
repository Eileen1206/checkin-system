-- 四種日別的加班費差異（PostgreSQL）
--
-- 塞五天，工時完全一樣（09:00–20:00，扣午休 1 小時＝10 小時），
-- 差別只有日別，用來看同樣的時數在不同日別值多少錢：
--
--     平日              前 8 小時算底薪，超過的 2 小時才加成（×4/3）
--     休息日            整日皆加班：前 2h ×4/3、3~8h ×5/3、9~12h ×8/3
--     例假（週日）      整日工資加倍（§40）
--     國定假日          整日工資加倍（§39）
--     休息日（未核准）  對照組：同樣 10 小時，沒核准就只有 ×1
--
-- 時薪 200 的話，五天分別是 2,133 / 3,600 / 4,000 / 4,000 / 2,000 元。
--
-- 在 Railway 的資料庫 console 直接跑。要換人就改每段最上面的
-- WHERE employee_id = 'EMP001'（四段都要改）。
--
-- ⚠ 分段執行，不要整個檔案一次貼 —— 一次跑完等於寫進去又立刻刪掉。
--   順序：1 預覽 → 2 寫入 → 3 看結果 → 測完回來跑 4 清除
--
-- ⚠ 第 2 段會新增一筆國定假日。那天對「全體員工」都會變成國定假日，
--   會影響其他人的薪資。測完一定要跑第 4 段收乾淨。
--
-- 假設排班是週一到週五（週六＝休息日、週日＝例假）。若不是，
-- 改用 management command：python manage.py seed_daytype_demo --apply
--
-- 已驗證：PostgreSQL 16，時區換算、重複執行、清除都實際跑過。


-- ════════════════ 1. 預覽：看會塞哪幾天，不寫入 ════════════════

WITH cal AS (SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today),
pool AS (
    SELECT (cal.today - g)::date AS d,
           EXTRACT(ISODOW FROM (cal.today - g))::int AS dow
    FROM cal, generate_series(0, 27) g
),
free AS (                       -- 還不是國定假日的平日才能拿來改成國定假日
    SELECT d, dow FROM pool
    WHERE dow <= 5
      AND d NOT IN (SELECT date FROM attendance_holiday)
),
pick AS (
    SELECT
      (SELECT max(d) FROM free)                                        AS weekday1,
      (SELECT max(d) FROM free WHERE d < (SELECT max(d) FROM free))    AS weekday2,
      (SELECT max(d) FROM pool WHERE dow = 6)                          AS sat1,
      (SELECT max(d) FROM pool WHERE dow = 6
        AND d < (SELECT max(d) FROM pool WHERE dow = 6))               AS sat2,
      (SELECT max(d) FROM pool WHERE dow = 7)                          AS sun1
),
plan(d, kind, approve, make_holiday) AS (
            SELECT weekday1, '平日',             true,  false FROM pick
  UNION ALL SELECT weekday2, '國定假日',         true,  true  FROM pick
  UNION ALL SELECT sat1,     '休息日',           true,  false FROM pick
  UNION ALL SELECT sun1,     '例假',             true,  false FROM pick
  UNION ALL SELECT sat2,     '休息日（未核准）', false, false FROM pick
)
SELECT plan.d                                AS "日期",
       to_char(plan.d, 'Dy')                 AS "星期",
       plan.kind                             AS "日別",
       CASE WHEN plan.make_holiday THEN '要新增國定假日' ELSE '' END AS "備註",
       CASE WHEN plan.approve THEN '核准' ELSE '不核准（對照組）' END AS "加班申請",
       (SELECT count(*) FROM attendance_attendancerecord r, attendance_employee e
         WHERE e.employee_id = 'EMP001' AND r.employee_id = e.id
           AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date = plan.d) AS "該日已有打卡"
FROM plan ORDER BY plan.d;

-- 「該日已有打卡」若不是 0，第 2 段會把那天的打卡清掉再寫。
-- 不想動到真實資料的話，就不要往下跑。


-- ════════════════ 2. 寫入 ════════════════

BEGIN;

WITH emp AS (SELECT id FROM attendance_employee WHERE employee_id = 'EMP001'),
cal AS (SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today),
pool AS (
    SELECT (cal.today - g)::date AS d,
           EXTRACT(ISODOW FROM (cal.today - g))::int AS dow
    FROM cal, generate_series(0, 27) g
),
free AS (
    SELECT d, dow FROM pool
    WHERE dow <= 5
      AND d NOT IN (SELECT date FROM attendance_holiday
                     WHERE name <> '測試用國定假日（示範資料）')
),
pick AS (
    SELECT
      (SELECT max(d) FROM free)                                        AS weekday1,
      (SELECT max(d) FROM free WHERE d < (SELECT max(d) FROM free))    AS weekday2,
      (SELECT max(d) FROM pool WHERE dow = 6)                          AS sat1,
      (SELECT max(d) FROM pool WHERE dow = 6
        AND d < (SELECT max(d) FROM pool WHERE dow = 6))               AS sat2,
      (SELECT max(d) FROM pool WHERE dow = 7)                          AS sun1
),
plan(d, approve, make_holiday) AS (
            SELECT weekday1, true,  false FROM pick
  UNION ALL SELECT weekday2, true,  true  FROM pick
  UNION ALL SELECT sat1,     true,  false FROM pick
  UNION ALL SELECT sun1,     true,  false FROM pick
  UNION ALL SELECT sat2,     false, false FROM pick
),
-- 先清掉那幾天的既有打卡，免得跟新寫的混在一起
wipe AS (
    DELETE FROM attendance_attendancerecord r USING emp
     WHERE r.employee_id = emp.id
       AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date IN (SELECT d FROM plan)
    RETURNING r.id
),
wipe_ot AS (
    DELETE FROM attendance_overtimerequest o USING emp
     WHERE o.employee_id = emp.id AND o.date IN (SELECT d FROM plan)
    RETURNING o.id
),
-- 四張打卡：09:00 / 12:00 / 13:00 / 20:00（台北時間，存進去是 UTC）
punches(kind, t) AS (
            SELECT 'clock_in',    TIME '09:00'
  UNION ALL SELECT 'break_start', TIME '12:00'
  UNION ALL SELECT 'break_end',   TIME '13:00'
  UNION ALL SELECT 'clock_out',   TIME '20:00'
)
INSERT INTO attendance_attendancerecord
    (employee_id, record_type, timestamp, latitude, longitude,
     is_valid, distance_meters, source)
SELECT emp.id, punches.kind,
       ((plan.d + punches.t) AT TIME ZONE 'Asia/Taipei'),
       0, 0, true, 0, 'manual'
FROM emp, plan, punches, (SELECT count(*) FROM wipe) _w, (SELECT count(*) FROM wipe_ot) _o;

-- 國定假日：第二個平日
WITH cal AS (SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today),
pool AS (
    SELECT (cal.today - g)::date AS d, EXTRACT(ISODOW FROM (cal.today - g))::int AS dow
    FROM cal, generate_series(0, 27) g
),
free AS (
    SELECT d FROM pool
    WHERE dow <= 5
      AND d NOT IN (SELECT date FROM attendance_holiday
                     WHERE name <> '測試用國定假日（示範資料）')
)
INSERT INTO attendance_holiday (date, name)
SELECT (SELECT max(d) FROM free WHERE d < (SELECT max(d) FROM free)),
       '測試用國定假日（示範資料）'
ON CONFLICT (date) DO UPDATE SET name = EXCLUDED.name;

-- 加班申請：四天核准，對照組那天不建。
-- day_class 只是申請當下的快照，計薪時系統會自己重新判定日別。
WITH emp AS (SELECT id FROM attendance_employee WHERE employee_id = 'EMP001'),
cal AS (SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today),
pool AS (
    SELECT (cal.today - g)::date AS d, EXTRACT(ISODOW FROM (cal.today - g))::int AS dow
    FROM cal, generate_series(0, 27) g
),
free AS (
    SELECT d FROM pool
    WHERE dow <= 5
      AND d NOT IN (SELECT date FROM attendance_holiday
                     WHERE name <> '測試用國定假日（示範資料）')
),
pick AS (
    SELECT
      (SELECT max(d) FROM free)                                     AS weekday1,
      (SELECT max(d) FROM free WHERE d < (SELECT max(d) FROM free)) AS weekday2,
      (SELECT max(d) FROM pool WHERE dow = 6)                       AS sat1,
      (SELECT max(d) FROM pool WHERE dow = 7)                       AS sun1
),
-- 平日只有超過 8 小時的 2 小時算加班；其餘日別整日 600 分鐘都是加班
plan(d, mins, cls) AS (
            SELECT weekday1, 120, '平日'      FROM pick
  UNION ALL SELECT weekday2, 600, '國定假日'  FROM pick
  UNION ALL SELECT sat1,     600, '休息日'    FROM pick
  UNION ALL SELECT sun1,     600, '例假'      FROM pick
)
INSERT INTO attendance_overtimerequest
    (employee_id, date, day_class, detected_minutes, minutes,
     status, source, requested_at, revision, processed_at)
SELECT emp.id, plan.d, plan.cls, plan.mins, plan.mins,
       'approved', 'admin', now(), 1, now()
FROM emp, plan;

COMMIT;


-- ════════════════ 3. 看結果 ════════════════
--
-- 金額請到網頁上看（薪資明細會逐日列出底薪／加班費）：
--     /dashboard/salary/<員工pk>/detail/?year=YYYY&month=MM
--     /dashboard/overtime/?year=YYYY&month=MM&show=all
--
-- 這裡只確認資料有進去：

SELECT o.date AS "日期", to_char(o.date, 'Dy') AS "星期",
       o.day_class AS "日別", o.minutes AS "核准分鐘", o.status AS "狀態"
FROM attendance_overtimerequest o
JOIN attendance_employee e ON e.id = o.employee_id
WHERE e.employee_id = 'EMP001'
  AND o.date >= (now() AT TIME ZONE 'Asia/Taipei')::date - 27
ORDER BY o.date;


-- ════════════════ 4. 清除（測完一定要跑）════════════════

BEGIN;

-- 只刪時間正好是 09:00 / 12:00 / 13:00 / 20:00 的那幾筆，
-- 不會碰到老闆自己補登在同一天的其他打卡
DELETE FROM attendance_attendancerecord r
USING attendance_employee e
WHERE e.employee_id = 'EMP001' AND r.employee_id = e.id
  AND r.source = 'manual'
  AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::time
      IN (TIME '09:00', TIME '12:00', TIME '13:00', TIME '20:00')
  AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date
      >= (now() AT TIME ZONE 'Asia/Taipei')::date - 27;

DELETE FROM attendance_overtimerequest o
USING attendance_employee e
WHERE e.employee_id = 'EMP001' AND o.employee_id = e.id
  AND o.source = 'admin'
  AND o.date >= (now() AT TIME ZONE 'Asia/Taipei')::date - 27;

DELETE FROM attendance_holiday WHERE name = '測試用國定假日（示範資料）';

COMMIT;
