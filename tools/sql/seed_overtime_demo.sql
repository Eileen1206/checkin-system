-- 加班測試資料（PostgreSQL）
--
-- 在 Railway 的資料庫 console 直接跑。EMP001 要換人就改每段最上面的
-- WHERE employee_id = 'EMP001'（三段都要改）。
--
-- ⚠ 分段執行，不要整個檔案一次貼。三段依序是「預覽 → 寫入 → 清除」，
--   一次跑完等於寫進去又立刻刪掉，什麼都不會留下。
--
-- 順序：1 預覽（確認日期）→ 2 寫入 → 開始測試 → 測完回來跑 3 清除
--
-- 已驗證：PostgreSQL 16，時區換算、重複執行的防護、清除都實際跑過。


-- ════════════════ 1. 預覽：看會塞哪幾天，不寫入 ════════════════

-- ── 共用：算出要塞哪幾天 ──────────────────────────────
WITH emp AS (
    SELECT id, COALESCE(work_start_time, TIME '09:00') AS start_t
    FROM attendance_employee
    WHERE employee_id = 'EMP001'
),
cal AS (SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today),
pool AS (
    SELECT (cal.today - g)::date AS d,
           EXTRACT(ISODOW FROM (cal.today - g))::int AS dow
    FROM cal, generate_series(0, 20) g
),
pick AS (
    SELECT
      (SELECT max(d) FROM pool WHERE dow <= 6) AS w1,
      (SELECT max(d) FROM pool
        WHERE dow <= 6 AND d < (SELECT max(d) FROM pool WHERE dow <= 6)) AS w2,
      (SELECT max(d) FROM pool, cal WHERE dow <= 6 AND d <= cal.today - 8) AS w3,
      (SELECT max(d) FROM pool WHERE dow = 7) AS s1
),
plan(d, out_t, note) AS (
            SELECT w1, TIME '20:00', '平日超時 2 小時（可立即申請）'   FROM pick
  UNION ALL SELECT w2, TIME '19:30', '平日超時 1.5 小時'              FROM pick
  UNION ALL SELECT w3, TIME '21:00', '平日超時 3 小時（需開窗補申請）' FROM pick
  UNION ALL SELECT s1, TIME '16:00', '例假出勤 6 小時（整日 ×2）'      FROM pick
)
SELECT plan.d AS "日期",
       to_char(plan.d, 'Dy') AS "星期",
       emp.start_t AS "上班",
       plan.out_t AS "下班",
       plan.note AS "用途",
       EXISTS (SELECT 1 FROM attendance_attendancerecord r
               WHERE r.employee_id = emp.id
                 AND (r."timestamp" AT TIME ZONE 'Asia/Taipei')::date = plan.d
              ) AS "當天已有打卡"
FROM plan, emp
WHERE plan.d IS NOT NULL
ORDER BY plan.d DESC;


-- ════════════════ 2. 寫入 ════════════════
-- 當天已有打卡的日子會整天跳過，不會蓋掉真實紀錄。
-- 重複執行是安全的，第二次會 INSERT 0。

WITH emp AS (
    SELECT id, COALESCE(work_start_time, TIME '09:00') AS start_t
    FROM attendance_employee
    WHERE employee_id = 'EMP001'
),
cal AS (SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today),
pool AS (
    SELECT (cal.today - g)::date AS d,
           EXTRACT(ISODOW FROM (cal.today - g))::int AS dow
    FROM cal, generate_series(0, 20) g
),
pick AS (
    SELECT
      (SELECT max(d) FROM pool WHERE dow <= 6) AS w1,
      (SELECT max(d) FROM pool
        WHERE dow <= 6 AND d < (SELECT max(d) FROM pool WHERE dow <= 6)) AS w2,
      (SELECT max(d) FROM pool, cal WHERE dow <= 6 AND d <= cal.today - 8) AS w3,
      (SELECT max(d) FROM pool WHERE dow = 7) AS s1
),
plan(d, out_t) AS (
            SELECT w1, TIME '20:00' FROM pick
  UNION ALL SELECT w2, TIME '19:30' FROM pick
  UNION ALL SELECT w3, TIME '21:00' FROM pick
  UNION ALL SELECT s1, TIME '16:00' FROM pick
)
INSERT INTO attendance_attendancerecord
    (employee_id, record_type, "timestamp",
     latitude, longitude, is_valid, distance_meters, source)
