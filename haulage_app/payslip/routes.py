from flask import current_app, render_template, request, redirect, url_for, flash, session
from markupsafe import Markup
from haulage_app import db, f
from haulage_app.models import Driver, Payslip, Day
from haulage_app.verification.models import MissingEntryAnomaly
from haulage_app.payslip import payslip_bp
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.orm import joinedload
from haulage_app.driver.choices import get_entry_drivers, with_selected_driver
from haulage_app.verification.checks.verification_functions import(
    check_missing_payslip_has_been_rectified,
)
from haulage_app.functions import(
    date_to_db,
    display_date,
)
from haulage_app.owner_analysis.dates import payroll_week_start, week_end


_WEEK_UNIQUE_INDEX = "_driver_payroll_week_payslip_ux"


class _DuplicatePayslip(Exception):
    def __init__(self, entry):
        self.entry = entry


def _existing_week_payslip(driver_id, on_date, *, exclude_id=None):
    start = payroll_week_start(on_date)
    query = Payslip.query.options(joinedload(Payslip.driver)).filter(
        Payslip.driver_id == driver_id,
        Payslip.date >= start,
        Payslip.date <= week_end(start),
    )
    if exclude_id is not None:
        query = query.filter(Payslip.id != exclude_id)
    return query.order_by(Payslip.date, Payslip.id).first()


def _lock_driver(driver_id):
    # Imports lock the same driver before checking and saving. The unique
    # database index also protects against writers that do not take this lock.
    driver = Driver.query.filter(Driver.id == driver_id).with_for_update().first()
    if driver is None:
        raise ValueError("Please select a driver that exists in the database.")
    return driver


def _duplicate_message(entry):
    return Markup(
        "A payslip is already recorded for {} on {} in this payroll week. "
        '<a href="{}">Review payslip</a>.'
    ).format(entry.driver.full_name, display_date(entry.date),
             url_for("payslip.add_payslip", item_id=entry.id, tab="edit"))


def _flash_integrity_failure(error, driver_id, on_date, *, category, exclude_id=None):
    constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
    if constraint == _WEEK_UNIQUE_INDEX:
        existing = _existing_week_payslip(driver_id, on_date, exclude_id=exclude_id)
        if existing is not None:
            flash(_duplicate_message(existing), category)
            return
    sqlstate = getattr(error.orig, "sqlstate", None) or getattr(error.orig, "pgcode", None)
    current_app.logger.error(
        "Could not save payslip: %s (SQLSTATE=%s, constraint=%s)",
        type(error.orig).__name__, sqlstate or "unknown", constraint or "unknown",
    )
    flash("The payslip could not be saved because of a database error. Please notify the administrator.", category)


def _render_payslip_page(payslip, item_id, tab, *, edit_values=None):
    drivers = get_entry_drivers()
    payslips = list(Payslip.query.options(joinedload(Payslip.driver)).order_by(Payslip.date.desc()).all())
    return render_template(
        "add_payslip.html", drivers=drivers,
        entry_drivers=with_selected_driver(drivers, payslip.get("driver_id")),
        list=payslips, tab=tab, payslip=payslip, item_id=item_id, type="payslip",
        edit_values=edit_values,
        edit_drivers=(with_selected_driver(drivers, edit_values.get("driver_id"))
                      if edit_values is not None else drivers),
    )


def _clear_resolved_warning(entry_id):
    # The payslip is committed already. A notification-cleanup failure must not
    # tell the user the financial entry failed or ask them to submit it again.
    try:
        check_missing_payslip_has_been_rectified(entry_id)
    except Exception as error:
        db.session.rollback()
        current_app.logger.error("Could not clear missing-payslip warnings for payslip %s (%s)",
                                 entry_id, type(error).__name__)

