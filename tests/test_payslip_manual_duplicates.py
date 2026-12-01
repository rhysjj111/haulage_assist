"""Single-entry payslip errors use actual payroll dates, never a yearless key."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy.exc import IntegrityError

from owner_test_support import OwnerTestCase, db
from haulage_app.models import Driver, Payslip
from haulage_app.payslip import routes


def database_error(constraint=None):
    original = RuntimeError("private database details and amount 901.23")
    original.diag = SimpleNamespace(constraint_name=constraint)
    original.pgcode = "23505"
    return IntegrityError("INSERT private statement", {"amount": "901.23"}, original)


class ManualPayslipDuplicateTests(OwnerTestCase):
    def setUp(self):
        super().setUp()
        self.add_truck()
        self.add_driver()
        self.add_driver(2)
        cleanup = patch.object(routes, "check_missing_payslip_has_been_rectified")
        self.cleanup = cleanup.start()
        self.addCleanup(cleanup.stop)

    def payload(self, on_date=date(2026, 11, 27), **overrides):
        values = dict(date=on_date.strftime("%d/%m/%Y"), driver_id="1",
                      total_wage="500.00", total_cost_to_employer="600.00")
        values.update(overrides)
        return values

    def add(self, **values):
        return self.client.post("/payslip/add_payslip/0/entry", data=self.payload(**values))

    def edit(self, entry_id, **values):
        return self.client.post(f"/payslip/edit_payslip/{entry_id}", data=self.payload(**values))

    def assert_duplicate(self, response, *, original_id, original_date, category="error-msg"):
        self.assertEqual(response.status_code, 200)
        self.assertIn("A payslip is already recorded for Driver1 Test", response.text)
        self.assertIn(original_date.strftime("%d/%m/%Y"), response.text)
        self.assertIn(f'href="/payslip/add_payslip/{original_id}/edit"', response.text)
        self.assertNotIn("private database", response.text)
        self.cleanup.assert_not_called()

    def test_previous_year_same_week_number_does_not_block_new_entry(self):
        self.add_payslip(on_date=date(2025, 11, 28))
        day_id = self.add_day(on_date=date(2026, 11, 27))
        response = self.add()
        self.assertEqual(response.status_code, 302)
        entries = Payslip.query.order_by(Payslip.date).all()
        self.assertEqual([entry.date for entry in entries], [date(2025, 11, 28), date(2026, 11, 27)])
        self.assertEqual((entries[1].day_id, entries[1].total_wage, entries[1].total_cost_to_employer),
                         (day_id, 50000, 60000))
        self.cleanup.assert_called_once_with(entries[1].id)

    def test_same_exact_date_identifies_existing_payslip_and_preserves_inputs(self):
        existing = self.add_payslip(on_date=date(2026, 11, 27))
        self.add_day(on_date=date(2026, 11, 27))
        response = self.add(total_wage="123.45", total_cost_to_employer="234.56")
        self.assert_duplicate(response, original_id=existing, original_date=date(2026, 11, 27))
        self.assertIn('value="123.45"', response.text)
        self.assertIn('value="234.56"', response.text)
        self.assertEqual(Payslip.query.count(), 1)
        self.assertEqual(db.session.get(Payslip, existing).total_wage, 50000)

    def test_saturday_entry_blocks_friday_in_the_same_payroll_week(self):
        existing = self.add_payslip(on_date=date(2026, 11, 21))
        self.add_day(on_date=date(2026, 11, 27))
        self.assert_duplicate(self.add(), original_id=existing, original_date=date(2026, 11, 21))
        self.assertEqual(Payslip.query.count(), 1)

    def test_payroll_week_spanning_new_year_is_one_week(self):
        existing = self.add_payslip(on_date=date(2026, 12, 26))
        self.add_day(on_date=date(2027, 1, 1))
        self.assert_duplicate(self.add(on_date=date(2027, 1, 1)), original_id=existing,
                              original_date=date(2026, 12, 26))

    def test_adjacent_week_is_allowed_for_the_same_driver(self):
        self.add_payslip(on_date=date(2026, 11, 20))
        self.add_day(on_date=date(2026, 11, 27))
        self.assertEqual(self.add().status_code, 302)
        self.assertEqual(Payslip.query.count(), 2)

    def test_another_driver_in_the_same_week_is_allowed(self):
        self.add_payslip(driver_id=2, on_date=date(2026, 11, 27))
        self.add_day(on_date=date(2026, 11, 27))
        self.assertEqual(self.add().status_code, 302)
        self.assertEqual(Payslip.query.count(), 2)

    def test_missing_day_keeps_existing_error_and_values(self):
        response = self.add(total_wage="123.45")
        self.assertEqual(response.status_code, 200)
        self.assertIn("No day entry found for Driver1 Test on 27/11/2026", response.text)
        self.assertIn('value="123.45"', response.text)
        self.assertNotIn("A payslip is already recorded", response.text)
        self.assertEqual(Payslip.query.count(), 0)
        self.cleanup.assert_not_called()

    def test_editing_own_entry_in_same_week_does_not_count_itself_as_duplicate(self):
        existing = self.add_payslip(on_date=date(2026, 11, 27))
        response = self.edit(existing, total_wage="550.50", total_cost_to_employer="650.75")
        self.assertEqual(response.status_code, 302)
        entry = db.session.get(Payslip, existing)
        self.assertEqual((entry.total_wage, entry.total_cost_to_employer), (55050, 65075))
        self.assertEqual(Payslip.query.count(), 1)

    def test_edit_into_existing_week_preserves_attempted_inputs_and_saved_rows(self):
        edited = self.add_payslip(on_date=date(2026, 11, 20))
        existing = self.add_payslip(on_date=date(2026, 11, 27))
        response = self.edit(edited, total_wage="123.45", total_cost_to_employer="234.56")
        self.assert_duplicate(response, original_id=existing, original_date=date(2026, 11, 27))
        modal = response.text.split(f'<div id="modal_edit_{edited}"', 1)[1].split("</form>", 1)[0]
        self.assertIn('value="27/11/2026"', modal)
        self.assertIn('value="123.45"', modal)
        self.assertIn('value="234.56"', modal)
        entry = db.session.get(Payslip, edited)
        self.assertEqual((entry.date, entry.total_wage), (date(2026, 11, 20), 50000))
        self.assertEqual(Payslip.query.count(), 2)

    def test_invalid_edit_preserves_raw_values_without_mutating_saved_entry(self):
        existing = self.add_payslip(on_date=date(2026, 11, 27))
        response = self.edit(existing, total_wage="0.50", total_cost_to_employer="234.56")
        self.assertEqual(response.status_code, 200)
        modal = response.text.split(f'<div id="modal_edit_{existing}"', 1)[1].split("</form>", 1)[0]
        self.assertIn('value="0.50"', modal)
        self.assertIn('value="234.56"', modal)
        self.assertIn("Please enter a value earned", response.text)
        self.assertEqual(db.session.get(Payslip, existing).total_wage, 50000)

    def test_unrelated_unique_constraint_is_not_reported_as_a_week_duplicate(self):
        self.add_day(on_date=date(2026, 11, 27))
        with patch.object(db.session, "commit", side_effect=database_error("payslip_pkey")), \
                self.assertLogs(self.app.logger, level="ERROR") as logs:
            response = self.add()
        self.assertEqual(response.status_code, 200)
        self.assertIn("could not be saved because of a database error", response.text)
        self.assertNotIn("A payslip is already recorded", response.text)
        self.assertNotIn("private", response.text)
        self.assertNotIn("901.23", " ".join(logs.output))
        self.assertIn("23505", " ".join(logs.output))
        self.assertIn("payslip_pkey", " ".join(logs.output))
        self.assertEqual(Payslip.query.count(), 0)
        self.cleanup.assert_not_called()

    def test_unknown_integrity_error_on_edit_keeps_original_data_and_attempted_form(self):
        existing = self.add_payslip(on_date=date(2026, 11, 27))
        with patch.object(db.session, "commit", side_effect=database_error()), \
                self.assertLogs(self.app.logger, level="ERROR") as logs:
            response = self.edit(existing, total_wage="123.45")
        self.assertEqual(response.status_code, 200)
        self.assertIn("could not be saved because of a database error", response.text)
        self.assertNotIn("A payslip is already recorded", response.text)
        self.assertNotIn("901.23", " ".join(logs.output))
        self.assertIn('value="123.45"', response.text)
        self.assertEqual(db.session.get(Payslip, existing).total_wage, 50000)

    def test_database_duplicate_race_recovers_only_when_matching_row_is_found(self):
        existing_id = self.add_payslip(on_date=date(2026, 11, 27))
        existing = db.session.get(Payslip, existing_id)
        self.add_day(on_date=date(2026, 11, 27))
        with patch.object(routes, "_existing_week_payslip", side_effect=[None, existing]), \
                patch.object(db.session, "commit", side_effect=database_error(routes._WEEK_UNIQUE_INDEX)):
            response = self.add()
        self.assert_duplicate(response, original_id=existing_id, original_date=date(2026, 11, 27))
        self.assertEqual(Payslip.query.count(), 1)

    def test_named_duplicate_error_without_matching_row_stays_generic(self):
        self.add_day(on_date=date(2026, 11, 27))
        with patch.object(db.session, "commit", side_effect=database_error(routes._WEEK_UNIQUE_INDEX)), \
                self.assertLogs(self.app.logger, level="ERROR"):
            response = self.add()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("A payslip is already recorded", response.text)
        self.assertIn("could not be saved because of a database error", response.text)
        self.assertEqual(Payslip.query.count(), 0)

    def test_warning_escapes_driver_name_but_keeps_review_link(self):
        db.session.execute(Driver.__table__.update().where(Driver.id == 1).values(first_name="<b>Driver</b>"))
        db.session.commit()
        existing = self.add_payslip(on_date=date(2026, 11, 27))
        response = self.add()
        self.assertIn("&lt;b&gt;Driver&lt;/b&gt; Test", response.text)
        self.assertNotIn("<b>Driver</b>", response.text)
        self.assertIn(f'href="/payslip/add_payslip/{existing}/edit"', response.text)

    def test_post_commit_notification_failure_does_not_report_saved_entry_as_failed(self):
        self.add_day(on_date=date(2026, 11, 27))
        self.cleanup.side_effect = database_error("notification_pkey")
        with self.assertLogs(self.app.logger, level="ERROR") as logs:
            response = self.add()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Payslip.query.count(), 1)
        with self.client.session_transaction() as session:
            self.assertEqual([category for category, _ in session["_flashes"]], ["success-msg"])
        self.assertNotIn("901.23", " ".join(logs.output))
