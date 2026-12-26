import json
import sqlite3
import uuid
from datetime import datetime, timedelta
from pathlib import Path


STATUSES = ("Available", "Broken", "Under Maintenance")
GROUPS = ("Adult", "Child")


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


class RentalStore:
    """SQLite persistence for generic catalog items and physical rental units."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._backup_existing_database()
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(str(self.path), timeout=15, factory=ClosingConnection)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=15000")
        return connection

    def _backup_existing_database(self):
        if not self.path.exists() or not self.path.stat().st_size:
            return
        backup = self.path.with_suffix(self.path.suffix + ".pre_rental_store.bak")
        if backup.exists():
            return
        source = sqlite3.connect(str(self.path), timeout=15)
        destination = sqlite3.connect(str(backup), timeout=15)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()

    def _initialize(self):
        with self._connect() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS rentals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                receipt_number INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                devices_json TEXT NOT NULL,
                device_count INTEGER NOT NULL,
                duration_minutes INTEGER NOT NULL,
                total_amount INTEGER NOT NULL
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )""")
            connection.execute("INSERT OR IGNORE INTO app_settings(key,value) VALUES('next_receipt','1')")
            connection.execute("""CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                shortcut TEXT NOT NULL DEFAULT '',
                image_path TEXT NOT NULL DEFAULT '',
                price INTEGER NOT NULL CHECK(price >= 0),
                duration_minutes INTEGER NOT NULL CHECK(duration_minutes > 0),
                category TEXT NOT NULL DEFAULT 'Adult',
                status TEXT NOT NULL DEFAULT 'Available',
                created_at TEXT NOT NULL,
                deleted_at TEXT
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS rental_sessions (
                id TEXT PRIMARY KEY,
                device_id TEXT,
                device_name TEXT NOT NULL,
                receipt_id INTEGER,
                started_at TEXT NOT NULL,
                expires_at TEXT,
                duration_minutes INTEGER NOT NULL,
                total_amount INTEGER NOT NULL,
                status TEXT NOT NULL,
                alert_shown INTEGER NOT NULL DEFAULT 0
            )""")
            connection.execute("""CREATE TABLE IF NOT EXISTS rental_invoice_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                receipt_id INTEGER,
                event_type TEXT NOT NULL,
                created_at TEXT NOT NULL,
                duration_minutes INTEGER NOT NULL,
                amount INTEGER NOT NULL
            )""")
            connection.execute("CREATE INDEX IF NOT EXISTS ix_rental_sessions_status ON rental_sessions(status)")
            connection.execute("CREATE INDEX IF NOT EXISTS ix_rental_events_session ON rental_invoice_events(session_id)")

    def list_devices(self):
        with self._connect() as connection:
            rows = connection.execute("""SELECT id,name,shortcut,image_path,price,
                duration_minutes,category,status,created_at FROM devices
                WHERE deleted_at IS NULL
                ORDER BY CASE category WHEN 'Adult' THEN 0 ELSE 1 END, created_at, id""").fetchall()
        fields = ("id", "name", "shortcut", "image_path", "price", "duration", "group", "status", "created_at")
        return [dict(zip(fields, row)) for row in rows]

    def add_device(self, name, shortcut="", image_path="", price=0,
                   duration=10, group="Adult", status="Available", device_id=None):
        name = str(name).strip()
        shortcut = str(shortcut).strip()
        if not name:
            raise ValueError("Device name is required")
        if shortcut and (len(shortcut) != 1 or not shortcut.isascii() or not shortcut.isalnum()):
            raise ValueError("Shortcut must be one ASCII letter or digit")
        if group not in GROUPS or status not in STATUSES:
            raise ValueError("Invalid device group or status")
        price, duration = int(price), int(duration)
        if price < 0 or duration <= 0:
            raise ValueError("Price and duration are out of range")
        device_id = device_id or uuid.uuid4().hex
        now = datetime.now().isoformat(timespec="microseconds")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if shortcut and connection.execute(
                    "SELECT 1 FROM devices WHERE deleted_at IS NULL AND lower(shortcut)=lower(?) LIMIT 1",
                    (shortcut,)).fetchone():
                raise ValueError("Shortcut is already assigned")
            connection.execute("""INSERT INTO devices
                (id,name,shortcut,image_path,price,duration_minutes,category,status,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)""", (device_id, name, shortcut, str(image_path),
                price, duration, group, status, now))
        return device_id

    def update_device(self, device_id, **changes):
        allowed = {"name", "shortcut", "image_path", "price", "duration", "group", "status"}
        if not changes or changes.keys() - allowed:
            raise ValueError("Unsupported device fields")
        if "name" in changes and not str(changes["name"]).strip():
            raise ValueError("Device name is required")
        if "shortcut" in changes:
            shortcut = str(changes["shortcut"]).strip()
            if shortcut and (len(shortcut) != 1 or not shortcut.isascii() or not shortcut.isalnum()):
                raise ValueError("Shortcut must be one ASCII letter or digit")
            changes["shortcut"] = shortcut
        if "group" in changes and changes["group"] not in GROUPS:
            raise ValueError("Invalid device group")
        if "status" in changes and changes["status"] not in STATUSES:
            raise ValueError("Invalid device status")
        if "price" in changes and int(changes["price"]) < 0:
            raise ValueError("Price cannot be negative")
        if "duration" in changes and int(changes["duration"]) <= 0:
            raise ValueError("Duration must be positive")
        columns = {"duration": "duration_minutes", "group": "category"}
        assignments = ",".join("{}=?".format(columns.get(key, key)) for key in changes)
        values = [str(value).strip() if key == "name" else value for key, value in changes.items()]
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            shortcut = changes.get("shortcut")
            if shortcut and connection.execute(
                    "SELECT 1 FROM devices WHERE id<>? AND deleted_at IS NULL AND lower(shortcut)=lower(?) LIMIT 1",
                    (device_id, shortcut)).fetchone():
                raise ValueError("Shortcut is already assigned")
            cursor = connection.execute("UPDATE devices SET {} WHERE id=? AND deleted_at IS NULL".format(assignments), values + [device_id])
            if cursor.rowcount != 1:
                raise KeyError(device_id)

    def save_catalog(self, devices, previous_ids=()):
        normalized = []
        shortcuts = set()
        for device in devices:
            name = str(device.get("name", "")).strip()
            shortcut = str(device.get("shortcut", "")).strip()
            group = device.get("group", "Adult")
            status = device.get("status", "Available")
            price = int(device.get("price", 0))
            duration = int(device.get("duration", 10))
            if not name or (shortcut and (len(shortcut) != 1 or not shortcut.isascii() or not shortcut.isalnum())):
                raise ValueError("Invalid device name or shortcut")
            if group not in GROUPS or status not in STATUSES or price < 0 or duration <= 0:
                raise ValueError("Invalid device settings")
            if shortcut and shortcut.casefold() in shortcuts:
                raise ValueError("Shortcut is already assigned")
            if shortcut:
                shortcuts.add(shortcut.casefold())
            device_id = device.get("id") or uuid.uuid4().hex
            device["id"] = device_id
            normalized.append((device_id, name, shortcut, str(device.get("image_path", "")),
                               price, duration, group, status))
        now = datetime.now().isoformat(timespec="microseconds")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for values in normalized:
                device_id = values[0]
                exists = connection.execute("SELECT 1 FROM devices WHERE id=? AND deleted_at IS NULL", (device_id,)).fetchone()
                if exists:
                    connection.execute("""UPDATE devices SET name=?,shortcut=?,image_path=?,
                        price=?,duration_minutes=?,category=?,status=? WHERE id=? AND deleted_at IS NULL""",
                        values[1:] + (device_id,))
                else:
                    connection.execute("""INSERT INTO devices
                        (id,name,shortcut,image_path,price,duration_minutes,category,status,created_at)
                        VALUES(?,?,?,?,?,?,?,?,?)""", values + (now,))
            removed_ids = set(previous_ids) - {values[0] for values in normalized}
            if removed_ids:
                connection.executemany("UPDATE devices SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
                                       [(now, device_id) for device_id in removed_ids])
        return self.list_devices()

    def delete_device(self, device_id):
        with self._connect() as connection:
            connection.execute("UPDATE devices SET deleted_at=? WHERE id=? AND deleted_at IS NULL", (datetime.now().isoformat(timespec="seconds"), device_id))

    def active_sessions(self):
        with self._connect() as connection:
            rows = connection.execute("""SELECT id,device_id,device_name,receipt_id,
                started_at,expires_at,duration_minutes,total_amount,alert_shown
                FROM rental_sessions WHERE status='active' ORDER BY expires_at,id""").fetchall()
        fields = ("id", "device_id", "device_name", "receipt_id", "started_at", "expires_at", "duration", "amount", "alert_shown")
        return [dict(zip(fields, row)) for row in rows]

    def stage_rental(self, units, receipt_number, created_at=None):
        """Persist a print-attempt record without starting any timers."""
        created_at = created_at or datetime.now()
        created_text = created_at.isoformat(timespec="seconds")
        if not units:
            raise ValueError("No rental units selected")
        unit_ids = [unit["id"] for unit in units]
        if len(unit_ids) != len(set(unit_ids)):
            raise ValueError("A physical rental unit was selected more than once")
        session_ids = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            next_number = connection.execute("SELECT value FROM app_settings WHERE key='next_receipt'").fetchone()
            if next_number and int(next_number[0]) != int(receipt_number):
                raise ValueError("Receipt number changed; retry the rental")
            cursor = connection.execute("INSERT INTO rentals(receipt_number,created_at,devices_json,device_count,duration_minutes,total_amount) VALUES(?,?,?,?,?,?)", (
                receipt_number, created_text,
                json.dumps([unit["name"] for unit in units], ensure_ascii=False),
                len(units), max(int(unit["duration"]) for unit in units),
                sum(int(unit["price"]) for unit in units)))
            receipt_id = cursor.lastrowid
            for unit in units:
                session_id = uuid.uuid4().hex
                session_ids.append(session_id)
                connection.execute("""INSERT INTO rental_sessions
                    (id,device_id,device_name,receipt_id,started_at,expires_at,
                     duration_minutes,total_amount,status)
                    VALUES(?,?,?,?,?,NULL,?,?, 'pending')""", (session_id,
                    unit["id"], unit["name"], receipt_id, created_text,
                    int(unit["duration"]), int(unit["price"])))
            connection.execute("UPDATE app_settings SET value=? WHERE key='next_receipt'", (str(int(receipt_number) + 1),))
        return receipt_id, session_ids

    def activate_rental(self, receipt_id, session_ids, started_at=None):
        started_at = started_at or datetime.now()
        started_text = started_at.isoformat(timespec="seconds")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for session_id in session_ids:
                row = connection.execute("SELECT duration_minutes,total_amount FROM rental_sessions WHERE id=? AND receipt_id=? AND status='pending'", (session_id, receipt_id)).fetchone()
                if row is None:
                    raise ValueError("Rental is no longer pending")
                expires_text = (started_at + timedelta(minutes=int(row[0]))).isoformat(timespec="seconds")
                connection.execute("UPDATE rental_sessions SET started_at=?,expires_at=?,status='active' WHERE id=?", (started_text, expires_text, session_id))
                connection.execute("INSERT INTO rental_invoice_events(session_id,receipt_id,event_type,created_at,duration_minutes,amount) VALUES(?,?,?,?,?,?)", (session_id, receipt_id, "initial", started_text, row[0], row[1]))

    def rollback_staged_rental(self, receipt_id, receipt_number):
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM rental_invoice_events WHERE receipt_id=? AND event_type='initial'", (receipt_id,))
            connection.execute("DELETE FROM rental_sessions WHERE receipt_id=? AND status='pending'", (receipt_id,))
            connection.execute("DELETE FROM rentals WHERE id=?", (receipt_id,))
            connection.execute("UPDATE app_settings SET value=? WHERE key='next_receipt' AND value=?", (str(receipt_number), str(int(receipt_number) + 1)))

    def extend_sessions(self, extensions, receipt_number, created_at=None):
        """Atomically extend active sessions and append a separate invoice event."""
        created_at = created_at or datetime.now()
        created_text = created_at.isoformat(timespec="seconds")
        if not extensions:
            raise ValueError("No active rentals selected")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            next_number = connection.execute("SELECT value FROM app_settings WHERE key='next_receipt'").fetchone()
            if next_number and int(next_number[0]) != int(receipt_number):
                raise ValueError("Receipt number changed; retry the extension")
            rows = []
            for session_id in extensions:
                row = connection.execute("""SELECT s.id,s.device_id,s.device_name,s.expires_at,
                    d.duration_minutes,d.price FROM rental_sessions s JOIN devices d ON d.id=s.device_id
                    WHERE s.id=? AND s.status='active' AND d.deleted_at IS NULL""", (session_id,)).fetchone()
                if row is None:
                    raise ValueError("An active rental was not found")
                rows.append(row)
            names = [row[2] for row in rows]
            durations = [int(row[4]) for row in rows]
            prices = [int(row[5]) for row in rows]
            cursor = connection.execute("INSERT INTO rentals(receipt_number,created_at,devices_json,device_count,duration_minutes,total_amount) VALUES(?,?,?,?,?,?)", (
                receipt_number, created_text, json.dumps(names, ensure_ascii=False),
                len(names), sum(durations), sum(prices)))
            receipt_id = cursor.lastrowid
            connection.execute("UPDATE app_settings SET value=? WHERE key='next_receipt'", (str(int(receipt_number) + 1),))
            for row, duration, price in zip(rows, durations, prices):
                try:
                    expiry = datetime.fromisoformat(row[3])
                except (TypeError, ValueError):
                    expiry = created_at
                expiry = max(expiry, created_at) + timedelta(minutes=duration)
                connection.execute("UPDATE rental_sessions SET expires_at=?,duration_minutes=duration_minutes+?,total_amount=total_amount+? WHERE id=? AND status='active'", (expiry.isoformat(timespec="seconds"), duration, price, row[0]))
                connection.execute("INSERT INTO rental_invoice_events(session_id,receipt_id,event_type,created_at,duration_minutes,amount) VALUES(?,?,?,?,?,?)", (row[0], receipt_id, "extension", created_text, duration, price))
        return receipt_id, names, durations, prices

    def stage_extension(self, session_ids, receipt_number, created_at=None):
        created_at = created_at or datetime.now()
        created_text = created_at.isoformat(timespec="seconds")
        if not session_ids:
            raise ValueError("No active rentals selected")
        if len(session_ids) != len(set(session_ids)):
            raise ValueError("An active rental was selected more than once")
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            next_number = connection.execute("SELECT value FROM app_settings WHERE key='next_receipt'").fetchone()
            if next_number and int(next_number[0]) != int(receipt_number):
                raise ValueError("Receipt number changed; retry the extension")
            rows = []
            for session_id in session_ids:
                row = connection.execute("""SELECT s.id,s.device_id,s.device_name,
                    s.duration_minutes,d.duration_minutes,d.price FROM rental_sessions s
                    JOIN devices d ON d.id=s.device_id
                    WHERE s.id=? AND s.status='active' AND s.expires_at>? AND d.deleted_at IS NULL""",
                    (session_id, created_text)).fetchone()
                if row is None:
                    raise ValueError("An active rental was not found")
                rows.append(row)
            cursor = connection.execute("INSERT INTO rentals(receipt_number,created_at,devices_json,device_count,duration_minutes,total_amount) VALUES(?,?,?,?,?,?)", (
                receipt_number, created_text,
                json.dumps([row[2] for row in rows], ensure_ascii=False),
                len(rows), max(int(row[3]) + int(row[4]) for row in rows),
                sum(int(row[5]) for row in rows)))
            receipt_id = cursor.lastrowid
            connection.execute("UPDATE app_settings SET value=? WHERE key='next_receipt'", (str(int(receipt_number) + 1),))
            connection.executemany("INSERT INTO rental_invoice_events(session_id,receipt_id,event_type,created_at,duration_minutes,amount) VALUES(?,?,?,?,?,?)", [
                (row[0], receipt_id, "extension_pending", created_text, int(row[4]), int(row[5])) for row in rows])
        return receipt_id, rows

    def commit_extension(self, receipt_id, committed_at=None):
        committed_at = committed_at or datetime.now()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            events = connection.execute("""SELECT e.session_id,e.duration_minutes,e.amount,
                s.expires_at,s.status FROM rental_invoice_events e
                JOIN rental_sessions s ON s.id=e.session_id
                WHERE e.receipt_id=? AND e.event_type='extension_pending'""", (receipt_id,)).fetchall()
            if not events:
                raise ValueError("No staged extension invoice was found")
            for session_id, duration, amount, expires_text, status in events:
                if status != "active":
                    raise ValueError("A selected rental is no longer active")
                try:
                    expiry = datetime.fromisoformat(expires_text)
                except (TypeError, ValueError):
                    expiry = committed_at
                expiry = max(expiry, committed_at) + timedelta(minutes=int(duration))
                connection.execute("UPDATE rental_sessions SET expires_at=?,duration_minutes=duration_minutes+?,total_amount=total_amount+? WHERE id=? AND status='active'", (expiry.isoformat(timespec="seconds"), duration, amount, session_id))
            connection.execute("UPDATE rental_invoice_events SET event_type='extension' WHERE receipt_id=? AND event_type='extension_pending'", (receipt_id,))

    def rollback_staged_extension(self, receipt_id, receipt_number):
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM rental_invoice_events WHERE receipt_id=? AND event_type='extension_pending'", (receipt_id,))
            connection.execute("DELETE FROM rentals WHERE id=?", (receipt_id,))
            connection.execute("UPDATE app_settings SET value=? WHERE key='next_receipt' AND value=?", (str(receipt_number), str(int(receipt_number) + 1)))

    def cancel_session(self, session_id):
        with self._connect() as connection:
            cursor = connection.execute("UPDATE rental_sessions SET status='cancelled' WHERE id=? AND status='active'", (session_id,))
            return cursor.rowcount == 1

    def has_active_sessions_for_device(self, device_id):
        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM rental_sessions WHERE device_id=? AND status='active' LIMIT 1",
                (device_id,)).fetchone() is not None

    def mark_expired(self, now=None):
        now_text = (now or datetime.now()).isoformat(timespec="seconds")
        with self._connect() as connection:
            rows = connection.execute("SELECT id,device_name FROM rental_sessions WHERE status='active' AND expires_at<=? AND alert_shown=0", (now_text,)).fetchall()
            connection.executemany("UPDATE rental_sessions SET status='expired',alert_shown=1 WHERE id=?", [(row[0],) for row in rows])
        return rows


