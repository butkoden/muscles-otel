# OTel RC checklist

The telemetry RC has a deliberately neutral scope: in-memory provider and
framework hooks, with exporters added later behind an optional integration.

```bash
PYTHONPATH=../muscles/src:src python -m pytest -q
python -m build --wheel --sdist
```

Verify disabled zero-record mode, lifecycle/action/server spans, error status,
recursive redaction and no duplicate handler dispatch. Production exporter
configuration is intentionally outside this package's default dependencies.
