"""Enforce one payslip per driver and actual Saturday-start payroll week.

Revision ID: e6f4b7a291c0
Revises: d4a8f6c239b1

The historical computed week number is retained for older application releases.
No payslip rows or amounts are changed. Existing conflicting rows stop either
direction before its first schema change, so they can be reviewed explicitly.
"""

from alembic import op
import sqlalchemy as sa


revision = "e6f4b7a291c0"
down_revision = "d4a8f6c239b1"
branch_labels = None
depends_on = None

_INDEX = "_driver_payroll_week_payslip_ux"
_LEGACY_CONSTRAINT = "_driver_week_payslip_uc"
_WEEK_START = "(date - ((EXTRACT(DOW FROM date)::integer + 1) % 7))"


def _locked_bind():
    if op.get_context().as_sql:
        raise RuntimeError("Run this migration online so existing payslips can be checked safely.")
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        raise RuntimeError("The payslip payroll-week migration requires PostgreSQL.")
    # Keep inserts/edits from racing the duplicate check and index replacement.
    # Reads can continue during the checks. Replacing the old constraint takes
    # a stronger lock briefly; all locks are released with the transaction.
    bind.execute(sa.text("LOCK TABLE payslip IN SHARE ROW EXCLUSIVE MODE"))
    return bind


def _refuse_conflicts(bind, expression, label, message):
    conflicts = bind.execute(sa.text(f"""
        SELECT driver_id, {expression} AS week_key, count(*) AS entry_count,
               (array_agg(id ORDER BY id))[1:10] AS payslip_ids
        FROM payslip
        GROUP BY driver_id, {expression}
        HAVING count(*) > 1
        ORDER BY driver_id, week_key
        LIMIT 5
    """)).mappings().all()
    if conflicts:
        details = "; ".join(
            f"driver_id={row['driver_id']}, {label}={row['week_key']}, "
            f"count={row['entry_count']}, payslip_ids={row['payslip_ids']}"
            for row in conflicts
        )
        raise RuntimeError(
            f"{message} Review the listed payslips before retrying. "
            f"No payslip data or schema has been changed. Examples: {details}"
        )


def upgrade():
    bind = _locked_bind()
    _refuse_conflicts(
        bind, _WEEK_START, "week_start",
        "Cannot enforce payroll-week uniqueness: a driver has multiple payslips "
        "in the same Saturday-Friday week.",
    )
    # The replacement protection is installed before removing the old rule.
    op.create_index(_INDEX, "payslip", ["driver_id", sa.text(_WEEK_START)], unique=True)
    op.drop_constraint(_LEGACY_CONSTRAINT, "payslip", type_="unique")


def downgrade():
    bind = _locked_bind()
    _refuse_conflicts(
        bind, "week_number_mtf", "legacy_week_number",
        "Cannot restore the old yearless payslip rule: a driver has multiple "
        "payslips with the same historical week number, possibly in different years.",
    )
    # Keep the new protection when legitimate newer records prevent a downgrade.
    op.create_unique_constraint(_LEGACY_CONSTRAINT, "payslip", ["driver_id", "week_number_mtf"])
    op.drop_index(_INDEX, table_name="payslip")
