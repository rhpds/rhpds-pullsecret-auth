#!/usr/bin/env python3
"""Merge registry auth entries from a mounted secret into the global pull-secret."""

import base64
import json
import os
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.request

REGISTRIES_PATH = "/var/run/secrets/rhpds-pullsecret/registries"
SA_TOKEN_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/token"
CA_CERT_PATH = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
HEARTBEAT_PATH = "/tmp/heartbeat"
API_HOST = "https://kubernetes.default.svc"
PULL_SECRET_NS = "openshift-config"
PULL_SECRET_NAME = "pull-secret"
ANNOTATION_KEY = "rhpds-pullsecret-auth/managed-keys"
DEBUG = os.environ.get("MERGE_DEBUG", "false").lower() == "true"
DRY_RUN = os.environ.get("MERGE_DRY_RUN", "false").lower() == "true"
API_TIMEOUT = 30
CONFLICT_RETRY_DELAY = 5
MAX_CONFLICT_RETRIES = 5

try:
    MERGE_INTERVAL = max(30, int(os.environ.get("MERGE_INTERVAL", "600")))
except ValueError:
    MERGE_INTERVAL = 600
    print(f"[warning] invalid MERGE_INTERVAL value, defaulting to {MERGE_INTERVAL}s", flush=True)


def log(msg):
    print(f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {msg}", flush=True)


def write_heartbeat():
    try:
        with open(HEARTBEAT_PATH, "w") as f:
            f.write(str(time.time()))
    except OSError as e:
        log(f"warning: could not write heartbeat: {e}")


def read_sa_token():
    with open(SA_TOKEN_PATH, "r") as f:
        return f.read().strip()


def k8s_request(ssl_ctx, method, path, token, data=None):
    url = f"{API_HOST}{path}"
    headers = {"Authorization": f"Bearer {token}"}
    if method == "PATCH":
        headers["Content-Type"] = "application/strategic-merge-patch+json"

    body = json.dumps(data).encode("utf-8") if data else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, context=ssl_ctx, timeout=API_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_pull_secret(ssl_ctx, token):
    path = f"/api/v1/namespaces/{PULL_SECRET_NS}/secrets/{PULL_SECRET_NAME}"
    return k8s_request(ssl_ctx, "GET", path, token)


def patch_pull_secret(ssl_ctx, token, patch_body):
    path = f"/api/v1/namespaces/{PULL_SECRET_NS}/secrets/{PULL_SECRET_NAME}"
    return k8s_request(ssl_ctx, "PATCH", path, token, patch_body)


def decode_dockerconfigjson(secret):
    encoded = secret["data"][".dockerconfigjson"]
    return json.loads(base64.b64decode(encoded).decode("utf-8"))


def encode_dockerconfigjson(docker_config):
    return base64.b64encode(json.dumps(docker_config).encode("utf-8")).decode("utf-8")


def build_auths_from_registries(registries):
    """Convert plain username/password entries to Docker auth format. Returns None on invalid entries."""
    auths = {}
    for registry, creds in registries.items():
        if not isinstance(creds, dict) or "username" not in creds or "password" not in creds:
            log(f"error: invalid entry for '{registry}': expected username and password fields, aborting merge")
            return None
        username = creds["username"]
        password = creds["password"]
        auth_token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("utf-8")
        auths[registry] = {"auth": auth_token, "email": ""}
    return auths


def read_registries():
    """Read registry credentials from the mounted secret."""
    try:
        with open(REGISTRIES_PATH, "r") as f:
            data = json.loads(f.read())
    except json.JSONDecodeError as e:
        log(f"error: registries secret contains invalid JSON: {e}")
        return None
    if not isinstance(data, dict):
        log(f"error: registries secret has unexpected format: expected dict, got {type(data).__name__}")
        return None
    return data


def run_cleanup(ssl_ctx, token):
    secret = get_pull_secret(ssl_ctx, token)
    resource_version = secret["metadata"]["resourceVersion"]
    annotations = secret.get("metadata", {}).get("annotations") or {}
    managed_keys_json = annotations.get(ANNOTATION_KEY)

    if not managed_keys_json:
        log("cleanup: no managed-keys annotation found, nothing to clean")
        return

    managed_keys = json.loads(managed_keys_json)
    docker_config = decode_dockerconfigjson(secret)
    auths = docker_config.get("auths", {})

    if DEBUG:
        log(f"debug: current auths keys: {sorted(auths.keys())}")
        log(f"debug: managed-keys annotation: {managed_keys}")

    removed = [k for k in managed_keys if k in auths]
    if not removed:
        log(f"cleanup: managed keys {managed_keys} not present in pull-secret, removing annotation")
        if DRY_RUN:
            log("dry-run: would remove annotation only")
            return
        patch_pull_secret(ssl_ctx, token, {
            "metadata": {
                "resourceVersion": resource_version,
                "annotations": {ANNOTATION_KEY: None},
            },
        })
        return

    if DEBUG:
        remaining = [k for k in auths if k not in removed]
        log(f"debug: would remove: {removed}")
        log(f"debug: resulting auths keys: {sorted(remaining)}")

    if DRY_RUN:
        log(f"dry-run: would remove {removed} from pull-secret and clear annotation")
        return

    for key in removed:
        del auths[key]

    docker_config["auths"] = auths

    patch_pull_secret(ssl_ctx, token, {
        "data": {".dockerconfigjson": encode_dockerconfigjson(docker_config)},
        "metadata": {
            "resourceVersion": resource_version,
            "annotations": {ANNOTATION_KEY: None},
        },
    })
    log(f"cleanup: removed {removed}")


def run_merge(ssl_ctx, token):
    registries = read_registries()
    if registries is None:
        return

    if not registries:
        log("merge: empty registries, checking for stale keys to clean up")
        run_cleanup(ssl_ctx, token)
        return

    robot_auths = build_auths_from_registries(registries)
    if robot_auths is None:
        log("merge: aborting due to invalid registry entries")
        return

    current_keys = sorted(robot_auths.keys())

    secret = get_pull_secret(ssl_ctx, token)
    resource_version = secret["metadata"]["resourceVersion"]
    docker_config = decode_dockerconfigjson(secret)
    auths = docker_config.get("auths", {})
    original_auths = json.dumps(auths, sort_keys=True)

    if DEBUG:
        log(f"debug: current auths keys: {sorted(auths.keys())}")
        log(f"debug: intermediary registries: {current_keys}")

    annotations = secret.get("metadata", {}).get("annotations") or {}
    prev_managed_json = annotations.get(ANNOTATION_KEY)
    prev_managed = json.loads(prev_managed_json) if prev_managed_json else []

    if DEBUG and prev_managed:
        log(f"debug: previously managed keys: {prev_managed}")

    stale_keys = [k for k in prev_managed if k not in robot_auths]
    for key in stale_keys:
        if key in auths:
            del auths[key]

    auths.update(robot_auths)

    new_managed_json = json.dumps(current_keys)

    if json.dumps(auths, sort_keys=True) == original_auths and new_managed_json == (prev_managed_json or "[]"):
        log(f"merge: no-op, {current_keys} already in sync")
        return

    if DEBUG:
        if stale_keys:
            log(f"debug: stale keys to remove: {stale_keys}")
        log(f"debug: resulting auths keys: {sorted(auths.keys())}")

    if DRY_RUN:
        if stale_keys:
            log(f"dry-run: would merge {current_keys}, remove stale {stale_keys}")
        else:
            log(f"dry-run: would merge {current_keys}")
        return

    docker_config["auths"] = auths

    patch_pull_secret(ssl_ctx, token, {
        "data": {".dockerconfigjson": encode_dockerconfigjson(docker_config)},
        "metadata": {
            "resourceVersion": resource_version,
            "annotations": {ANNOTATION_KEY: new_managed_json},
        },
    })

    if stale_keys:
        log(f"merge: updated {current_keys}, removed stale {stale_keys}")
    else:
        log(f"merge: updated {current_keys}")


def main():
    for path in (SA_TOKEN_PATH, CA_CERT_PATH):
        if not os.path.exists(path):
            log(f"fatal: required file not found: {path}")
            sys.exit(1)

    ssl_ctx = ssl.create_default_context()
    ssl_ctx.load_verify_locations(CA_CERT_PATH)

    log(f"starting with interval={MERGE_INTERVAL}s, dry_run={DRY_RUN}, debug={DEBUG}")
    conflict_retries = 0
    while True:
        write_heartbeat()
        try:
            token = read_sa_token()
            if os.path.exists(REGISTRIES_PATH):
                run_merge(ssl_ctx, token)
            else:
                run_cleanup(ssl_ctx, token)
            conflict_retries = 0
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                body = "<could not read response body>"
            if e.code == 409:
                conflict_retries += 1
                if conflict_retries <= MAX_CONFLICT_RETRIES:
                    log(f"conflict: pull-secret modified concurrently, retry {conflict_retries}/{MAX_CONFLICT_RETRIES} in {CONFLICT_RETRY_DELAY}s")
                    time.sleep(CONFLICT_RETRY_DELAY)
                    continue
                log(f"conflict: exceeded {MAX_CONFLICT_RETRIES} retries, waiting full interval")
                conflict_retries = 0
            else:
                log(f"K8s API error: {e.code} {e.reason}: {body}")
        except urllib.error.URLError as e:
            log(f"network error: {e.reason}")
        except Exception as e:
            log(f"error: {e.__class__.__name__}: {e}")
            traceback.print_exc()
        time.sleep(MERGE_INTERVAL)


if __name__ == "__main__":
    main()
