"""Phone agent metrics: its own module, so calls (imported by session) can emit."""

from __future__ import annotations

import json
import time

NAMESPACE = "Booqy/PhoneAgent"


def metric(name, value, unit="Count", **dims):
    """CloudWatch Embedded Metric Format (a log line; no PutMetricData)."""
    print(json.dumps({"_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
        "Namespace": NAMESPACE, "Dimensions": [list(dims)] if dims else [[]],
        "Metrics": [{"Name": name, "Unit": unit}]}]}, name: value, **dims}))
