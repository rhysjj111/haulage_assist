"""Rehearse payslip-week upgrades on a new disposable PostgreSQL cluster.

PAYSLIP_MIGRATION_POSTGRES_BIN=/path/to/postgresql/bin python -m unittest discover \
    -s tests -p test_payslip_week_migration_postgres.py -v

Only private Unix sockets are used; configured database URLs are ignored. The
fixture is the exact relevant legacy payslip schema stamped at the preceding
revision, not a bootstrap of the unrelated legacy migration history. Real
Alembic commands run the new migration and update/roll back its revision.
"""

from datetime import date, timedelta
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid

from alembic import command
from alembic.config import Config
from flask import Flask
from flask_migrate import Migrate
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import inspect, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError


BIN = os.environ.get("PAYSLIP_MIGRATION_POSTGRES_BIN")
ROOT = Path(__file__).resolve().parents[1]
PREVIOUS = "d4a8f6c239b1"
REVISION = "e6f4b7a291c0"
INDEX = "_driver_payroll_week_payslip_ux"
OLD_CONSTRAINT = "_driver_week_payslip_uc"
PORT = "55441"
USER = "payslip_migration_test"


@unittest.skipUnless(BIN, "Set PAYSLIP_MIGRATION_POSTGRES_BIN for the isolated migration rehearsal")
class PayslipWeekMigrationPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix="payslip-week-migration-")
        cls.root = Path(cls.scratch.name)
        cls.socket = cls.root / "socket"
        cls.socket.mkdir(mode=0o700)
        cls.data = cls.root / "data"
        cls.started = False
        cls.environment = {key: value for key, value in os.environ.items()
                           if not key.startswith("PG") and key not in {
                               "DB_URL", "HEROKU_POSTGRESQL_CHARCOAL_URL",
                           }}
        try:
            cls.pg("initdb", "-D", str(cls.data), "--username=" + USER,
                   "--auth-local=trust", "--auth-host=reject", "--no-instructions",
                   "--no-locale", "--encoding=UTF8")
            cls.pg("pg_ctl", "-D", str(cls.data), "-l", str(cls.root / "postgres.log"),
                   "-o", f"-k {cls.socket} -h '' -p {PORT}", "-w", "-t", "15", "start")
            cls.started = True
        except Exception:
            cls.tearDownClass()
            raise

    @classmethod
    def pg(cls, binary, *arguments):
        result = subprocess.run([str(Path(BIN) / binary), *arguments],
                                env=cls.environment, capture_output=True, text=True, timeout=30)
        if result.returncode:
            log = cls.root / "postgres.log"
            details = log.read_text() if log.is_file() else ""
            raise RuntimeError(f"Disposable PostgreSQL {binary} failed:\n{result.stdout}{result.stderr}{details}")

    @classmethod
    def tearDownClass(cls):
        try:
            if cls.started:
                cls.pg("pg_ctl", "-D", str(cls.data), "-m", "immediate", "-w", "stop")
        finally:
            cls.scratch.cleanup()

    def setUp(self):
        self.database = "payslip_migration_" + uuid.uuid4().hex
        self.pg("createdb", "-h", str(self.socket), "-p", PORT, "-U", USER, self.database)
        self.app = Flask(__name__)
        self.app.config["SQLALCHEMY_DATABASE_URI"] = URL.create(
            "postgresql", username=USER, database=self.database,
            query={"host": str(self.socket), "port": PORT},
        )
        self.db = SQLAlchemy(self.app)
        Migrate(self.app, self.db)
        with self.app.app_context():
            self.engine = self.db.engine
        target = self.engine.url
        self.assertEqual((target.database, target.host, target.query.get("host")),
                         (self.database, None, str(self.socket)))
        with self.engine.begin() as connection:
            self.assertEqual(connection.execute(text("SHOW listen_addresses")).scalar_one(), "")
            self.assertEqual(connection.execute(text("SHOW unix_socket_directories")).scalar_one(), str(self.socket))
            statements = [
                "CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY)",
                f"INSERT INTO alembic_version VALUES ('{PREVIOUS}')",
                "CREATE TABLE driver (id integer PRIMARY KEY, retained_label text NOT NULL)",
                "INSERT INTO driver VALUES (1, 'First fixture driver'), (2, 'Second fixture driver')",
                """CREATE TABLE day (id integer PRIMARY KEY,
                    driver_id integer NOT NULL REFERENCES driver(id), date date NOT NULL,
                    retained_value integer NOT NULL)""",
                "INSERT INTO day VALUES (11, 1, '2026-09-25', 713)",
                f"""CREATE TABLE payslip (
                    id serial PRIMARY KEY, day_id integer REFERENCES day(id),
                    timestamp timestamp DEFAULT CURRENT_TIMESTAMP,
                    date date NOT NULL, driver_id integer NOT NULL REFERENCES driver(id),
                    total_wage integer NOT NULL, total_cost_to_employer integer NOT NULL,
                    week_number_mtf integer GENERATED ALWAYS AS (
                        ((EXTRACT(DOW FROM date) + EXTRACT(week FROM date) * 7 - 6) / 7)::integer
                    ) STORED NOT NULL,
                    CONSTRAINT {OLD_CONSTRAINT} UNIQUE (driver_id, week_number_mtf))""",
                "CREATE INDEX ix_payslip_week_number_mtf ON payslip (week_number_mtf)",
                "CREATE INDEX ix_payslip_date ON payslip (date)",
                "CREATE INDEX ix_payslip_driver_id ON payslip (driver_id)",
                "CREATE INDEX ix_payslip_day_id ON payslip (day_id)",
            ]
            for statement in statements:
                connection.execute(text(statement))

    def tearDown(self):
        with self.app.app_context():
            self.db.session.remove()
            self.engine.dispose()

    def migrate(self, *, downgrade=False):
        config = Config(str(ROOT / "migrations" / "alembic.ini"))
        config.set_main_option("script_location", str(ROOT / "migrations"))
        with self.app.app_context():
            if downgrade:
                command.downgrade(config, PREVIOUS)
            else:
                command.upgrade(config, REVISION)

    def revision(self):
        with self.engine.connect() as connection:
            return connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()

    def sources(self):
        with self.engine.connect() as connection:
            return {name: [tuple(row) for row in connection.execute(text(
                f"SELECT * FROM {name} ORDER BY id"))] for name in ("driver", "day", "payslip")}

    def schema(self):
        inspector = inspect(self.engine)
        return {
            "columns": [dict(item, type=str(item["type"]))
                        for item in inspector.get_columns("payslip")],
            "constraints": inspector.get_unique_constraints("payslip"),
            "indexes": inspector.get_indexes("payslip"),
        }

    def add_payslip(self, on_date, *, driver_id=1, day_id=None):
        with self.engine.begin() as connection:
            return connection.execute(text("""INSERT INTO payslip
                (driver_id,date,day_id,total_wage,total_cost_to_employer)
                VALUES (:driver,:date,:day,54321,65432) RETURNING id"""),
                {"driver": driver_id, "date": on_date, "day": day_id}).scalar_one()

    def reject_payslip(self, on_date, *, driver_id=1, constraint=INDEX):
        before = self.sources()
        with self.assertRaises(IntegrityError) as error:
            self.add_payslip(on_date, driver_id=driver_id)
        self.assertEqual(error.exception.orig.diag.constraint_name, constraint)
        self.assertEqual(self.sources(), before)

    def test_upgrade_preserves_data_and_distinguishes_years_adjacent_weeks_and_drivers(self):
        self.add_payslip(date(2026, 9, 25), day_id=11)
        old_id = self.add_payslip(date(2025, 11, 28), driver_id=2)
        before = self.sources()
        old_columns = self.schema()["columns"]
        self.migrate()
        self.assertEqual(self.revision(), REVISION)
        self.assertEqual(self.sources(), before)
        self.assertEqual(self.schema()["columns"], old_columns)
        self.assertNotIn(OLD_CONSTRAINT, [item["name"] for item in self.schema()["constraints"]])
        self.assertTrue(next(item for item in self.schema()["indexes"] if item["name"] == INDEX)["unique"])
        new_id = self.add_payslip(date(2026, 11, 27), driver_id=2)
        with self.engine.connect() as connection:
            rows = connection.execute(text("""SELECT id,week_number_mtf FROM payslip
                WHERE id IN (:old,:new) ORDER BY id"""), {"old": old_id, "new": new_id}).all()
        self.assertEqual([tuple(row) for row in rows], [(old_id, 48), (new_id, 48)])
        self.reject_payslip(date(2026, 11, 21), driver_id=2)  # Same actual week, different old number.
        self.add_payslip(date(2026, 11, 28), driver_id=2)  # Next Saturday, same old number.
        self.add_payslip(date(2026, 11, 27), driver_id=1)  # A different driver is independent.

    def test_one_payroll_week_spanning_new_year_still_rejects_every_duplicate_day(self):
        self.migrate()
        saturday = date(2026, 12, 26)
        self.add_payslip(saturday)
        for offset in range(1, 7):
            with self.subTest(offset=offset):
                self.reject_payslip(saturday + timedelta(days=offset))
        self.add_payslip(saturday - timedelta(days=1))
        self.add_payslip(saturday + timedelta(days=7))

    def test_upgrade_refuses_existing_same_week_duplicates_without_changes(self):
        ids = [self.add_payslip(date(2026, 9, 19)), self.add_payslip(date(2026, 9, 25), day_id=11)]
        before, schema = self.sources(), self.schema()
        with self.assertRaises(RuntimeError) as error:
            self.migrate()
        message = str(error.exception)
        self.assertIn("Saturday-Friday", message)
        self.assertIn("week_start=2026-09-19", message)
        self.assertIn(f"payslip_ids={ids}", message)
        self.assertEqual(self.revision(), PREVIOUS)
        self.assertEqual(self.sources(), before)
        self.assertEqual(self.schema(), schema)

    def test_downgrade_restores_old_rule_without_changing_payslip_data(self):
        self.add_payslip(date(2025, 11, 28))
        before = self.sources()
        self.migrate()
        self.migrate(downgrade=True)
        self.assertEqual(self.revision(), PREVIOUS)
        self.assertEqual(self.sources(), before)
        self.assertIn(OLD_CONSTRAINT, [item["name"] for item in self.schema()["constraints"]])
        self.assertNotIn(INDEX, [item["name"] for item in self.schema()["indexes"]])
        self.reject_payslip(date(2026, 11, 27), constraint=OLD_CONSTRAINT)

    def test_downgrade_refuses_new_cross_year_rows_without_modifying_data_or_schema(self):
        self.migrate()
        ids = [self.add_payslip(date(2025, 11, 28)), self.add_payslip(date(2026, 11, 27))]
        before, schema = self.sources(), self.schema()
        with self.assertRaises(RuntimeError) as error:
            self.migrate(downgrade=True)
        message = str(error.exception)
        self.assertIn("old yearless", message)
        self.assertIn("legacy_week_number=48", message)
        self.assertIn(f"payslip_ids={ids}", message)
        self.assertEqual(self.revision(), REVISION)
        self.assertEqual(self.sources(), before)
        self.assertEqual(self.schema(), schema)


if __name__ == "__main__":
    unittest.main()
