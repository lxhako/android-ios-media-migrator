import sqlite3
import re

class Cache:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS hashes (
            device TEXT, path TEXT, size INTEGER, mtime INTEGER, digest TEXT,
            PRIMARY KEY(device,path))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS prepared (
            device TEXT, path TEXT, source_digest TEXT, version INTEGER,
            output TEXT, digest TEXT, date TEXT, date_source TEXT, status TEXT,
            PRIMARY KEY(device,path))""")
        self.db.commit()

    def get(self, device, path, stat):
        if not stat:
            return None
        row = self.db.execute(
            "SELECT digest FROM hashes WHERE device=? AND path=? AND size=? AND mtime=?",
            (device,path,*stat)).fetchone()
        return row[0] if row else None

    def put(self, device, path, stat, digest):
        if stat and digest and re.fullmatch(r"[a-f0-9]{64}", digest):
            self.db.execute("INSERT OR REPLACE INTO hashes VALUES (?,?,?,?,?)",
                            (device,path,*stat,digest))

    def prepared(self, device, path, digest):
        return self.db.execute(
            "SELECT output,digest,date,date_source,status FROM prepared WHERE device=? AND path=? AND source_digest=? AND version=1",
            (device,path,digest)).fetchone()

    def save_prepared(self, device, path, source_digest, output, digest, date, source, status):
        self.db.execute("INSERT OR REPLACE INTO prepared VALUES (?,?,?,1,?,?,?,?,?)",
                        (device,path,source_digest,output,digest,date,source,status))

    def commit(self):
        self.db.commit()

    def close(self):
        self.db.commit()
        self.db.close()
