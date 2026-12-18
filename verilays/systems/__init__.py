"""Systems the worker checks an action against: one file per system.

A system file has:
  a check          what its decorator saves in the action's `check` (PostgresCheck). It extends
                   SystemCheck (systems/base.py), or DBCheck (systems/db.py) for a database, and adds
                   where the record lives (table)
  a System         (Postgres) sets env_prefix and check_class, and fills in connect(value, env),
                   which opens the system read-only, and check(client, check, params, result, row) → CheckResult;
                   is_down and close too when it holds a connection. System.verify_from_saved reads the
                   variable (VERILAYS_<SYSTEM>, VERILAYS_<SYSTEM>_<INSTANCE>, or the one env_var names)
                   and connects once per pass.

Add YourSystem().verify_from_saved to SYSTEMS below.
"""
from verilays.systems import calcom, google_calendar, mews, mongodb, mysql, postgres, stripe

# The row's `system` column → that system's verify_from_saved.
SYSTEMS = {"postgres": postgres.Postgres().verify_from_saved, "mysql": mysql.MySQL().verify_from_saved,
           "mongodb": mongodb.MongoDB().verify_from_saved,
           "google_calendar": google_calendar.GoogleCalendar().verify_from_saved, "stripe": stripe.Stripe().verify_from_saved,
           "mews": mews.Mews().verify_from_saved, "calcom": calcom.Calcom().verify_from_saved}
