"""Explicit maintenance entry: migrate, provision a LOGIN, prepare shared data.

Run separately from the web process. Passwords come only from deployment DSNs.
"""
from __future__ import annotations

from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from backend.infrastructure.postgres.database import PostgresDatabase
from backend.infrastructure.postgres.migrations import run_migrations
from backend.infrastructure.postgres.schema import RECORDS_MIGRATIONS


def provision_runtime_role(admin: PostgresDatabase, runtime_dsn: str) -> PostgresDatabase:
    if admin.enforce_rls:
        raise ValueError("Provisioning requires an explicit maintenance connection")
    runtime_info = conninfo_to_dict(runtime_dsn)
    admin_info = conninfo_to_dict(admin.dsn)
    for key in ('host', 'port', 'dbname'):
        if runtime_info.get(key) != admin_info.get(key):
            raise ValueError("Maintenance and runtime must target the same database")
    name, password = runtime_info.get('user'), runtime_info.get('password')
    if not name or not password or name == admin_info.get('user'):
        raise ValueError("Runtime requires its own LOGIN and deployment supplied password")
    run_migrations(admin, RECORDS_MIGRATIONS)
    with admin.transaction() as connection:
        existing = connection.execute('SELECT 1 FROM pg_roles WHERE rolname=?', (name,)).fetchone()
        if existing is None:
            connection.raw.execute(sql.SQL('CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD {}').format(sql.Identifier(name), sql.Literal(password)))
        else:
            # Inspect all reachable roles before granting anything. Never reset passwords.
            row = connection.execute("""WITH RECURSIVE reachable(oid) AS (
                SELECT oid FROM pg_roles WHERE rolname=? UNION
                SELECT m.roleid FROM pg_auth_members m JOIN reachable r ON m.member=r.oid)
                SELECT EXISTS (SELECT 1 FROM pg_roles r JOIN reachable p ON p.oid=r.oid
                    WHERE r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication
                    OR r.rolname IN ('pg_read_server_files','pg_write_server_files','pg_execute_server_program')
                    OR EXISTS (SELECT 1 FROM pg_namespace n WHERE n.nspowner=r.oid AND n.nspname=current_schema())
                    OR EXISTS (SELECT 1 FROM pg_database d WHERE d.datdba=r.oid AND d.datname=current_database())
                    OR EXISTS (SELECT 1 FROM pg_class c WHERE c.relowner=r.oid AND c.relkind IN ('r','p')))
            """, (name,)).fetchone()
            if row[0]:
                raise ValueError("Existing runtime role is unsafe")
        connection.raw.execute(sql.SQL('GRANT fitlife_app TO {}').format(sql.Identifier(name)))
    runtime = PostgresDatabase(runtime_dsn, schema=admin.schema, enforce_rls=True)
    runtime.ping()
    return runtime


def main():
    from backend.config import get_settings
    from backend.infrastructure.postgres.runtime import get_admin_database
    from backend.infrastructure.startup import run_startup
    settings = get_settings()
    admin = get_admin_database()
    provision_runtime_role(admin, settings.database_url)
    run_startup(admin)
    print('Maintenance complete; independent runtime LOGIN validated')


if __name__ == '__main__':
    main()
