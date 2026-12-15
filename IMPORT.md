# Configuration import

Import accepts an existing v0.2.0 or v0.3.0 export directory. Python 3.9+ and
kubectl access to the original cluster are required. No Helm release is installed,
uninstalled or modified by this command.

## Sequence

1. Export before uninstalling the legacy runtime; use `--include-secrets` if Secret
   payloads are needed. Resolve collection errors and protect the export directory.
2. Follow Rancher's migration guidance to transition to your own monitoring runtime
   and install rancher-monitoring-dashboards. Preserve CRDs and review storage as
   described in RUNBOOK.md. Import requires the relevant APIs and namespaces to exist.
   Secrets needed at runtime startup can be imported earlier once these prerequisites exist.
3. Review independent-resources.json and helm-owned-review.json against the target
   chart. Import automatically considers only independent resources. Do not edit the
   export/checksum manifest to bypass review; select Helm-owned resources explicitly.
4. Run server dry-run, then repeat with --apply.
5. Run validate and complete functional checks. Perform state restores separately
   following STATE-MIGRATION.md and its stopped-application requirements.

```bash
# Preflight only: performs API reads and Kubernetes server-side dry-run creates.
./monitoring-migration-assistant.sh import \
  --context downstream --baseline ./backup

# Create missing independent resources after successful preflight.
./monitoring-migration-assistant.sh import \
  --context downstream --baseline ./backup --apply

# Opt into exported Secrets and a specific reviewed source Helm-owned resource.
./monitoring-migration-assistant.sh import \
  --context downstream --baseline ./backup --include-secrets \
  --helm-resource PrometheusRule/apps/custom-alerts --apply

./monitoring-migration-assistant.sh validate \
  --context downstream --baseline ./backup --include-secrets \
  --prometheus-url http://127.0.0.1:9090
```

`--helm-resource KIND/NAMESPACE/NAME` is repeatable; identities must occur in
helm-owned-review.json. Secret payloads require secrets.json from an export using
--include-secrets. The import does not replay Helm manifests or values, CRDs,
Prometheus/Alertmanager runtime CRs, workloads, storage, or namespace labels.

## Behavior and limits

- Requires explicit context, matching cluster UID and monitoring namespace, complete
  baseline, and verified checksums. Cross-cluster import and namespace remapping are excluded.
- Supports ServiceMonitor, PodMonitor, PrometheusRule, AlertmanagerConfig, Probe,
  ScrapeConfig, dashboard ConfigMaps and opted-in Secrets.
- Checks namespace existence and every target identity before writing; RBAC/API errors
  fail the command. Validates all missing resources with server-side dry-run first.
- Skips existing resources that contain all exported configuration fields (allowing
  API defaulted fields). Refuses differing resources or resources with Helm/controller
  ownership. It does not overwrite or adopt resources.
- Creates Secrets first. No batch transaction or automatic rollback: if a later create
  fails, earlier creates remain. Successful identities are printed; inspect the error,
  resolve the cause, then rerun. Creation races fail without overwriting the target.
- Does not ensure selector compatibility, correct dashboard datasources, notification
  delivery, or runtime readiness. Run validate and the checks in VALIDATION.md.
- Dry-run requires create permission and may invoke dry-run-capable admission webhooks.
  Checksums detect accidental corruption; they do not authenticate an untrusted export.

## References

- https://ranchermanager.docs.rancher.com/how-to-guides/advanced-user-guides/monitoring-alerting-guides/enable-monitoring
- https://ranchermanager.docs.rancher.com/integrations-in-rancher/monitoring-and-alerting/#_migrating_from_rancher-monitoring_to_rancher-monitoring-dashboards

Rancher's documented migration separates runtime/chart installation from data recovery.
This importer restores configuration; it does not replace that installation sequence.
