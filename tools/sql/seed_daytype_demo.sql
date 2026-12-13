-- 四種日別的加班費差異（PostgreSQL）— 員工 EMP001、2026 年 12 月
--
-- 塞五天，工時完全一樣（09:00–20:00，扣午休 1 小時＝10 小時），
-- 差別只有日別，用來看同樣的時數在不同日別值多少錢。時薪 200 的話：
--
--     12/11 五  平日              底薪 1,600 ＋ 加班   533 = 2,133
--     12/12 六  休息日            底薪     0 ＋ 加班 3,600 = 3,600
--     12/13 日  例假              底薪     0 ＋ 加班 4,000 = 4,000
--     12/10 四  國定假日          底薪     0 ＋ 加班 4,000 = 4,000
--     12/05 六  休息日（未核准）  底薪 2,000 ＋ 加班     0 = 2,000
--
-- 最後一列是對照組：同樣 10 小時，沒核准就只有 ×1。
-- 未核准不是不給錢，是沒有加成。
--
--
-- ══ 要改的只有兩個地方 ═══════════════════════════════════════════
--
--   員工：每段的 WHERE employee_id = 'EMP001'
--   日期：每段最上面那五行 DATE '2026-12-xx'
--
-- 日期可以自己換，只要符合：平日＝週一到週五、休息日＝週六、
-- 例假＝週日、國定假日＝任一個平日（那天會被標成國定假日）。
--
--
-- ══ 這支 SQL 會動到誰 ═══════════════════════════════════════════
--
--   打卡、加班申請：只有 EMP001，每條 DELETE / INSERT 都綁 employee_id。
--   這五天 EMP001 原本的打卡與加班申請會先清掉再寫（第 1 段會先讓你看）。
--
--   國定假日：attendance_holiday 沒有「屬於誰」的欄位，一天被標成國定
--   假日就是全體生效。實測過：其他員工就算那天有上班，只要沒有核准過
--   的加班申請，金額一毛都不會變（整日時數照 ×1 計入底薪，跟當平日算
--   一樣）；但那天會在加班審核頁被標成「無人申請」。第 4 段刪掉就還原。
--   第 1 段會告訴你那天有幾個人上班。
--
--
-- ══ 怎麼跑 ══════════════════════════════════════════════════════
--
-- ⚠ 一段一段跑，不要整個檔案一次貼 —— 一次跑完等於寫進去又立刻刪掉。
--      1 預覽 → 2 寫入 → 3 確認 → 看完網頁 → 4 清除
--
-- 已驗證：PostgreSQL 16。


-- ════════════════════════════════════════════════════════════════
-- 1. 預覽：確認這五天可以用，不寫入
-- ════════════════════════════════════════════════════════════════

SELECT
    p.d                                   AS "日期",
    to_char(p.d, 'Dy')                    AS "星期",
    p.kind                                AS "打算當成",
    CASE EXTRACT(ISODOW FROM p.d)::int
        WHEN 6 THEN '休息日' WHEN 7 THEN '例假' ELSE '平日' END
                                          AS "星期算出來是",
    (SELECT count(*) FROM attendance_attendancerecord r
      JOIN attendance_employee e ON e.id = r.employee_id
     WHERE e.employee_id = 'EMP001'
       AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date = p.d)
                                          AS "EMP001現有打卡",
    (SELECT count(*) FROM attendance_holiday h WHERE h.date = p.d)
                                          AS "已是國定假日",
    (SELECT count(DISTINCT r.employee_id) FROM attendance_attendancerecord r
      JOIN attendance_employee e ON e.id = r.employee_id
     WHERE e.employee_id <> 'EMP001'
       AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date = p.d)
                                          AS "其他員工有上班"
FROM (VALUES
    (DATE '2026-12-11', '平日'),
    (DATE '2026-12-10', '國定假日'),
    (DATE '2026-12-12', '休息日'),
    (DATE '2026-12-13', '例假'),
    (DATE '2026-12-05', '休息日（未核准）')
) AS p(d, kind)
ORDER BY p.d;

-- 看四件事：
--   「打算當成」與「星期算出來是」要相符（國定假日那列會是平日，正常）
--   「EMP001現有打卡」最好是 0，不是 0 的話那天的真實打卡會被蓋掉
--   「已是國定假日」要是 0，否則第 2 段會覆蓋掉真正的假日名稱
--   「其他員工有上班」是給你知道國定假日那天影響到誰，不是 0 也沒關係


-- ════════════════════════════════════════════════════════════════
-- 2. 寫入
-- ════════════════════════════════════════════════════════════════

BEGIN;

-- 2a. 清掉這五天 EMP001 原有的打卡與加班申請
DELETE FROM attendance_attendancerecord r
USING attendance_employee e
WHERE e.employee_id = 'EMP001'
  AND r.employee_id = e.id
  AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date IN
      (DATE '2026-12-11', DATE '2026-12-10', DATE '2026-12-12',
       DATE '2026-12-13', DATE '2026-12-05');

