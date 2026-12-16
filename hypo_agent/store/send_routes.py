"""记录一次实际外发的目的地，避免恢复时被新路由误导。"""


class SendRoutesMixin:
    def set_send_route(self, snd_id: str, place_key: str) -> None:
        with self.transaction():
            self.db.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"send_route:{snd_id}", place_key))

    def get_send_route(self, snd_id: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?",
                              (f"send_route:{snd_id}",)).fetchone()
        return row[0] if row else None

    def remember_send_session(self, snd_id: str, session_ref: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)",
                        (f"send_session:{snd_id}", session_ref))

    def get_send_session(self, snd_id: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (f"send_session:{snd_id}",)).fetchone()
        return row[0] if row else None