SELECT emp.id, p.kind,
       (plan.d + p.t) AT TIME ZONE 'Asia/Taipei',
       NULL, NULL, true, 0, 'admin'
FROM plan
CROSS JOIN emp
CROSS JOIN LATERAL (VALUES
    ('clock_in',    emp.start_t),
    ('break_start', TIME '12:00'),
    ('break_end',   TIME '13:00'),
    ('clock_out',   plan.out_t)
) AS p(kind, t)
WHERE plan.d IS NOT NULL
  -- 那天已經有打卡就整天跳過，不覆蓋真實紀錄
  AND NOT EXISTS (
      SELECT 1 FROM attendance_attendancerecord r
      WHERE r.employee_id = emp.id
        AND (r."timestamp" AT TIME ZONE 'Asia/Taipei')::date = plan.d
  );


-- ════════════════ 3. 清除 ════════════════
-- 只刪掉上一段建立的那 16 筆（員工＋類型＋精確到秒的時間＋source='admin' 四重比對）。

WITH emp AS (
    SELECT id, COALESCE(work_start_time, TIME '09:00') AS start_t
    FROM attendance_employee
    WHERE employee_id = 'EMP001'
),
cal AS (SELECT (now() AT TIME ZONE 'Asia/Taipei')::date AS today),
pool AS (
    SELECT (cal.today - g)::date AS d,
           EXTRACT(ISODOW FROM (cal.today - g))::int AS dow
    FROM cal, generate_series(0, 20) g
),
pick AS (
    SELECT
      (SELECT max(d) FROM pool WHERE dow <= 6) AS w1,
      (SELECT max(d) FROM pool
        WHERE dow <= 6 AND d < (SELECT max(d) FROM pool WHERE dow <= 6)) AS w2,
      (SELECT max(d) FROM pool, cal WHERE dow <= 6 AND d <= cal.today - 8) AS w3,
      (SELECT max(d) FROM pool WHERE dow = 7) AS s1
),
plan(d, out_t) AS (
            SELECT w1, TIME '20:00' FROM pick
  UNION ALL SELECT w2, TIME '19:30' FROM pick
  UNION ALL SELECT w3, TIME '21:00' FROM pick
  UNION ALL SELECT s1, TIME '16:00' FROM pick
),
mine AS (
    SELECT emp.id AS emp_id, p.kind,
           (plan.d + p.t) AT TIME ZONE 'Asia/Taipei' AS ts
    FROM plan
    CROSS JOIN emp
    CROSS JOIN LATERAL (VALUES
        ('clock_in',    emp.start_t),
        ('break_start', TIME '12:00'),
        ('break_end',   TIME '13:00'),
        ('clock_out',   plan.out_t)
    ) AS p(kind, t)
    WHERE plan.d IS NOT NULL
)
DELETE FROM attendance_attendancerecord r
USING mine
WHERE r.employee_id  = mine.emp_id
  AND r.record_type  = mine.kind
  AND r."timestamp"  = mine.ts
  AND r.source       = 'admin';

-- 測試時產生的加班申請（視情況執行）
DELETE FROM attendance_overtimerequest
 WHERE employee_id = (SELECT id FROM attendance_employee WHERE employee_id = 'EMP001');

-- 測試時開的補申請窗口（視情況執行）
DELETE FROM attendance_overtimefilingwindow
 WHERE year = EXTRACT(YEAR FROM now() AT TIME ZONE 'Asia/Taipei')::int
   AND month = EXTRACT(MONTH FROM now() AT TIME ZONE 'Asia/Taipei')::int;