@payslip_bp.route("/add_payslip/<int:item_id>/<tab>", methods=["GET", "POST"])
def add_payslip(item_id, tab):
    if request.args.get('owner_context') or request.form.get('owner_context'):
        from haulage_app.owner_analysis.corrections import owner_entry_response
        return owner_entry_response('payslip', item_id, tab)

    payslip = {}

    # On GET request, check session for data from a previous successful submission
    # We use .pop() to get the value and remove it, ensuring it's only used once.
    if 'last_payslip_date' in session:
        payslip['date'] = session.pop('last_payslip_date')

    anomaly_id = request.args.get('anomaly_id')
    if anomaly_id:
        anomaly = MissingEntryAnomaly.query.filter(MissingEntryAnomaly.id == anomaly_id).first()
        payslip['date'] = anomaly.date
        payslip['driver_id'] = anomaly.driver_id

    if request.method == "POST":
        driver_id, date_obj = None, None
        try:
            date_str = request.form.get("date")
            date_obj = date_to_db(date_str)
            driver_id = int(request.form.get("driver_id"))
            driver = _lock_driver(driver_id)
            existing = _existing_week_payslip(driver_id, date_obj)
            if existing is not None:
                raise _DuplicatePayslip(existing)
            day = Day.query.filter(Day.date == date_obj, Day.driver_id == driver_id).one()

            new_entry = Payslip(
                day_id = day.id,
                date = date_str,
                driver_id = driver_id,
                total_wage = request.form.get("total_wage"),
                total_cost_to_employer = request.form.get("total_cost_to_employer")
            )
            db.session.add(new_entry)
            db.session.commit()

        except _DuplicatePayslip as error:
            message = _duplicate_message(error.entry)
            db.session.rollback()
            flash(message, "error-msg")
            payslip = request.form
        except NoResultFound:
            db.session.rollback()
            driver_name = driver.full_name
            flash(f"Error adding payslip. No day entry found for {driver_name} on {request.form.get('date')}. Please add a day entry first.", 'error-msg')
            payslip = request.form
        except IntegrityError as error:
            db.session.rollback()
            _flash_integrity_failure(error, driver_id, date_obj, category="error-msg")
            payslip = request.form
        except ValueError as e:
            db.session.rollback()
            flash(str(e), 'error-msg')
            payslip = request.form
        except Exception as error:
            db.session.rollback()
            current_app.logger.error("Could not add payslip (%s)", type(error).__name__)
            flash("The payslip could not be saved. Please notify the administrator.", 'error-msg')
            payslip = request.form
        else:
            flash(f"Entry Success: {new_entry.driver.full_name} - {f.display_date(new_entry.date)}", "success-msg")
            session['last_payslip_date'] = display_date(new_entry.date)
            _clear_resolved_warning(new_entry.id)
            return redirect(url_for('payslip.add_payslip', item_id=item_id, tab=tab))

    return _render_payslip_page(payslip, item_id, tab)


#### OLD ROUTE. KEPT AS NEW ONE NOT TESTED YET.
# @payslip_bp.route("/add_payslip/<int:item_id>/<tab>", methods=["GET", "POST"])
# def add_payslip(item_id, tab):

#     anomaly_id = request.args.get('anomaly_id')
#     search_term = None

#     drivers = list(Driver.query.order_by(Driver.first_name).all())
#     payslips = list(Payslip.query.order_by(Payslip.date.desc()).all())
#     #empty dictionary to be filled with users previous answers if there
#     #are any issues with data submitted
#     payslip = {}
#     if anomaly_id:
#         anomaly = MissingEntryAnomaly.query.filter(MissingEntryAnomaly.id == anomaly_id).first()
#         date = anomaly.date

#         # search_term = f"{registration}, {previous_date} + {registration}, {next_date}"
#         # print(search_term)
#         payslip['date'] = anomaly.date
#         payslip['driver_id'] = anomaly.driver_id

