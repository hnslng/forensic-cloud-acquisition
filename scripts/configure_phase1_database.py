#!/usr/bin/env python3
"""Run with sudo in the FCA VM; secrets never appear in process arguments."""
import os
import json
from pathlib import Path
import secrets
import subprocess

ROOT = Path(os.environ.get('FCA_SECRET_ROOT', '/etc/fca/secrets'))
COMPOSE = ['docker', 'compose', '--env-file', os.environ.get('FCA_COMPOSE_ENV', '/etc/fca/compose.env')]
if os.environ.get('FCA_COMPOSE_FILE'):
    COMPOSE += ['-f', os.environ['FCA_COMPOSE_FILE']]


def sql(statement):
    return subprocess.check_output(COMPOSE + ['exec', '-T', 'database', 'psql', '-v', 'ON_ERROR_STOP=1', '-At', '-U', 'fca_bootstrap', '-d', 'fca'], input=statement.encode()).decode()


def main():
    assert os.geteuid() == 0
    os.chdir(os.environ.get('FCA_PROJECT_ROOT', '/opt/fca'))
    for name in ('api', 'migrate'):
        path = ROOT / (name + '_password')
        role = 'fca_' + name
        exists = sql(f"SELECT 1 FROM pg_roles WHERE rolname='{role}';").strip() == '1'
        if exists:
            assert path.exists(), 'Existing role without matching external secret; manual recovery required'
            continue
        if path.exists():
            password = path.read_text().strip()
            if not password or any(c not in '0123456789abcdef' for c in password):
                raise RuntimeError('Invalid preexisting role secret')
        else:
            password = secrets.token_hex(32)
            with path.open('x') as handle:
                handle.write(password + '\n')
        os.chown(path, 0, 10001); path.chmod(0o640)
        sql(f"CREATE ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD '{password}';")
    sql('REVOKE CREATE ON SCHEMA public FROM PUBLIC; GRANT USAGE ON SCHEMA public TO fca_api,fca_migrate; GRANT CREATE ON SCHEMA public TO fca_migrate; ALTER TABLE schema_migrations OWNER TO fca_migrate;')
    if sql('SELECT max(version) FROM schema_migrations;').strip() == '1':
        sql('SET ROLE fca_migrate;\n' + Path('migrations/0002_identity_cases.sql').read_text())
    if sql('SELECT max(version) FROM schema_migrations;').strip() == '2':
        sql('SET ROLE fca_migrate;\n' + Path('migrations/0003_revoke_case_members.sql').read_text())
    if sql('SELECT max(version) FROM schema_migrations;').strip() == '3':
        sql('SET ROLE fca_migrate;\n' + Path('migrations/0004_cloud_account_catalog.sql').read_text())
    if sql('SELECT max(version) FROM schema_migrations;').strip() == '4':
        sql('SET ROLE fca_migrate;\n' + Path('migrations/0005_cloud_auth_attempts.sql').read_text())
    if sql('SELECT max(version) FROM schema_migrations;').strip() == '5':
        sql('SET ROLE fca_migrate;\n' + Path('migrations/0006_acquisitions.sql').read_text())
    if sql('SELECT max(version) FROM schema_migrations;').strip() == '6':
        sql('SET ROLE fca_migrate;\n' + Path('migrations/0007_audit_case_retention.sql').read_text())
    if sql('SELECT max(version) FROM schema_migrations;').strip() == '7':
        sql('SET ROLE fca_migrate;\n' + Path('migrations/0008_file_md5.sql').read_text())
    if sql('SELECT max(version) FROM schema_migrations;').strip() == '8':
        sql('SET ROLE fca_migrate;\n' + Path('migrations/0009_parallelism_profiles.sql').read_text())
    if sql('SELECT max(version) FROM schema_migrations;').strip() == '9':
        sql('SET ROLE fca_migrate;\n' + Path('migrations/0010_acquisition_provenance.sql').read_text())
    # Independent provider secret: never rotate an existing key during deployment.
    rendered = json.loads(subprocess.check_output(COMPOSE + ['--profile', 'application', 'config', '--format', 'json']))
    evidence_root = Path(next(v['source'] for v in rendered['services']['api']['volumes'] if v['target'] == '/evidence'))
    if (evidence_root / '.fca-volume-id').is_file():
        if evidence_root.resolve() != evidence_root: raise RuntimeError('Refusing a symlink evidence root')
        tree=evidence_root / 'FCA-Sicherungen'
        if not tree.exists():
            tree.mkdir(mode=0o700); os.chown(tree,10001,10001)
        if tree.is_symlink(): raise RuntimeError('Refusing a symlink evidence tree')
    cloud_root = Path(next(v['source'] for v in rendered['services']['api']['volumes'] if v['target'] == '/cloud-auth'))
    cloud_root.mkdir(mode=0o700, exist_ok=True)
    if cloud_root.is_symlink():
        raise RuntimeError('Refusing a symlink cloud auth root')
    os.chown(cloud_root, 10001, 10001); cloud_root.chmod(0o700)
    cloud_key = ROOT / 'cloud_master_key'
    if not cloud_key.exists():
        if any(cloud_root.iterdir()):
            raise RuntimeError('Existing provider state without encryption key; manual recovery required')
        with cloud_key.open('x') as handle:
            handle.write(secrets.token_urlsafe(64) + '\n')
        os.chown(cloud_key, 0, 10001); cloud_key.chmod(0o640)
    initial = ROOT / 'initial_admin_password'
    if not initial.exists() and sql("SELECT count(*) FROM users WHERE role='admin';").strip() == '0':
        with initial.open('x') as handle:
            handle.write(secrets.token_urlsafe(24) + '\n')
        os.chown(initial, 0, 10001); initial.chmod(0o640)
    print('Database roles and phase 1 migration configured; no credentials printed.')


if __name__ == '__main__':
    main()
