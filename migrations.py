"""Versioned SQLite upgrade. Backup first; preserve IDs and all business records."""
import sqlite3
from pathlib import Path
from datetime import datetime, UTC

from sqlalchemy import inspect
from models import Base


def backup(database_path):
    path = Path(database_path)
    folder = path.parent / "backups"
    folder.mkdir(exist_ok=True)
    target = folder / (path.stem + "-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f") + ".db")
    with sqlite3.connect(path) as source, sqlite3.connect(target) as dest:
        source.backup(dest)
        if dest.execute('PRAGMA integrity_check').fetchall() != [('ok',)] or dest.execute('PRAGMA foreign_key_check').fetchall():
            raise sqlite3.DatabaseError('Backup integrity verification failed')
    return target


def upgrade(engine):
    tables = inspect(engine).get_table_names()
    version = None
    if 'settings' in tables:
        with engine.connect() as conn:
            version = conn.exec_driver_sql("SELECT value FROM settings WHERE key='schema_version'").scalar()
        if version is not None and int(version) == 7:
            return False
        if version is not None and int(version) in {2, 3, 4, 5, 6} and engine.url.database != ':memory:':
            backup(engine.url.database)
    migrated = upgrade_v2(engine) if str(version) not in {'3','4','5','6'} else False
    # V4 only adds receipt metadata and archive markers; existing IDs stay intact.
    with engine.begin() as conn:
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        Base.metadata.create_all(conn)
        add_registration_columns(conn)
        if 'analysis' not in {c['name'] for c in inspect(conn).get_columns('receipts')}:
            conn.exec_driver_sql('ALTER TABLE receipts ADD COLUMN analysis JSON')
        conn.exec_driver_sql("""INSERT INTO receipts(payment_id,kind)
            SELECT id,'photo' FROM payments WHERE receipt_file_id IS NOT NULL
            AND id NOT IN (SELECT payment_id FROM receipts)""")
        install_daily_guards(conn)
        conn.exec_driver_sql("INSERT OR REPLACE INTO settings(key,value) VALUES ('schema_version','7')")
        # Legacy UI edits have no page token and must not replace a newer menu.
        if str(version) not in {'3','4','5','6'}:
            conn.exec_driver_sql("UPDATE outbox SET failed=1 WHERE method='editMessageText' AND sent_at IS NULL")
    return migrated


def add_registration_columns(conn):
    columns = {c['name'] for c in inspect(conn).get_columns('users')}
    for name, definition in (('rejected', 'BOOLEAN NOT NULL DEFAULT 0'),
                             ('registration_token', 'VARCHAR(32)')):
        if name not in columns:
            conn.exec_driver_sql(f'ALTER TABLE users ADD COLUMN {name} {definition}')


def upgrade_v2(engine):
    if "settings" not in inspect(engine).get_table_names():
        Base.metadata.create_all(engine)
        return False
    with engine.connect() as conn:
        version = conn.exec_driver_sql("SELECT value FROM settings WHERE key='schema_version'").scalar()
    if version is not None and int(version) == 2:
        return False
    if version is None and 'group_id' in {c['name'] for c in inspect(engine).get_columns('users')}:
        return False
    if version is not None and int(version) != 1:
        raise ValueError("نسخه پایگاه داده ناشناخته است.")
    if engine.url.database != ":memory:":
        backup(engine.url.database)
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
        conn.commit()
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            # Rebuild only the enum-constrained roles table, preserving all keys.
            conn.exec_driver_sql("CREATE TABLE roles_v2 (name VARCHAR(40) PRIMARY KEY, title VARCHAR(80) NOT NULL DEFAULT '', active BOOLEAN NOT NULL DEFAULT 1, permissions JSON NOT NULL DEFAULT '[]')")
            conn.exec_driver_sql("INSERT INTO roles_v2(name) SELECT name FROM roles")
            conn.exec_driver_sql("DROP TABLE roles")
            conn.exec_driver_sql("ALTER TABLE roles_v2 RENAME TO roles")
            additions = {
                "users": ["group_id INTEGER REFERENCES reservation_groups(id)"],
                "reservations": ["group_id INTEGER REFERENCES reservation_groups(id)", "group_name VARCHAR(80) NOT NULL DEFAULT ''", "food_name VARCHAR(120) NOT NULL DEFAULT ''"],
                "payment_cards": ["title VARCHAR(80) NOT NULL DEFAULT 'کارت سلف'"],
                "payments": ["card_snapshot JSON"],
            }
            for table, fields in additions.items():
                for field in fields:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {field}")
            Base.metadata.create_all(conn)
            add_registration_columns(conn)
            from database import seed
            from sqlalchemy.orm import Session
            with Session(bind=conn, join_transaction_mode='create_savepoint') as session:
                with session.begin():
                    seed(session, True)
            conn.exec_driver_sql("UPDATE settings SET value='2' WHERE key='schema_version'")
            if conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall():
                raise ValueError("مهاجرت به علت ناسازگاری ارتباط رکوردها متوقف شد.")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
    return True


