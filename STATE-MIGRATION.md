# Optional monitoring state migration (0.2.0)

This package was reconstructed after workspace maintenance removed the prior local
archive. It includes the same three agreed workflows; it is not a byte-for-byte
recovery of the previous archive. Review and rehearse before production use.

Existing configuration commands remain read-only. State commands are separate.
All restores default to a dry run; add `--execute` to apply changes. Filesystem
operations require locally mounted application volumes. A kubeconfig/port-forward
alone does not provide filesystem access. The tool does not attach PVCs, scale
workloads, create helper pods or restart applications.

## Alertmanager silences

```bash
bash monitoring-migration-assistant.sh silences-export \
  --url http://127.0.0.1:9093 --output ./silences-backup
bash monitoring-migration-assistant.sh silences-restore \
  --url http://127.0.0.1:19093 --bundle ./silences-backup --dry-run
bash monitoring-migration-assistant.sh silences-restore \
  --url http://127.0.0.1:19093 --bundle ./silences-backup --execute
```

Port-forward the correct services separately. Export retrieves API v2 silences.
Restore skips expired entries and exact semantic duplicates, strips source IDs,
creates missing records, and reads the destination to verify results. Active start
times may be adjusted by Alertmanager; pending start times remain significant.
Partial API failures can leave some silences restored: inspect and rerun. Existing
unrelated silences are never removed. Notification deduplication state is excluded.
Review alert routing and silences in the UI. `--ca-file` and `--token-file` support
HTTPS endpoints. Bearer tokens require HTTPS; redirects are refused.

## Prometheus TSDB

Enable the source Prometheus admin API separately. The local `--data-dir` must
expose the exact same instance as `--url`, including a real `snapshots/` directory
(create it beforehand if absent). Do not use a service balancing multiple replicas.
Keep each shard/replica separate; never merge their blocks.

```bash
bash monitoring-migration-assistant.sh tsdb-export \
  --url http://127.0.0.1:9090 --data-dir /mnt/source-prometheus \
  --output ./prometheus-history
bash monitoring-migration-assistant.sh tsdb-restore \
  --bundle ./prometheus-history --destination /mnt/new-prometheus/data \
  --target-version 3.0.0 --dry-run
# Stop destination Prometheus and prevent controller restarts before executing.
bash monitoring-migration-assistant.sh tsdb-restore \
  --bundle ./prometheus-history --destination /mnt/new-prometheus/data \
  --target-version 3.0.0 --offline --retention-reviewed --execute
```

Use the actual source version, not necessarily the example version. Initial support
requires exact source/target versions; upgrade separately. Export creates a snapshot
with `skip_head=false`, copies blocks, and records version and block time windows.
Mutable WAL/head directories are excluded. Source snapshots are retained: remove
them manually after validating the bundle. Keep output outside the TSDB. Data ingested
after snapshot creation is excluded; coordinate a final snapshot/cutover if needed.

Preflight checks metadata/layout, checksums, destination emptiness, version and space
with a 20% restore buffer. It does not deeply validate block index/chunk bytes, prove
source-volume identity or size future compaction requirements. Review retention
before starting: restored history may otherwise be deleted. Set ownership for the
application UID/GID, start Prometheus, inspect readiness/block loading, and query
representative historical metrics. Configuration `validate` does not test TSDB history.

## Grafana discovery and SQLite

Discovery reads supplied INI and optional effective environment overrides. It does
not query Kubernetes, read Secrets, resolve configuration providers, or discover CLI
overrides. Review those separately. Unresolved configuration returns `unknown`.
Credential values are not emitted. MySQL/PostgreSQL require native tools outside
this assistant; only SQLite backup and restore are automated.

```bash
bash monitoring-migration-assistant.sh grafana-discover \
  --config ./grafana.ini --env-file ./grafana-environment.json
# Stop source Grafana first and expose its SQLite file locally.
bash monitoring-migration-assistant.sh grafana-backup \
  --database /mnt/source-grafana/grafana.db --source-version 11.0.0 \
  --offline --output ./grafana-backup
bash monitoring-migration-assistant.sh grafana-restore \
  --bundle ./grafana-backup --destination /mnt/new-grafana/data \
  --target-version 11.0.0 --dry-run
# Stop destination Grafana and prevent restarts first.
bash monitoring-migration-assistant.sh grafana-restore \
  --bundle ./grafana-backup --destination /mnt/new-grafana/data \
  --target-version 11.0.0 --offline --encryption-config-preserved --execute
```

The optional environment file is a protected JSON object such as
`{"GF_DATABASE_TYPE":"sqlite3","GF_PATHS_DATA":"/var/lib/grafana"}`.
Map the application path reported by discovery to your local mount. Supply the
actual source Grafana version. Backup uses SQLite's backup API, checks integrity
and requires Grafana tables. Restore requires the exact source version and an empty
data directory. Upgrade the application separately.

Preserve original encryption configuration/keys (`security.secret_key` and any key
provider dependencies), provisioning, plugins and configuration separately. They are
not part of the database bundle. The acknowledgement flag does not verify those keys.
Set correct volume ownership before starting. Validate dashboards, users, data sources,
encrypted credentials and Grafana-managed alerting separately.

## Safeguards and remaining manual work

- `--offline` asserts all writers are stopped; the tool cannot prove this. Keep
  applications stopped throughout filesystem restores and prevent controller restarts.
- Restores refuse nonempty destinations. Preserve the original volume for rollback;
  do not erase it to bypass checks. Use a fresh volume or empty application directory.
- Restore stages beside the destination, requiring a writable parent on the same
  filesystem. A host/process crash during final moves can leave a partial destination.
  Keep the application stopped, inspect, then retry into a new empty directory.
- Bundles have protected permissions and SHA-256 checksums, not signatures. Protect
  origin and transport. Interrupted exports lack a valid manifest. Do not edit
  manifests to bypass checks. Links and special files are refused.
- Generic PVC backups, Helm history and external Grafana database automation are
  excluded. State bundles are independent of configuration baselines; existing
  same-cluster validation identity checks remain in force.
- Live application, Kubernetes storage and recovery testing has not been performed.

References: [Prometheus snapshots](https://prometheus.io/docs/prometheus/latest/querying/api/#snapshot),
[storage](https://prometheus.io/docs/prometheus/latest/storage/),
[Grafana backup](https://grafana.com/docs/grafana/latest/administration/back-up-grafana/),
[Alertmanager API](https://github.com/prometheus/alertmanager/blob/main/api/v2/openapi.yaml).
