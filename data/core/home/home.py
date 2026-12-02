"""Home page signals: how much unread news and unread digests the user has.

Replaces the earlier "personal digest" idea (trimmed 2026-11-25): a compact unread count
turned out more useful than re-rendering the news digest on the home page.
"""
from __future__ import annotations

import sqlite3

import space_config as cfg

NEWS_DB = cfg.SPACE_DATA / "news" / "news.sqlite"


def unread() -> dict:
    news = digests = 0
    if NEWS_DB.exists():
        try:
            con = sqlite3.connect(f"file:{NEWS_DB.as_posix()}?mode=ro", uri=True, timeout=5)
            try:
                news = con.execute(
                    "SELECT count(*) FROM items WHERE verdict='ok' AND read_at IS NULL").fetchone()[0]
                digests = con.execute(
                    "SELECT count(*) FROM digests WHERE status='done' AND read_at IS NULL").fetchone()[0]
            finally:
                con.close()
        except sqlite3.DatabaseError:
            pass
    return {"news": news, "digests": digests}
