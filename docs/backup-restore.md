# Encrypted nightly backup

The workflow is scheduled for 03:00 UTC on main. Configure the Actions secrets DATABASE_URL with a dedicated read-only Postgres 16 connection using verified TLS, and BACKUP_PASSPHRASE with an independently generated high-entropy single line of at least 32 characters. Escrow it separately from GitHub and retain old versions through backup expiry. Protect workflow changes and restrict manual runs. Review the hosting region and access controls before processing personal data on a hosted runner.

The script streams a custom-format pg_dump into GnuPG AES256 symmetric encryption. No plaintext dump file is written. Each run decrypts into a throwaway isolated Postgres server, restores with exit-on-error and queries the Alembic and callback tables. Only a successful run uploads the encrypted artifact for 90 days, subject to repository policy. This does not back up Redis, roles, external services or application secrets.

## Recovery drill

1. Select the last successful run and download its encrypted artifact on an isolated, trusted machine. Record the run ID and verify the artifact digest against Actions. Obtain the matching passphrase from escrow. Keep application outbound access disabled.
2. Create an empty recovery database with compatible extensions and roles. Set PGSERVICE to a restricted recovery service definition. Verify the target database is disposable. From Bash with pipefail enabled run the following. Let GnuPG prompt securely.

```sh
set -o pipefail
gpg --decrypt backup.dump.gpg | pg_restore --exit-on-error --no-owner --no-privileges --dbname=restore_test
psql -X -d restore_test -c 'SELECT version_num FROM alembic_version; SELECT count(*) FROM callback_requests;'
```

3. Compare counts and sampled IDs with the source inventory. Replay deletion and opt-out records. Verify tenant access, CRM key compatibility, migrations and worker configuration before restoring traffic. Reconcile pending alerts before enabling retries. Record elapsed time and outstanding data loss. Remove the test database under the approved disposal procedure.
4. Alert operations on a missing artifact, failed restore or missed schedule. Preserve the last known-good encrypted backup. Check access, client version, free space and passphrase version before a manual rerun. Never emit the DSN, dump or passphrase to logs.
