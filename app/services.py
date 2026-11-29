"""展灯管理与借展交接核心业务规则。

时间单位：整数分钟。所有写库动作在单个函数内整体提交。
设计要点：
- 亮灯期间不逐分钟记账，熄灯时按整段区间、以集合方式给当时在柜的展品记一笔；
- 快进只结算“已到期”的展柜，不逐分钟推进，也不逐件读写展品；
- 更正只追加补差记录，原亮灯区间与原账都保留；
- 借展交接单：照片流式落盘期间不占数据库锁，落盘完成后才开
  BEGIN IMMEDIATE 短事务做校验与更新，因此一张慢传的照片不阻塞
  其他馆员移柜或签出已备好的单。
"""
from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import uuid


class ServiceError(Exception):
    """业务规则错误，直接展示给馆员。"""


# ---------------------------------------------------------------- 基础工具

def now(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT now_min FROM clock WHERE id = 1").fetchone()[0])


def _set_clock(conn: sqlite3.Connection, value: int) -> None:
    conn.execute("UPDATE clock SET now_min = ? WHERE id = 1", (value,))


def _get_exhibit(conn: sqlite3.Connection, exhibit_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM exhibit WHERE id = ?", (exhibit_id,)).fetchone()
    if row is None:
        raise ServiceError("展品不存在")
    return row


def _get_case(conn: sqlite3.Connection, case_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM display_case WHERE id = ?", (case_id,)).fetchone()
    if row is None:
        raise ServiceError("展柜不存在")
    return row


def _active_session(conn: sqlite3.Connection, case_id: int) -> sqlite3.Row | None:
    """进行中的亮灯记录：尚未结算（settled=0）。

    进行中时 end_min 为计划熄灯时刻（可能为 NULL=空柜），
    结算后 end_min 才是实际熄灯时刻。
    """
    return conn.execute(
        "SELECT * FROM light_session WHERE case_id = ? AND settled = 0",
        (case_id,),
    ).fetchone()


def _used_total(conn: sqlite3.Connection, exhibit_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(delta_lux_min), 0) FROM usage_record WHERE exhibit_id = ?",
        (exhibit_id,),
    ).fetchone()
    return int(row[0])


# ----------------------------------------------------- 集合式在柜时长与结算

_PRESENCE_SQL = """
WITH scope AS (
    SELECT id AS exhibit_id FROM exhibit WHERE case_id = :case_id
    UNION
    SELECT exhibit_id FROM movement WHERE case_id = :case_id
),
boundary AS (
    SELECT s.exhibit_id,
           COALESCE((SELECT at_min FROM movement m2
                     WHERE m2.exhibit_id = s.exhibit_id AND m2.at_min < :end
                     ORDER BY m2.at_min DESC, m2.id DESC LIMIT 1), -1) AS last_before,
           COALESCE((SELECT at_min FROM movement m3
                     WHERE m3.exhibit_id = s.exhibit_id AND m3.at_min > :end
                     ORDER BY m3.at_min ASC, m3.id ASC LIMIT 1), :end) AS next_at
    FROM scope s
),
events AS (
    SELECT exhibit_id, last_before AS at_min FROM boundary
    UNION
    SELECT exhibit_id, next_at      FROM boundary
    UNION
    SELECT exhibit_id, at_min FROM movement
    WHERE exhibit_id IN (SELECT exhibit_id FROM boundary)
),
spans AS (
    SELECT e.exhibit_id,
           e.at_min AS span_start,
           LEAD(e.at_min) OVER (PARTITION BY e.exhibit_id ORDER BY e.at_min) AS span_end,
           (SELECT m4.case_id FROM movement m4
            WHERE m4.exhibit_id = e.exhibit_id AND m4.at_min <= e.at_min
            ORDER BY m4.at_min DESC, m4.id DESC LIMIT 1) AS case_at_start
    FROM events e
)
SELECT exhibit_id,
       SUM(MAX(0, MIN(span_end, :end) - MAX(span_start, :start))) AS present_minutes
FROM spans
WHERE span_end IS NOT NULL
  AND case_at_start = :case_id
  AND span_start < :end AND span_end > :start
GROUP BY exhibit_id
HAVING present_minutes > 0
"""


def _presence_rows(conn: sqlite3.Connection, case_id: int,
                   start: int, end: int) -> list[sqlite3.Row]:
    """集合查询：[start, end) 内该柜各展品的在柜分钟（含移柜切分）。"""
    return conn.execute(
        _PRESENCE_SQL,
        {"case_id": case_id, "start": start, "end": end},
    ).fetchall()


def _bill_session(conn: sqlite3.Connection, session: sqlite3.Row,
                  end_min: int, correction_id: int | None = None) -> None:
    """按 [start_min, end_min) 整段结算：集合查询在柜展品，各记一笔总账。"""
    present = _presence_rows(
        conn, session["case_id"], session["start_min"], end_min
    )
    if not present:
        return
    lux = session["lux"]
    at = now(conn)
    conn.executemany(
        """
        INSERT INTO usage_record
            (session_id, exhibit_id, present_minutes, lux,
             delta_lux_min, correction_id, at_min)
        VALUES (:session_id, :exhibit_id, :minutes, :lux,
                :minutes * :lux, :correction_id, :at)
        """,
        [
            {
                "session_id": session["id"],
                "exhibit_id": r["exhibit_id"],
                "minutes": int(r["present_minutes"]),
                "lux": lux,
                "correction_id": correction_id,
                "at": at,
            }
            for r in present
        ],
    )
    # 批量重算受光展品的累计用量，不逐件读写
    conn.execute(
        """
        UPDATE exhibit
           SET used_total = (
               SELECT COALESCE(SUM(u.delta_lux_min), 0)
               FROM usage_record u
               WHERE u.exhibit_id = exhibit.id
           )
         WHERE id IN (SELECT exhibit_id FROM usage_record WHERE session_id = ?)
        """,
        (session["id"],),
    )


def _end_session(conn: sqlite3.Connection, session: sqlite3.Row,
                 end_min: int, reason: str, auto: bool) -> None:
    _bill_session(conn, session, end_min)
    conn.execute(
        "UPDATE light_session SET end_min = ?, end_reason = ?, "
        "auto_ended = ?, settled = 1 WHERE id = ?",
        (end_min, reason, 1 if auto else 0, session["id"]),
    )


# ------------------------------------------------------- 熄灯时刻（集合计算）

def _deadline_for_lit_case(conn: sqlite3.Connection, case_id: int,
                           lux: int) -> int | None:
    """依据当前各展品余量，算出该亮灯柜的熄灯时刻；空柜返回 None。"""
    t = now(conn)
    rows = conn.execute(
        """
        SELECT e.id, e.used_total AS used, e.limit_lux_min
          FROM exhibit e
         WHERE e.case_id = ?
        """,
        (case_id,),
    ).fetchall()
    if not rows:
        return None
    candidates = [
        t + max(0, (r["limit_lux_min"] - int(r["used"])) // lux)
        for r in rows
    ]
    return min(candidates)


def _recalc_lit_case(conn: sqlite3.Connection, case_id: int,
                     reason_prefix: str) -> None:
    """移柜/更正后重算某个亮灯柜的熄灯时刻；撑不到下一分钟立即熄灯。

    reason_prefix 用于说明触发原因（移柜 / 更正）。
    """
    session = _active_session(conn, case_id)
    if session is None:
        return
    t = now(conn)
    deadline = _deadline_for_lit_case(conn, case_id, session["lux"])
    if deadline is None:
        # 柜已空：没有在柜展品，不再有自动熄灯时刻
        conn.execute(
            "UPDATE light_session SET auto_ended = 0, end_min = NULL, end_reason = NULL "
            "WHERE id = ?",
            (session["id"],),
        )
        return
    if deadline <= t:
        # 余量撑不到下一分钟的展品名（remaining < lux）
        tight = conn.execute(
            """
            SELECT e.name
              FROM exhibit e
             WHERE e.case_id = ?
               AND (e.limit_lux_min - e.used_total) < ?
            """,
            (case_id, session["lux"]),
        ).fetchall()
        reason = reason_prefix + "触发熄灯：" + "、".join(r["name"] for r in tight)
        _end_session(conn, session, t, reason, auto=True)
        return
    # 按当前在柜展品的现余量整体重算：移入/上调照度会收紧，
    # 移出/下调照度会放松，期限直接采用重算结果
    conn.execute(
        "UPDATE light_session SET end_min = ?, auto_ended = 1 WHERE id = ?",
        (deadline, session["id"]),
    )


# --------------------------------------------------------------- 基础档案

def create_case(conn: sqlite3.Connection, name: str) -> int:
    name = name.strip()
    if not name:
        raise ServiceError("展柜名称不能为空")
    try:
        cur = conn.execute("INSERT INTO display_case(name) VALUES (?)", (name,))
        conn.commit()
    except sqlite3.IntegrityError:
        raise ServiceError("展柜名称已存在")
    return int(cur.lastrowid)


def create_exhibit(conn: sqlite3.Connection, name: str,
                   limit_lux_min: int, case_id: int | None) -> int:
    name = name.strip()
    if not name:
        raise ServiceError("展品名称不能为空")
    if limit_lux_min is None or limit_lux_min <= 0:
        raise ServiceError("累计曝光上限必须是正整数（勒克斯·分钟）")
    if case_id is not None:
        _get_case(conn, case_id)
    t = now(conn)
    try:
        cur = conn.execute(
            "INSERT INTO exhibit(name, limit_lux_min, case_id) VALUES (?, ?, ?)",
            (name, limit_lux_min, case_id),
        )
    except sqlite3.IntegrityError:
        raise ServiceError("展品名称已存在")
    exhibit_id = int(cur.lastrowid)
    if case_id is not None:
        conn.execute(
            "INSERT INTO movement(exhibit_id, case_id, at_min) VALUES (?, ?, ?)",
            (exhibit_id, case_id, t),
        )
        _recalc_lit_case(conn, case_id, "展品入柜")
    conn.commit()
    return exhibit_id


def move_exhibit(conn: sqlite3.Connection, exhibit_id: int,
                 target_case_id: int | None) -> None:
    """把展品移入展柜或移出（target_case_id=None）。移柜不改写历史灯账。

    借出中（存在已签出未归还的交接单）的展品拒绝入柜，
    须凭该单登记归还后才放行。
    """
    exhibit = _get_exhibit(conn, exhibit_id)
    if target_case_id is not None:
        _get_case(conn, target_case_id)
        loan = active_loan(conn, exhibit_id)
        if loan is not None:
            raise ServiceError(
                f"展品借出中（交接单 #{loan['id']}），凭该单登记归还后才能入柜"
            )
    if exhibit["case_id"] == target_case_id:
        raise ServiceError("展品已在该位置，无需移动")
    t = now(conn)
    source_case_id = exhibit["case_id"]
    conn.execute(
        "UPDATE exhibit SET case_id = ? WHERE id = ?",
        (target_case_id, exhibit_id),
    )
    conn.execute(
        "INSERT INTO movement(exhibit_id, case_id, at_min) VALUES (?, ?, ?)",
        (exhibit_id, target_case_id, t),
    )
    # 源柜若亮着：已走的不追账，仅按剩余展品重算熄灯时刻
    if source_case_id is not None:
        _recalc_lit_case(conn, source_case_id, "展品移出")
    # 目标柜若亮着：新展品的余量可能更快触顶
    if target_case_id is not None:
        _recalc_lit_case(conn, target_case_id, "展品入柜")
    conn.commit()


# ------------------------------------------------------------- 开关灯/快进

def turn_on(conn: sqlite3.Connection, case_id: int, lux: int) -> None:
    _get_case(conn, case_id)
    if lux is None or lux <= 0:
        raise ServiceError("照度必须是正整数（勒克斯）")
    if _active_session(conn, case_id) is not None:
        raise ServiceError("该展柜已在亮灯中")
    t = now(conn)
    cur = conn.execute(
        "INSERT INTO light_session(case_id, lux, start_min, auto_ended) "
        "VALUES (?, ?, ?, 0)",
        (case_id, lux, t),
    )
    session = conn.execute(
        "SELECT * FROM light_session WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    deadline = _deadline_for_lit_case(conn, case_id, lux)
    if deadline is None:
        # 空柜：无在柜展品，不会自动熄灯
        pass
    elif deadline <= t:
        # 现柜有展品的余量撑不到下一分钟：立即熄灯，零分钟、零记账
        tight = conn.execute(
            """
            SELECT e.name
              FROM exhibit e
             WHERE e.case_id = ?
               AND (e.limit_lux_min - e.used_total) < ?
            """,
            (case_id, lux),
        ).fetchall()
        reason = "开灯即熄灯：" + "、".join(r["name"] for r in tight)
        _end_session(conn, session, t, reason, auto=True)
    else:
        conn.execute(
            "UPDATE light_session SET end_min = ?, auto_ended = 1 WHERE id = ?",
            (deadline, session["id"]),
        )
    conn.commit()


def turn_off(conn: sqlite3.Connection, case_id: int) -> None:
    session = _active_session(conn, case_id)
    if session is None:
        raise ServiceError("该展柜当前未亮灯")
    t = now(conn)
    _end_session(conn, session, t, "手动关灯", auto=False)
    conn.commit()


def _settle_due_cases(conn: sqlite3.Connection, target_time: int) -> int:
    """快进到期结算：只动已到期的柜，按集合读写，返回结算柜数。"""
    due = conn.execute(
        "SELECT * FROM light_session "
        "WHERE settled = 0 AND auto_ended = 1 AND end_min <= ?",
        (target_time,),
    ).fetchall()
    for session in due:
        end_min = int(session["end_min"])
        # 一次集合查询拿到各展品在本段的实际在柜分钟，原因与记账共用，不逐件读写
        present = _presence_rows(
            conn, session["case_id"], session["start_min"], end_min
        )
        if not present:
            # 到期前展品已全部移走：无账可记，正常熄灯
            _end_session(conn, session, end_min, "展柜已搬空，自动熄灯", auto=True)
            continue
        ids = [r["exhibit_id"] for r in present]
        placeholders = ",".join("?" * len(ids))
        remaining = {
            r["id"]: int(r["limit_lux_min"]) - int(r["used_total"])
            for r in conn.execute(
                f"SELECT id, limit_lux_min, used_total FROM exhibit "
                f"WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
        }
        minutes_map = {r["exhibit_id"]: int(r["present_minutes"]) for r in present}
        triggers = [
            eid for eid in ids
            if remaining[eid] - minutes_map[eid] * int(session["lux"]) <= 0
        ]
        if triggers:
            name_ids = triggers
        else:
            # 兜底：取本段后余量最少的在柜展品（整数分钟边界下可能仍有正余量）
            name_ids = [min(
                ids,
                key=lambda eid: remaining[eid]
                - minutes_map[eid] * int(session["lux"]),
            )]
        placeholders2 = ",".join("?" * len(name_ids))
        names = [
            r["name"] for r in conn.execute(
                f"SELECT name FROM exhibit WHERE id IN ({placeholders2})",
                name_ids,
            ).fetchall()
        ]
        reason = "照度上限自动熄灯：" + "、".join(names)
        _end_session(conn, session, end_min, reason, auto=True)
    return len(due)


def advance_clock(conn: sqlite3.Connection, minutes: int) -> int:
    """快进演练时钟：只结算到期柜；跨过熄灯时刻也只记实际亮灯的分钟。"""
    if minutes is None or minutes <= 0:
        raise ServiceError("快进分钟数必须是正整数")
    t = now(conn)
    target = t + minutes
    settled = _settle_due_cases(conn, target)
    _set_clock(conn, target)
    conn.commit()
    return settled


# ----------------------------------------------------------------- 更正

def correct_session(conn: sqlite3.Connection, session_id: int,
                    new_lux: int) -> None:
    """更正已结束亮灯记录：保留原区间，按原在柜时间 × 照度差补记用量。"""
    session = conn.execute(
        "SELECT * FROM light_session WHERE id = ?", (session_id,)
    ).fetchone()
    if session is None:
        raise ServiceError("亮灯记录不存在")
    if session["settled"] == 0:
        raise ServiceError("只能更正已结束的亮灯记录")
    if new_lux is None or new_lux <= 0:
        raise ServiceError("更正照度必须是正整数（勒克斯）")
    old_lux = int(session["lux"])
    if new_lux == old_lux:
        raise ServiceError("新照度与原照度相同，无需更正")
    t = now(conn)
    cur = conn.execute(
        "INSERT INTO correction(session_id, old_lux, new_lux, at_min) "
        "VALUES (?, ?, ?, ?)",
        (session_id, old_lux, new_lux, t),
    )
    correction_id = int(cur.lastrowid)
    # 原账保留，按原在柜时间与照度差整体补记一笔（可为负值）
    conn.execute(
        """
        INSERT INTO usage_record
            (session_id, exhibit_id, present_minutes, lux,
             delta_lux_min, correction_id, at_min)
        SELECT session_id, exhibit_id, present_minutes, :new_lux,
               present_minutes * (:new_lux - :old_lux), :cid, :at
          FROM usage_record
         WHERE session_id = :sid AND correction_id IS NULL
        """,
        {
            "new_lux": new_lux,
            "old_lux": old_lux,
            "cid": correction_id,
            "at": t,
            "sid": session_id,
        },
    )
    conn.execute("UPDATE light_session SET lux = ? WHERE id = ?",
                 (new_lux, session_id))
    # 批量重算受光展品现累计用量
    conn.execute(
        """
        UPDATE exhibit
           SET used_total = (
               SELECT COALESCE(SUM(u.delta_lux_min), 0)
               FROM usage_record u
               WHERE u.exhibit_id = exhibit.id
           )
         WHERE id IN (SELECT exhibit_id FROM usage_record WHERE correction_id = ?)
        """,
        (correction_id,),
    )
    # 重算受光展品“现柜”的熄灯时刻；已熄灯的柜保持关闭
    affected_cases = conn.execute(
        """
        SELECT DISTINCT e.case_id FROM exhibit e
         WHERE e.case_id IS NOT NULL
           AND e.id IN (SELECT exhibit_id FROM usage_record
                        WHERE correction_id = ?)
        """,
        (correction_id,),
    ).fetchall()
    for row in affected_cases:
        _recalc_lit_case(conn, row["case_id"], "照度更正")
    conn.commit()


# ----------------------------------------------------------------- 看板数据

def dashboard(conn: sqlite3.Connection) -> dict:
    t = now(conn)
    cases = conn.execute(
        """
        SELECT c.*,
               s.id AS session_id, s.lux, s.start_min,
               s.end_min AS auto_end_min,
               (SELECT COUNT(*) FROM exhibit e WHERE e.case_id = c.id) AS exhibit_count
          FROM display_case c
          LEFT JOIN light_session s
            ON s.case_id = c.id AND s.settled = 0
         ORDER BY c.id
        """
    ).fetchall()
    exhibits = conn.execute(
        """
        SELECT e.*, c.name AS case_name,
               COALESCE((SELECT SUM(delta_lux_min) FROM usage_record u
                         WHERE u.exhibit_id = e.id), 0) AS used
          FROM exhibit e
          LEFT JOIN display_case c ON c.id = e.case_id
         ORDER BY e.id
        """
    ).fetchall()
    sessions = conn.execute(
        """
        SELECT s.*, c.name AS case_name
          FROM light_session s
          JOIN display_case c ON c.id = s.case_id
         ORDER BY s.id DESC
         LIMIT 20
        """
    ).fetchall()
    return {"now": t, "cases": cases, "exhibits": exhibits, "sessions": sessions}


def session_usages(conn: sqlite3.Connection, session_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT u.*, e.name AS exhibit_name,
               CASE WHEN u.correction_id IS NULL THEN '原始记账' ELSE '更正补差' END AS kind
          FROM usage_record u
          JOIN exhibit e ON e.id = u.exhibit_id
         WHERE u.session_id = ?
         ORDER BY u.id
        """,
        (session_id,),
    ).fetchall()


# =====================================================================
# 借展交接状况单
#
# 状态机：draft（草稿，可改内容/换照）→ signed（借出中，内容与原片冻结）
#         → returned（已归还，冻结内容保留可查）。
# 并发约定：上传流式落盘（可能很慢）时不持有任何数据库事务；落盘完成后
# 才进入 BEGIN IMMEDIATE 短事务复检状态并更新行，因此慢传不阻塞他人。
# =====================================================================

MAX_PHOTO_BYTES = 64 * 1024 * 1024          # 照片上限 64 MiB
_CHUNK = 1024 * 1024                        # 流式读写分块 1 MiB


def _begin_immediate(conn: sqlite3.Connection) -> None:
    """进入立即写事务：后续读到的行在事务提交前不会被他人改动。"""
    conn.execute("BEGIN IMMEDIATE")


def _get_slip(conn: sqlite3.Connection, slip_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM loan_slip WHERE id = ?", (slip_id,)
    ).fetchone()
    if row is None:
        raise ServiceError("交接单不存在")
    return row


def active_loan(conn: sqlite3.Connection,
                exhibit_id: int) -> sqlite3.Row | None:
    """展品当前有效的借出单（已签出未归还）；没有则 None。"""
    return conn.execute(
        "SELECT * FROM loan_slip WHERE exhibit_id = ? AND status = 'signed'",
        (exhibit_id,),
    ).fetchone()


def _ensure_dir(photos_dir: str) -> None:
    os.makedirs(photos_dir, exist_ok=True)


def _save_upload(stream, photos_dir: str) -> tuple[str, str, int]:
    """把上传流分块写入临时文件，边写边算 SHA-256；超上限即中止并清理。

    全程不触碰数据库（慢传阶段不占锁）。返回 (临时路径, 哈希, 字节数)。
    任何失败都保证不留下残件，也不会动到上一张完整照片。
    """
    tmp_path = os.path.join(photos_dir, f"up_{uuid.uuid4().hex}.part")
    sha = hashlib.sha256()
    nbytes = 0
    try:
        with open(tmp_path, "wb") as f:
            while True:
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                nbytes += len(chunk)
                if nbytes > MAX_PHOTO_BYTES:
                    raise ServiceError("照片超过 64 MiB 上限，未保存")
                sha.update(chunk)
                f.write(chunk)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    if nbytes == 0:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise ServiceError("照片不能为空")
    return tmp_path, sha.hexdigest(), nbytes


def _publish(tmp_path: str, photos_dir: str) -> tuple[str, str]:
    """把临时文件原子改名入库管文件名，返回 (文件名, 完整路径)。"""
    name = f"p_{uuid.uuid4().hex}.bin"
    path = os.path.join(photos_dir, name)
    try:
        os.replace(tmp_path, path)      # 同目录原子改名
    except BaseException:
        _drop_file(photos_dir, os.path.basename(tmp_path))
        raise
    return name, path


def _freeze_photo(src_path: str, dst_path: str) -> None:
    """签出时冻结当时的原片：优先硬链（同目录、原子、零拷贝），
    个别文件系统不支持硬链时退化为分块拷贝（不整张读入内存）。"""
    if os.path.exists(dst_path):
        os.unlink(dst_path)             # 防御：同一单只会签出一次
    try:
        os.link(src_path, dst_path)
        return
    except OSError:
        pass
    with open(src_path, "rb") as r, open(dst_path, "wb") as w:
        shutil.copyfileobj(r, w, _CHUNK)
        w.flush()
        os.fsync(w.fileno())


def _drop_file(photos_dir: str, name: str | None) -> None:
    """尽力删除照片文件；失败只留孤儿文件，不影响一致性。"""
    if not name:
        return
    try:
        os.unlink(os.path.join(photos_dir, name))
    except OSError:
        pass


def create_slip(conn: sqlite3.Connection, photos_dir: str, exhibit_id: int,
                receiver: str, condition_txt: str, stream,
                orig_name: str, mime: str) -> int:
    """给柜外展品开借展交接单：接收方 + 状况 + 一张照片（必传）。"""
    exhibit = _get_exhibit(conn, exhibit_id)
    receiver = (receiver or "").strip()
    condition_txt = (condition_txt or "").strip()
    if not receiver:
        raise ServiceError("请填写接收方")
    if not condition_txt:
        raise ServiceError("请填写状况说明")
    if exhibit["case_id"] is not None:
        raise ServiceError("展品在柜，借展交接单只能给柜外展品开")
    if stream is None:
        raise ServiceError("请上传一张照片")
    _ensure_dir(photos_dir)
    # 先流式落盘（慢，不占库锁），再进短事务复检并建行
    tmp_path, sha, nbytes = _save_upload(stream, photos_dir)
    name, _path = _publish(tmp_path, photos_dir)
    try:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT case_id FROM exhibit WHERE id = ?", (exhibit_id,)
        ).fetchone()
        if row is None:
            raise ServiceError("展品不存在")
        if row["case_id"] is not None:
            raise ServiceError("上传期间展品已入柜，开单取消")
        t = now(conn)
        cur = conn.execute(
            """
            INSERT INTO loan_slip
                (exhibit_id, receiver, condition_txt, status,
                 photo_path, photo_sha256, photo_bytes, photo_name, photo_mime,
                 photo_version, created_at_min)
            VALUES (?, ?, ?, 'draft', ?, ?, ?, ?, ?, 1, ?)
            """,
            (exhibit_id, receiver, condition_txt, name, sha, nbytes,
             orig_name, mime, t),
        )
        conn.commit()
        return int(cur.lastrowid)
    except BaseException:
        conn.rollback()
        _drop_file(photos_dir, name)
        raise


def update_slip(conn: sqlite3.Connection, slip_id: int,
                receiver: str, condition_txt: str) -> None:
    """修改草稿单的接收方/状况；已签出的单不可再改。"""
    _get_slip(conn, slip_id)
    receiver = (receiver or "").strip()
    condition_txt = (condition_txt or "").strip()
    if not receiver:
        raise ServiceError("请填写接收方")
    if not condition_txt:
        raise ServiceError("请填写状况说明")
    cur = conn.execute(
        "UPDATE loan_slip SET receiver = ?, condition_txt = ? "
        "WHERE id = ? AND status = 'draft'",
        (receiver, condition_txt, slip_id),
    )
    conn.commit()
    if cur.rowcount == 0:
        raise ServiceError("单据已签出，不能再修改")


def replace_photo(conn: sqlite3.Connection, photos_dir: str, slip_id: int,
                  stream, orig_name: str, mime: str) -> None:
    """换照：新照片完整落盘并提交后才替换指针；失败保留上一张完整照片。

    迟到的换照（上传完成后单据已签出）会被拒绝并清理新文件，
    已签出的单不会被改动。
    """
    if stream is None:
        raise ServiceError("请选择要上传的照片")
    slip = _get_slip(conn, slip_id)
    if slip["status"] != "draft":
        raise ServiceError("单据已签出，不能再换照")
    _ensure_dir(photos_dir)
    tmp_path, sha, nbytes = _save_upload(stream, photos_dir)   # 慢传不占锁
    name, _path = _publish(tmp_path, photos_dir)
    old_name = None
    try:
        _begin_immediate(conn)
        row = conn.execute(
            "SELECT status, photo_path FROM loan_slip WHERE id = ?", (slip_id,)
        ).fetchone()
        if row is None:
            raise ServiceError("交接单不存在")
        if row["status"] != "draft":
            raise ServiceError("单据已签出，迟到的换照无效")
        old_name = row["photo_path"]
        conn.execute(
            """
            UPDATE loan_slip
               SET photo_path = ?, photo_sha256 = ?, photo_bytes = ?,
                   photo_name = ?, photo_mime = ?,
                   photo_version = photo_version + 1
             WHERE id = ?
            """,
            (name, sha, nbytes, orig_name, mime, slip_id),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        _drop_file(photos_dir, name)
        raise
    # 提交成功后再删旧文件；删失败只留孤儿文件，不影响一致性
    if old_name != name:
        _drop_file(photos_dir, old_name)


def preview_slip(conn: sqlite3.Connection, slip_id: int) -> None:
    """确认预览：把当前照片哈希记为预览基准，供签出时比对“照片已换”。"""
    _get_slip(conn, slip_id)
    cur = conn.execute(
        "UPDATE loan_slip SET preview_photo_sha256 = photo_sha256 "
        "WHERE id = ? AND status = 'draft' AND photo_sha256 IS NOT NULL",
        (slip_id,),
    )
    conn.commit()
    if cur.rowcount == 0:
        raise ServiceError("单据不在草稿状态或缺少照片，无法预览")


def sign_slip(conn: sqlite3.Connection, photos_dir: str, slip_id: int) -> None:
    """签出：在一个短事务内完成全部校验并冻结内容与原片。

    拒绝情形：未预览、预览后照片已换、展品已入柜、展品仍在借出。
    """
    _begin_immediate(conn)
    try:
        slip = conn.execute(
            "SELECT * FROM loan_slip WHERE id = ?", (slip_id,)
        ).fetchone()
        if slip is None:
            raise ServiceError("交接单不存在")
        if slip["status"] != "draft":
            raise ServiceError("单据已签出或已归还")
        if not slip["photo_sha256"]:
            raise ServiceError("单据缺照片，不能签出")
        if slip["preview_photo_sha256"] is None:
            raise ServiceError("请先预览完整单据再签出")
        if slip["preview_photo_sha256"] != slip["photo_sha256"]:
            raise ServiceError("照片已换，请重新预览后再签出")
        exhibit = conn.execute(
            "SELECT * FROM exhibit WHERE id = ?", (slip["exhibit_id"],)
        ).fetchone()
        if exhibit["case_id"] is not None:
            raise ServiceError("展品已入柜，拒绝签出")
        other = conn.execute(
            "SELECT id FROM loan_slip "
            "WHERE exhibit_id = ? AND status = 'signed' AND id <> ?",
            (slip["exhibit_id"], slip_id),
        ).fetchone()
        if other is not None:
            raise ServiceError(
                f"展品仍在借出中（交接单 #{other['id']}），拒绝签出"
            )
        # 冻结当时的原片（与行更新同一事务；失败整体回滚）
        signed_name = f"signed_{slip_id}.bin"
        src = os.path.join(photos_dir, slip["photo_path"])
        dst = os.path.join(photos_dir, signed_name)
        try:
            _freeze_photo(src, dst)
        except OSError:
            _drop_file(photos_dir, signed_name)
            raise ServiceError("照片文件缺失，无法签出")
        t = now(conn)
        conn.execute(
            """
            UPDATE loan_slip
               SET status = 'signed',
                   signed_receiver = receiver,
                   signed_condition = condition_txt,
                   signed_photo_path = ?, signed_photo_sha256 = photo_sha256,
                   signed_photo_bytes = photo_bytes,
                   signed_photo_name = photo_name,
                   signed_photo_mime = photo_mime,
                   signed_at_min = ?
             WHERE id = ?
            """,
            (signed_name, t, slip_id),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def return_slip(conn: sqlite3.Connection, slip_id: int) -> None:
    """凭单登记归还：只认“已签出未归还”的该单本身。

    重报旧单（已归还的单）直接拒绝，不会解除展品后来新的借出。
    """
    _begin_immediate(conn)
    try:
        slip = conn.execute(
            "SELECT status FROM loan_slip WHERE id = ?", (slip_id,)
        ).fetchone()
        if slip is None:
            raise ServiceError("交接单不存在")
        if slip["status"] == "draft":
            raise ServiceError("单据尚未签出，不能登记归还")
        if slip["status"] == "returned":
            raise ServiceError("该单已登记过归还；重报旧单不能解除后来的借出")
        conn.execute(
            "UPDATE loan_slip SET status = 'returned', returned_at_min = ? "
            "WHERE id = ?",
            (now(conn), slip_id),
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def get_slip_detail(conn: sqlite3.Connection, slip_id: int) -> dict:
    """单号查询：单据 + 展品 + 预览/借出状态，供详情页与下载路由使用。"""
    slip = _get_slip(conn, slip_id)
    exhibit = _get_exhibit(conn, slip["exhibit_id"])
    active = active_loan(conn, slip["exhibit_id"])
    preview_ok = (
        slip["status"] == "draft"
        and slip["preview_photo_sha256"] is not None
        and slip["preview_photo_sha256"] == slip["photo_sha256"]
    )
    photo_changed = (
        slip["status"] == "draft"
        and slip["preview_photo_sha256"] is not None
        and slip["preview_photo_sha256"] != slip["photo_sha256"]
    )
    return {
        "slip": slip,
        "exhibit": exhibit,
        "active_loan": active,
        "preview_ok": preview_ok,
        "photo_changed": photo_changed,
    }


def loan_board(conn: sqlite3.Connection) -> dict:
    """借展页数据：柜外展品（供开单）与全部交接单（新→旧）。"""
    out_exhibits = conn.execute(
        """
        SELECT e.*,
               (SELECT COUNT(*) FROM loan_slip s
                 WHERE s.exhibit_id = e.id AND s.status = 'signed') AS on_loan
          FROM exhibit e
         WHERE e.case_id IS NULL
         ORDER BY e.id
        """
    ).fetchall()
    slips = conn.execute(
        """
        SELECT s.*, e.name AS exhibit_name
          FROM loan_slip s
          JOIN exhibit e ON e.id = s.exhibit_id
         ORDER BY s.id DESC
        """
    ).fetchall()
    return {"out_exhibits": out_exhibits, "slips": slips}