def migrate_legacy_json(store, json_path):
    """Import custom JSON entries once; leave the original file untouched."""
    json_path = Path(json_path)
    if not json_path.is_file():
        return 0
    with store._connect() as connection:
        already_migrated = connection.execute("SELECT 1 FROM app_settings WHERE key='legacy_devices_imported'").fetchone()
        if already_migrated:
            return 0
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(data, list):
        return 0
    imported = 0
    used_shortcuts = {device["shortcut"].casefold() for device in store.list_devices()
                      if device["shortcut"]}
    for item in data:
        if not isinstance(item, dict) or item.get("builtin"):
            continue
        try:
            name = str(item.get("name", "")).strip()
            shortcut = str(item.get("shortcut", "")).strip()
            if (not name or (shortcut and
                    (len(shortcut) != 1 or not shortcut.isascii() or not shortcut.isalnum()))):
                continue
            if shortcut and shortcut.casefold() in used_shortcuts:
                shortcut = ""
            store.add_device(name, shortcut, item.get("image_path", ""),
                max(0, int(item.get("price", 0))),
                max(1, int(item.get("duration", 10))),
                item.get("group", "Adult") if item.get("group", "Adult") in GROUPS else "Adult",
                item.get("status", "Available") if item.get("status", "Available") in STATUSES else "Available")
            if shortcut:
                used_shortcuts.add(shortcut.casefold())
            imported += 1
        except (TypeError, ValueError, sqlite3.Error):
            continue
    with store._connect() as connection:
        connection.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES('legacy_devices_imported',?)", (datetime.now().isoformat(timespec="seconds"),))
    return imported