def install_daily_guards(conn):
    # Grandfather existing rows, including historical duplicates; never erase evidence.
    # Block every new entitlement, including raw SQL writes and expired reactivation.
    active = "('PENDING_PAYMENT','PAYMENT_REVIEW','CONFIRMED','COLLECTED')"
    for operation, suffix, changed in (
        ('INSERT', 'insert', '1'),
        ('UPDATE OF user_id, menu_id, status', 'update',
         f'(NEW.user_id != OLD.user_id OR NEW.menu_id != OLD.menu_id OR OLD.status NOT IN {active})'),
    ):
        conn.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS reservation_daily_{suffix}
            BEFORE {operation} ON reservations
            WHEN NEW.status IN {active} AND {changed} AND EXISTS (
                SELECT 1 FROM reservations r JOIN meal_menus m ON m.id=r.menu_id
                WHERE r.id != NEW.id AND r.user_id=NEW.user_id AND r.status IN {active}
                AND m.meal_date=(SELECT meal_date FROM meal_menus WHERE id=NEW.menu_id))
            BEGIN SELECT RAISE(ABORT, 'one active reservation per user per day'); END""")
    conn.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS reservation_daily_menu_move
        BEFORE UPDATE OF meal_date ON meal_menus
        WHEN NEW.meal_date != OLD.meal_date AND EXISTS (
            SELECT 1 FROM reservations a JOIN reservations b ON a.user_id=b.user_id AND a.id!=b.id
            JOIN meal_menus m ON m.id=b.menu_id
            WHERE a.menu_id=OLD.id AND a.status IN {active} AND b.status IN {active}
            AND (b.menu_id=OLD.id OR m.meal_date=NEW.meal_date))
        BEGIN SELECT RAISE(ABORT, 'one active reservation per user per day'); END""")


def install_guards(conn):
    install_daily_guards(conn)
    conn.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS locked_profile
        BEFORE UPDATE OF first_name,last_name,identity_number,phone,gender,category,group_id,registered,bale_id ON users
        WHEN OLD.registered=1 AND profile_edit_allowed()=0 AND (
          NEW.first_name IS NOT OLD.first_name OR NEW.last_name IS NOT OLD.last_name OR
          NEW.identity_number IS NOT OLD.identity_number OR NEW.phone IS NOT OLD.phone OR
          NEW.gender IS NOT OLD.gender OR NEW.category IS NOT OLD.category OR
          NEW.group_id IS NOT OLD.group_id OR NEW.registered IS NOT OLD.registered OR NEW.bale_id IS NOT OLD.bale_id)
        BEGIN SELECT RAISE(ABORT, 'registered profile is locked'); END""")
    conn.exec_driver_sql("""CREATE TRIGGER IF NOT EXISTS preserve_food_history BEFORE DELETE ON foods
        WHEN EXISTS(SELECT 1 FROM meal_menus WHERE food_id=OLD.id)
        BEGIN SELECT RAISE(ABORT, 'archive food with history'); END""")
    for operation in ("INSERT", "UPDATE OF number"):
        suffix = "insert" if operation == "INSERT" else "update"
        conn.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS card_duplicate_{suffix}
            BEFORE {operation} ON payment_cards
            WHEN EXISTS(SELECT 1 FROM payment_cards WHERE number=NEW.number AND id IS NOT NEW.id)
            BEGIN SELECT RAISE(ABORT, 'duplicate destination card'); END""")
