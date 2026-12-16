# Copyright 2026 The KServe Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import json
import os
import re
import select
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import requests


def compare(namespace, gateway, payload):
    path = os.environ["COMPLETION_PATH"]
    expected = os.environ["VLLM_CPU_IMAGE"]
    out = Path(os.environ["ARTIFACT_DIR"])
    kube = ["kubectl", "-n", namespace]
    pods = subprocess.check_output(
        kube + ["get", "pods", "-l", "kserve.io/component=workload", "-o", "json"]
    )
    (pod,) = json.loads(pods)["items"]
    (main,) = (c for c in pod["spec"]["containers"] if c["name"] == "main")
    (status,) = (c for c in pod["status"]["containerStatuses"] if c["name"] == "main")
    meta = dict(
        path=path,
        image=status["imageID"],
        pod=pod["metadata"]["uid"],
        restarts=status["restartCount"],
        resources=main["resources"],
        readiness=main["readinessProbe"]["httpGet"],
        gateway=gateway,
        payload=payload,
    )
    (out / "workload.json").write_text(json.dumps(meta, indent=2))
    assert main["image"] == expected and meta["image"].endswith(
        expected.split("@")[1]
    ), meta
    assert meta["resources"]["limits"] == {"cpu": "2", "memory": "7Gi"}, meta
    assert meta["readiness"]["scheme"] == "HTTPS" and not meta["restarts"], meta
    assert payload == {
        "model": "facebook/opt-125m",
        "prompt": "KServe is a",
        "max_tokens": 20,
    }
    name = pod["metadata"]["name"]
    proc = subprocess.Popen(
        kube + ["port-forward", "--address=127.0.0.1", f"pod/{name}", ":8000"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert select.select([proc.stdout], [], [], 20)[0], "Port-forward did not start"
        line = proc.stdout.readline()
        match = re.search(r"Forwarding from 127\.0\.0\.1:(\d+) -> 8000", line)
        assert match, line
        local = f"https://127.0.0.1:{match[1]}"
        assert path in {"direct", "gateway"}
        url = (local if path == "direct" else gateway.rstrip("/")) + "/v1/completions"
        for attempt in (1, 2):
            # No transport retries. Each row is one POST, even if the first never returns.
            row = dict(
                path=path,
                attempt=attempt,
                url=url,
                utc=datetime.now(timezone.utc).isoformat(),
            )
            start = time.monotonic()
            try:
                response = requests.post(
                    url,
                    json=payload,
                    timeout=(10, 60),
                    allow_redirects=False,
                    verify=path != "direct",
                )
            except requests.RequestException as exc:
                row.update(outcome=type(exc).__name__, error=str(exc))
            else:
                row.update(
                    outcome=f"HTTP {response.status_code}", body=response.text[:1500]
                )
            row["seconds"] = round(time.monotonic() - start, 3)
            print("FIRST_COMPLETION", json.dumps(row), flush=True)
            with (out / "attempts.jsonl").open("a") as log:
                print(json.dumps(row), file=log)
            if row["outcome"] == "ReadTimeout" and attempt == 1:
                continue
            assert row["outcome"] == "HTTP 200", row
            body = response.json()
            assert (
                body["model"] == payload["model"] and body["choices"][0]["text"].strip()
            ), row
            assert body["usage"]["completion_tokens"] > 0, row
            break
        # These counters separate time in the engine from time seen by the client.
        try:
            metrics = requests.get(local + "/metrics", timeout=5, verify=False)
            (out / "model-metrics.txt").write_text(
                "\n".join(
                    line
                    for line in metrics.text.splitlines()
                    if line.startswith("vllm:") and "_bucket" not in line
                )
            )
        except requests.RequestException as exc:
            print(f"Could not read model metrics: {exc}")
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        with (out / "model.log").open("w") as log:
            subprocess.run(
                kube + ["logs", name, "-c", "main", "--timestamps"],
                stdout=log,
                timeout=30,
                check=False,
            )
