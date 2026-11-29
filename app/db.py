"""SQLite 连接与初始化。"""
import sqlite3
from pathlib import Path

from flask import Flask, g

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schema.sql"


def connect(db_path: str) -> sqlite3.Connection:
    """新建配置好的连接：行工厂、外键、WAL（并发读+单写）、30s 忙等。

    WAL 让慢上传期间的其他读写不被阻塞；写事务都很短。
    """
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_db(db_path: str | None = None) -> sqlite3.Connection:
    """返回请求级连接（Flask 上下文内），否则新建独立连接供脚本/测试使用。"""
    conn = getattr(g, "_database", None)
    if conn is not None:
        return conn
    path = db_path or g._db_path  # type: ignore[attr-defined]
    return connect(path)


def close_db(_exc=None) -> None:
    conn = g.pop("_database", None)
    if conn is not None:
        conn.close()


def init_db(db_path: str) -> sqlite3.Connection:
    """建库并写入唯一时钟行（幂等，可随每次启动重复执行）。"""
    conn = connect(db_path)
    with open(SCHEMA_PATH, "r", encoding="utf-8") as f:
        conn.executescript(f.read())
    conn.execute(
        "INSERT OR IGNORE INTO clock(id, now_min) VALUES (1, 0)"
    )
    conn.commit()
    return conn


def init_app(app: Flask) -> None:
    app.teardown_appcontext(close_db)

    @app.before_request
    def _open_conn():
        g._db_path = app.config["DATABASE"]
        g._database = get_db(app.config["DATABASE"])
