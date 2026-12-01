# Payslip payroll-week uniqueness

Payslips are limited to one per driver in each Saturday–Friday payroll week.
The database identifies that week by its actual Saturday date, so the same week
number in different years can be recorded normally. A week spanning December
and January is still one payroll week.

The old `week_number_mtf` column remains for compatibility with older app
releases. Its yearless value no longer determines whether a payslip is a
duplicate. Manual entry and PDF imports use the same calendar-week rule.

## Preparing the production release

Before merging/deploying this change, record the current working Heroku release
and take and verify a database backup. Rehearse the migration on a separate
database first. This change does not require a Heroku stack upgrade.

The existing Procfile release command, `flask --app run:app db upgrade`, applies
revision `e6f4b7a291c0` after `d4a8f6c239b1`. There is no need to generate another
migration with `flask db migrate`.

The migration checks existing payslips before replacing the unique rule. This
read-only query can also be run ahead of deployment:

```sql
SELECT driver_id,
       date - ((EXTRACT(DOW FROM date)::integer + 1) % 7) AS week_start,
       count(*) AS entry_count,
       array_agg(id ORDER BY id) AS payslip_ids
FROM payslip
GROUP BY driver_id, date - ((EXTRACT(DOW FROM date)::integer + 1) % 7)
HAVING count(*) > 1
ORDER BY driver_id, week_start;
```

If this returns rows, review those payslips and decide which records are correct
before retrying deployment. The migration does not delete, combine, change
dates, or recalculate financial records. It stops with the driver IDs, week
dates and payslip IDs to review. Transactional PostgreSQL DDL leaves the old
rule and migration revision intact when this check fails.

During the checks and index creation, a table lock holds writes while allowing
ordinary reads. Replacing the old constraint briefly takes a stronger lock, so
reads can also wait until the transaction finishes. The replacement unique
index is created before the old constraint is removed.

## Codespaces preview

The dedicated review database is created from model metadata and has no
Alembic revision. Update it using `python3 tools/setup_review.py`, as described
in [Codespaces review](codespaces-review.md), instead of replaying production
migrations. The setup applies this one payroll migration to the recognised old
review schema, without stamping, reseeding or editing payslips. An unknown rule
or existing duplicate stops the transaction for review. Fresh samples already
use the new index and do not contain duplicate payslips.

## Recovery

If the release migration fails, inspect its log and confirm which release is
running before taking further action. Keep the recorded working release and
database backup available.

An application release rollback does not require downgrading this migration:
the columns used by the earlier application are retained. A schema downgrade
is intentionally refused if valid new payslips would violate the old yearless
rule, such as corresponding weeks in different years. Existing payslips are
never deleted to make a downgrade succeed.

## Verification

Run the ordinary suite with:

```bash
python -m unittest discover -s tests
```

The PostgreSQL checks create disposable databases on private Unix sockets and
ignore configured application database URLs:

```bash
PAYSLIP_TEST_POSTGRES_BIN=/path/to/postgresql/bin \
  python -m unittest discover -s tests -p test_payslip_pdf_save_postgres.py -v
PAYSLIP_MIGRATION_POSTGRES_BIN=/path/to/postgresql/bin \
  python -m unittest discover -s tests -p test_payslip_week_migration_postgres.py -v
```
