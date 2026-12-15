# Validation results — v0.3.0

`python3 -m unittest discover -s tests -v`: 44 tests passed.

Includes the 34 existing assessment/export/preparation/state tests and 10 new
configuration import tests: default dry-run, apply, wrong-cluster rejection,
conflict rejection, identical-resource skipping, target Helm ownership rejection,
preflight failure before writes, checksum tampering, explicit source Helm selection,
and Secret opt-in.

Kubernetes calls in import tests are mocked. No live cluster migration or chart
installation was performed. Server-side admission and operator reconciliation must
be validated in a representative test cluster before production use.