DELETE FROM attendance_overtimerequest o
USING attendance_employee e
WHERE e.employee_id = 'EMP001'
  AND o.employee_id = e.id
  AND o.date IN
      (DATE '2026-12-11', DATE '2026-12-10', DATE '2026-12-12',
       DATE '2026-12-13', DATE '2026-12-05');

-- 2b. 四張打卡 × 五天 = 20 筆。時間是台北時間，存進去會轉成 UTC。
INSERT INTO attendance_attendancerecord
    (employee_id, record_type, timestamp, latitude, longitude,
     is_valid, distance_meters, source)
SELECT e.id, t.kind, ((d.day + t.at) AT TIME ZONE 'Asia/Taipei'),
       0, 0, true, 0, 'manual'
FROM attendance_employee e,
     (VALUES (DATE '2026-12-11'), (DATE '2026-12-10'), (DATE '2026-12-12'),
             (DATE '2026-12-13'), (DATE '2026-12-05')) AS d(day),
     (VALUES ('clock_in',    TIME '09:00'),
             ('break_start', TIME '12:00'),
             ('break_end',   TIME '13:00'),
             ('clock_out',   TIME '20:00')) AS t(kind, at)
WHERE e.employee_id = 'EMP001';

-- 2c. 把 12/10 標成國定假日（全體生效，第 4 段會刪掉）
INSERT INTO attendance_holiday (date, name)
VALUES (DATE '2026-12-10', '測試用國定假日（示範資料）')
ON CONFLICT (date) DO UPDATE SET name = EXCLUDED.name;

-- 2d. 加班申請：四天核准，12/05 不建（那是對照組）。
--     平日只有超過 8 小時的 2 小時算加班（120 分）；
--     其餘日別整日 10 小時都是加班（600 分）。
--     day_class 只是申請當下的快照，計薪時系統會自己重新判定日別。
INSERT INTO attendance_overtimerequest
    (employee_id, date, day_class, detected_minutes, minutes,
     status, source, requested_at, revision, processed_at)
SELECT e.id, p.d, p.cls, p.mins, p.mins,
       'approved', 'admin', now(), 1, now()
FROM attendance_employee e,
     (VALUES (DATE '2026-12-11', '平日',     120),
             (DATE '2026-12-10', '國定假日', 600),
             (DATE '2026-12-12', '休息日',   600),
             (DATE '2026-12-13', '例假',     600)) AS p(d, cls, mins)
WHERE e.employee_id = 'EMP001';

COMMIT;


-- ════════════════════════════════════════════════════════════════
-- 3. 確認資料進去了
-- ════════════════════════════════════════════════════════════════
--
-- 金額到網頁上看（薪資明細會逐日列出底薪／加班費）：
--     /dashboard/salary/<員工pk>/detail/?year=2026&month=12
--     /dashboard/overtime/?year=2026&month=12&show=all

SELECT o.date AS "日期", to_char(o.date, 'Dy') AS "星期",
       o.day_class AS "日別", o.minutes AS "核准分鐘", o.status AS "狀態"
FROM attendance_overtimerequest o
JOIN attendance_employee e ON e.id = o.employee_id
WHERE e.employee_id = 'EMP001'
  AND o.date BETWEEN DATE '2026-12-01' AND DATE '2026-12-31'
ORDER BY o.date;


-- ════════════════════════════════════════════════════════════════
-- 4. 清除（看完一定要跑）
-- ════════════════════════════════════════════════════════════════

BEGIN;

-- 打卡：限定那五天、而且時間正好是 09:00 / 12:00 / 13:00 / 20:00。
-- 兩個條件缺一不可 —— 只看時間會掃掉其他日子裡剛好九點上班的真實補登。
DELETE FROM attendance_attendancerecord r
USING attendance_employee e
WHERE e.employee_id = 'EMP001'
  AND r.employee_id = e.id
  AND r.source = 'manual'
  AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::date IN
      (DATE '2026-12-11', DATE '2026-12-10', DATE '2026-12-12',
       DATE '2026-12-13', DATE '2026-12-05')
  AND (r.timestamp AT TIME ZONE 'Asia/Taipei')::time IN
      (TIME '09:00', TIME '12:00', TIME '13:00', TIME '20:00');

-- 加班申請：只刪那四天代登的，老闆真正代登過的其他申請不會被掃到
DELETE FROM attendance_overtimerequest o
USING attendance_employee e
WHERE e.employee_id = 'EMP001'
  AND o.employee_id = e.id
  AND o.source = 'admin'
  AND o.date IN
      (DATE '2026-12-11', DATE '2026-12-10', DATE '2026-12-12', DATE '2026-12-13');

-- 國定假日：只刪這個名字的，真正的國定假日不會動到
DELETE FROM attendance_holiday
WHERE name = '測試用國定假日（示範資料）';

COMMIT;
