"""Transactional SQLite persistence. Every account and event belongs to a task."""
from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
import threading
from pathlib import Path


RETRY_LOG_TYPES = ("start_retry", "recovery_retry")
RECOVERY_END_EVENTS = {
    "history_replayed": "resolved_at_ms",
    "ready": "resolved_at_ms",
    "restored": "resolved_at_ms",
    "paused": "interrupted_at_ms",
    "stopped": "interrupted_at_ms",
    "force_stopped": "interrupted_at_ms",
    "error": "interrupted_at_ms",
}
RECOVERY_TYPES = RETRY_LOG_TYPES + tuple(RECOVERY_END_EVENTS)
RECOVERY_TYPES_SQL = ", ".join("?" for _ in RECOVERY_TYPES)
RECOVERY_END_TYPES_SQL = ", ".join("?" for _ in RECOVERY_END_EVENTS)


def dumps(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class Store:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.wecom_webhook_path = path.with_name("wecom-webhook")
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, document TEXT NOT NULL, state TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_folders (
                id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE
            );
            CREATE TABLE IF NOT EXISTS task_folder_memberships (
                task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
                folder_id TEXT NOT NULL REFERENCES task_folders(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS task_folder_memberships_folder ON task_folder_memberships(folder_id);
            CREATE TABLE IF NOT EXISTS strategies (
                id TEXT NOT NULL, version INTEGER NOT NULL, document TEXT NOT NULL,
                PRIMARY KEY (id, version)
            );
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                time_ms INTEGER NOT NULL, type TEXT NOT NULL,
                message TEXT NOT NULL, data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS logs_task ON logs(task_id, id);
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS candles (
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                open_time_ms INTEGER NOT NULL, document TEXT NOT NULL,
                PRIMARY KEY(task_id,open_time_ms)
            );
            CREATE TABLE IF NOT EXISTS equity_points (
                task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                time_s INTEGER NOT NULL,
                equity REAL NOT NULL,
                PRIMARY KEY(task_id,time_s)
            ) WITHOUT ROWID;
        """)
        self.db.commit()

    def load_tasks(self):
        with self.lock:
            tasks = []
            for identifier, document, state_json in self.db.execute(
                    "SELECT id,document,state FROM tasks ORDER BY rowid"):
                state = json.loads(state_json)
                if "_bar_window" in state:
                    window = state.pop("_bar_window")
                    state["bars"] = self._load_bar_window(identifier, window)
                if state.pop("_stored_equity", False):
                    rows = self.db.execute("SELECT time_s,equity FROM equity_points WHERE task_id=? "
                                           "ORDER BY time_s", (identifier,))
                    state["equity"] = [{"time": stamp, "equity": equity} for stamp, equity in rows]
                tasks.append((json.loads(document), state))
            return tasks

    def _load_bar_window(self, identifier, window):
        if window is None:
            return []
        first, last, count = window
        rows = self.db.execute(
            "SELECT document FROM candles WHERE task_id=? AND open_time_ms BETWEEN ? AND ? "
            "AND COALESCE(json_extract(document, '$.context_only'), 0)=0 ORDER BY open_time_ms",
            (identifier, first, last),
        )
        bars = [json.loads(row[0]) for row in rows]
        if len(bars) != count:
            raise sqlite3.DatabaseError(f"模拟任务 {identifier} 的已确认 K 线检查点不完整")
        return bars

    def save(self, task, state, events=(), candles=()):
        # Callers keep state stable until the account and its series commit.
        identifier = task["id"]
        checkpoint = state.copy()
        bars = checkpoint.pop("bars", None)
        equity = checkpoint.pop("equity", None)
        if bars is not None:
            checkpoint["_bar_window"] = (
                (bars[0]["open_time_ms"], bars[-1]["open_time_ms"], len(bars)) if bars else None
            )
        if equity is not None:
            checkpoint["_stored_equity"] = True
        with self.lock, self.db:
            prior = self.db.execute(
                "SELECT json_extract(state, '$._bar_window[1]'), json_extract(state, '$._stored_equity') "
                "FROM tasks WHERE id=?", (identifier,),
            ).fetchone()
            last_bar, equity_migrated = prior if prior else (None, False)
            self.db.execute("INSERT INTO tasks VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET "
                            "document=excluded.document,state=excluded.state",
                            (identifier, dumps(task), dumps(checkpoint)))
            if equity is not None:
                self._save_equity_points(identifier, equity, equity_migrated)
            self._insert_events(identifier, events)
            candles_by_time = {bar["open_time_ms"]: bar for bar in candles}
            for bar in reversed(bars or ()):
                opened = bar["open_time_ms"]
                if last_bar is not None and opened <= last_bar:
                    break
                candles_by_time[opened] = bar
            self.db.executemany("INSERT INTO candles VALUES(?,?,?) ON CONFLICT(task_id,open_time_ms) "
                                "DO UPDATE SET document=excluded.document",
                                [(identifier, opened, dumps(bar)) for opened, bar in candles_by_time.items()])

    def _save_equity_points(self, identifier, curve, migrated):
        if not migrated or not curve:
            self.db.execute("DELETE FROM equity_points WHERE task_id=?", (identifier,))
        if not curve:
            return
        earliest, latest = curve[0]["time"], curve[-1]["time"]
        # The engine retains a rolling window. Updating and trimming it in the
        # same transaction also allows the last second to be revised on replay.
        self.db.execute("DELETE FROM equity_points WHERE task_id=? AND time_s<?", (identifier, earliest))
        self.db.execute("DELETE FROM equity_points WHERE task_id=? AND time_s>?", (identifier, latest))
        tail = self.db.execute("SELECT time_s,equity FROM equity_points WHERE task_id=? "
                               "ORDER BY time_s DESC LIMIT 1", (identifier,)).fetchone()
        changed = []
        for point in reversed(curve):
            stamp, value = point["time"], point["equity"]
            if tail and stamp <= tail[0]:
                if (stamp, value) == tail or stamp < tail[0]:
                    break
            if not math.isfinite(value):
                raise ValueError("模拟任务权益点必须为有限值")
            changed.append((identifier, stamp, value))
        self.db.executemany("INSERT INTO equity_points VALUES(?,?,?) ON CONFLICT(task_id,time_s) "
                            "DO UPDATE SET equity=excluded.equity", reversed(changed))

    def _insert_events(self, identifier, events):
        for event in events:
            stamp = int(event.get("time_ms", 0))
            kind = event.get("type", "info")
            message = str(event.get("message", ""))
            data = event.get("data", {})
            if kind in RECOVERY_TYPES:
                latest = self.db.execute(
                    f"SELECT id,type,data FROM logs WHERE task_id=? AND type IN ({RECOVERY_TYPES_SQL}) "
                    "ORDER BY id DESC LIMIT 1", (identifier, *RECOVERY_TYPES),
                ).fetchone()
                if kind in RETRY_LOG_TYPES:
                    data = {**data, "retry_count": 1, "first_failure_ms": stamp, "last_failure_ms": stamp}
                    if latest and latest[1] == kind:
                        previous = json.loads(latest[2])
                        if "retry_count" in previous and previous.get("error") == data.get("error"):
                            data.update(retry_count=previous["retry_count"] + 1,
                                        first_failure_ms=previous["first_failure_ms"])
                            self.db.execute("UPDATE logs SET message=?,data=? WHERE id=?",
                                            (message, dumps(data), latest[0]))
                            continue
                elif latest and latest[1] in RETRY_LOG_TYPES:
                    self._finish_retry_logs(identifier, RECOVERY_END_EVENTS[kind], stamp)
            self.db.execute("INSERT INTO logs(task_id,time_ms,type,message,data) VALUES(?,?,?,?,?)",
                            (identifier, stamp, kind, message, dumps(data)))

    def _finish_retry_logs(self, identifier, field, stamp):
        # Older rows and earlier recovery episodes keep their original history.
        self.db.execute(
            "UPDATE logs SET data=json_set(data, ?, ?) "
            "WHERE task_id=? AND type IN (?, ?) AND json_type(data, '$.retry_count')='integer' "
            "AND id > COALESCE((SELECT MAX(id) FROM logs WHERE task_id=? "
            f"AND type IN ({RECOVERY_END_TYPES_SQL})), 0)",
            (f"$.{field}", stamp, identifier, *RETRY_LOG_TYPES, identifier, *RECOVERY_END_EVENTS),
        )

    def append_event(self, identifier, event):
        with self.lock, self.db:
            self._insert_events(identifier, (event,))

    def read_wecom_webhook(self):
        try:
            return self.wecom_webhook_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return None

    def write_wecom_webhook(self, value):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.wecom_webhook_path.parent,
                                         prefix=".wecom-", delete=False) as tmp:
            staged = Path(tmp.name)
            try:
                tmp.write(value + "\n")
                tmp.flush()
                os.replace(staged, self.wecom_webhook_path)
            finally:
                staged.unlink(missing_ok=True)

    def candles(self, identifier, before=None, around=None, limit=500):
        limit = min(1500, max(2, int(limit)))
        with self.lock:
            if around is not None:
                older = self.db.execute("SELECT document FROM candles WHERE task_id=? AND open_time_ms<? "
                    "ORDER BY open_time_ms DESC LIMIT ?", (identifier, around * 1000, limit // 2)).fetchall()
                newer = self.db.execute("SELECT document FROM candles WHERE task_id=? AND open_time_ms>=? "
                    "ORDER BY open_time_ms ASC LIMIT ?", (identifier, around * 1000, limit - len(older))).fetchall()
                bars = [json.loads(r[0]) for r in reversed(older)] + [json.loads(r[0]) for r in newer]
            else:
                boundary = (before * 1000) if before is not None else 9223372036854775807
                rows = self.db.execute("SELECT document FROM candles WHERE task_id=? AND open_time_ms<? "
                    "ORDER BY open_time_ms DESC LIMIT ?", (identifier, boundary, limit)).fetchall()
                bars = [json.loads(r[0]) for r in reversed(rows)]
            more = bool(bars and self.db.execute("SELECT 1 FROM candles WHERE task_id=? AND open_time_ms<? LIMIT 1",
                                                (identifier, bars[0]["open_time_ms"])).fetchone())
        return bars, more

    def logs(self, identifier, limit=150):
        with self.lock:
            rows = self.db.execute("SELECT id,time_ms,type,message,data FROM logs WHERE task_id=? "
                                   "ORDER BY id DESC LIMIT ?", (identifier, min(1000, limit))).fetchall()
        return [dict(id=r[0], time_ms=r[1], type=r[2], message=r[3], data=json.loads(r[4])) for r in rows]

    def task_name_history(self, identifier):
        with self.lock:
            rows = self.db.execute("SELECT data FROM logs WHERE task_id=? AND type='task_renamed' "
                                   "ORDER BY id DESC", (identifier,)).fetchall()
        names = {}
        for (raw,) in rows:
            event = json.loads(raw)
            for key in ("previous_name", "name"):
                name = event.get(key)
                if isinstance(name, str):
                    names[name] = None
        return tuple(names)

    def manual_pause_intent(self, identifier):
        """Infer legacy user intent from the full log, never a truncated page."""
        with self.lock:
            row = self.db.execute("SELECT type FROM logs WHERE task_id=? AND type IN ('paused','resumed') "
                                  "ORDER BY id DESC LIMIT 1", (identifier,)).fetchone()
            if row:
                return row[0] == "paused"
            known = self.db.execute("SELECT 1 FROM logs WHERE task_id=? AND type IN "
                                   "('task_created','ready','connection','data_gap','restored') LIMIT 1",
                                   (identifier,)).fetchone()
        return False if known else None

    def delete(self, identifier):
        with self.lock, self.db:
            self.db.execute("DELETE FROM tasks WHERE id=?", (identifier,))

    def task_folders(self):
        with self.lock:
            folders = [dict(id=identifier, name=name) for identifier, name in
                       self.db.execute("SELECT id,name FROM task_folders ORDER BY rowid")]
            memberships = dict(self.db.execute("SELECT task_id,folder_id FROM task_folder_memberships"))
        return folders, memberships

    def save_task_folder(self, identifier, name, *, create=False):
        with self.lock, self.db:
            try:
                if create:
                    self.db.execute("INSERT INTO task_folders(id,name) VALUES(?,?)", (identifier, name))
                elif self.db.execute("UPDATE task_folders SET name=? WHERE id=?", (name, identifier)).rowcount == 0:
                    raise KeyError("文件夹不存在")
            except sqlite3.IntegrityError as exc:
                raise ValueError("文件夹名称已存在") from exc
        return {"id": identifier, "name": name}

    def delete_task_folder(self, identifier):
        with self.lock, self.db:
            if self.db.execute("DELETE FROM task_folders WHERE id=?", (identifier,)).rowcount == 0:
                raise KeyError("文件夹不存在")

    def move_task_to_folder(self, task_id, folder_id):
        with self.lock, self.db:
            if folder_id is None:
                self.db.execute("DELETE FROM task_folder_memberships WHERE task_id=?", (task_id,))
            elif self.db.execute(
                "INSERT INTO task_folder_memberships(task_id,folder_id) "
                "SELECT ?,id FROM task_folders WHERE id=? "
                "ON CONFLICT(task_id) DO UPDATE SET folder_id=excluded.folder_id",
                (task_id, folder_id),
            ).rowcount == 0:
                raise KeyError("文件夹不存在")

    def strategies(self):
        with self.lock:
            rows = self.db.execute("SELECT s.document FROM strategies s JOIN "
                                   "(SELECT id,MAX(version) v FROM strategies GROUP BY id) x "
                                   "ON s.id=x.id AND s.version=x.v ORDER BY s.rowid").fetchall()
        return [json.loads(r[0]) for r in rows]

    def strategy(self, identifier, version=None):
        with self.lock:
            if version is None:
                row = self.db.execute("SELECT document FROM strategies WHERE id=? ORDER BY version DESC LIMIT 1",
                                      (identifier,)).fetchone()
            else:
                row = self.db.execute("SELECT document FROM strategies WHERE id=? AND version=?",
                                      (identifier, int(version))).fetchone()
        if not row:
            raise ValueError("策略版本不存在")
        return json.loads(row[0])

    def save_strategy(self, item):
        with self.lock, self.db:
            self.db.execute("INSERT INTO strategies VALUES(?,?,?)",
                            (item["id"], int(item["version"]), dumps(item)))

    def get_setting(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self.lock, self.db:
            self.db.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, dumps(value)))

    def close(self):
        with self.lock:
            self.db.close()