#     if request.method == "POST":
#         try:
#             date_str = request.form.get("date")
#             date_obj = date_to_db(date_str)
#             driver_id = int(request.form.get("driver_id"))
#             day = Day.query.filter(Day.date == date_obj, Day.driver_id == driver_id).one()
#         except NoResultFound:
#             driver_name = Driver.query.filter(Driver.id == driver_id).first().first_name
#             flash(f"Error adding payslip. No day entry found for {driver_name} on {date_str}. Please add a day entry for this driver and date, and re-add the payslip.", 'error-msg')
#             payslip = request.form
#         except Exception as e:
#             flash("An unexpected error occurred. Please notify the administrator. - "+str(e), 'error-msg')
#             payslip = request.form
#         else:
#             try:
#                 new_entry = Payslip(
#                     day_id = day.id,
#                     date = date_str,
#                     driver_id = driver_id,
#                     total_wage = request.form.get("total_wage"),
#                     total_cost_to_employer = request.form.get("total_cost_to_employer")    
#                 )
#                 db.session.add(new_entry)
#                 db.session.commit()
#             except IntegrityError as e:
#                 db.session.rollback()
#                 flash("Payslip entry already exists for this week(Sat to Fri), edit or delete current one.", 'error-msg')
#                 payslip = request.form
#             except ValueError as e:
#                 flash(str(e), 'error-msg')
#                 #retrieve previous answers
#                 payslip = request.form
#             else:
#                 flash(f"Entry Success: {new_entry.driver.full_name} - {f.display_date(new_entry.date)}", "success-msg")
#                 payslip['date'] = new_entry.date
#                 check_missing_payslip_has_been_rectified(new_entry.id)
#     return render_template("add_payslip.html", drivers=drivers, list=payslips, tab=tab, 
#                            payslip=payslip, item_id=item_id, type='payslip')

@payslip_bp.route("/delete_payslip/<int:item_id>", methods=['POST'])
def delete_payslip(item_id):
    if request.args.get('owner_context') or request.form.get('owner_context'):
        from haulage_app.owner_analysis.corrections import owner_mutation_response
        return owner_mutation_response('payslip', item_id, action='delete')
    entry = Payslip.query.get_or_404(item_id)
    db.session.delete(entry)
    db.session.commit()
    flash("Entry deleted", "success-msg")
    return redirect(url_for("payslip.add_payslip", item_id=0, tab='history'))

@payslip_bp.route("/edit_payslip/<int:item_id>", methods=["POST"])
def edit_payslip(item_id):
    if request.args.get('owner_context') or request.form.get('owner_context'):
        from haulage_app.owner_analysis.corrections import owner_mutation_response
        return owner_mutation_response('payslip', item_id, action='edit')
    entry = Payslip.query.get_or_404(item_id)
    driver_id, date_obj = None, None
    try:
        date_obj = date_to_db(request.form.get("date"))
        driver_id = int(request.form.get("driver_id"))
        _lock_driver(driver_id)
        existing = _existing_week_payslip(driver_id, date_obj, exclude_id=entry.id)
        if existing is not None:
            raise _DuplicatePayslip(existing)
        entry.date = request.form.get("date")
        entry.driver_id = driver_id
        entry.total_wage = request.form.get("total_wage")
        entry.total_cost_to_employer = request.form.get("total_cost_to_employer")
        db.session.commit()
    except _DuplicatePayslip as error:
        message = _duplicate_message(error.entry)
        db.session.rollback()
        flash(message, "error-msg-modal")
    except IntegrityError as e:
        db.session.rollback()
        _flash_integrity_failure(e, driver_id, date_obj, category="error-msg-modal", exclude_id=item_id)
    except ValueError as e:
        db.session.rollback()
        flash(str(e), 'error-msg-modal')
    except Exception as error:
        db.session.rollback()
        current_app.logger.error("Could not edit payslip %s (%s)", item_id, type(error).__name__)
        flash("The payslip could not be saved. Please notify the administrator.", "error-msg-modal")
    else:
        flash(f"Entry Success: {entry.driver.full_name} - {f.display_date(entry.date)}", "success-msg")
        return redirect(url_for("payslip.add_payslip", item_id=0, tab='edit'))
    return _render_payslip_page({}, item_id, "edit", edit_values=request.form)
