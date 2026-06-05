# rhpds-pullsecret-auth

Helm chart that merges registry auth credentials into the OpenShift global pull-secret, enabling private image pulls across all namespaces without per-app `imagePullSecrets` configuration.

## Problem

Configuring private container registry access on OpenShift requires either adding `imagePullSecrets` to every namespace/service account or manually editing the global pull-secret. Both approaches are error-prone, don't scale, and discourage teams from making image repositories private — creating a security gap.

## Solution

This chart deploys a lightweight controller that:

- Reads plain-text registry credentials from a Kubernetes Secret (synced from Bitwarden Secrets Manager)
- Builds the Docker auth format (`base64(username:password)`)
- Merges the auth entries into the global `pull-secret` in `openshift-config`
- Tracks managed entries via an annotation to ensure safe cleanup — entries not managed by this controller are never touched

Once deployed, switching a public repository to private requires **zero cluster-side changes**.

## Architecture

```
Bitwarden Secrets Manager
        │
        │ (BitwardenSyncSecret operator, polls every 300s)
        ▼
K8s Secret (Opaque, username/password per registry)
        │
        │ (volume mount, Stakater Reloader triggers restart on change)
        ▼
merge.py controller (Deployment, 1 replica)
        │
        │ (K8s API: GET + PATCH with resourceVersion)
        ▼
Global pull-secret (openshift-config/pull-secret)
        │
        │ (MCO propagates to nodes, CRI-O reloads credentials)
        ▼
All pods can pull from private registries
```

### Key features

- **Registry-agnostic** — merges any number of registries; adding/removing a registry means updating the Bitwarden secret only
- **Safe cleanup** — annotation-based tracking ensures only managed entries are removed; OpenShift-installed entries are never touched
- **Optimistic concurrency** — uses `resourceVersion` on PATCH to prevent blind overwrites
- **Credential rotation** — Stakater Reloader triggers immediate re-merge when credentials change
- **Drift detection** — configurable loop interval (default 10 min) re-merges if the pull-secret is manually edited
- **Dry-run mode** — validate behavior via logs before applying changes
- **Debug mode** — detailed logging of current/resulting auth keys for troubleshooting

## Prerequisites

- OpenShift 4.14+ (CRI-O credential reload without node reboot)
- [Bitwarden K8s Secrets Manager](https://github.com/rhpds/bitwarden-k8s-secrets-manager) operator
- [Stakater Reloader](https://github.com/stakater/Reloader)

## Installation

This chart is designed to be deployed via ArgoCD. Add an ArgoCD Application pointing to this repository:

```yaml
sources:
  - helm:
      values: |
        rhpdsPullsecretAuth:
          enable: true
    path: helm
    repoURL: git@github.com:rhpds/rhpds-pullsecret-auth.git
    targetRevision: main
```

Or install directly with Helm:

```bash
helm template rhpds-pullsecret-auth helm/ \
  --set rhpdsPullsecretAuth.enable=true | oc apply -f -
```

## Configuration

### Helm values

| Value                 | Description                                  | Default                              |
| --------------------- | -------------------------------------------- | ------------------------------------ |
| `enable`              | Deploy the chart                             | `false`                              |
| `bitwardenSecretName` | Bitwarden SM secret name                     | `rhpds-pullsecret-clusterpull`       |
| `debug`               | Show current/resulting auth keys in logs     | `false`                              |
| `dryRun`              | Log changes without patching the pull-secret | `false`                              |
| `mergeInterval`       | Seconds between merge checks (minimum 30)    | `600`                                |
| `image.repository`    | Container image                              | `registry.redhat.io/ubi9/python-311` |
| `image.tag`           | Image tag                                    | `1-1779945715`                       |
| `image.pullPolicy`    | Image pull policy                            | `IfNotPresent`                       |

### Bitwarden secret format

Store plain username and password per registry in YAML:

```yaml
quay.io/rhpds:
  username: rhpds+clusterpull
  password: YOUR_TOKEN_HERE
quay.io/other-org:
  username: other+robot
  password: OTHER_TOKEN_HERE
```

The Bitwarden operator converts this YAML to JSON and syncs it into a Kubernetes Secret. The controller reads the JSON, encodes the credentials, and builds the `dockerconfigjson` auth format automatically.

### CRI-O path-based auth matching

CRI-O resolves auth entries by longest path match. An entry for `quay.io/rhpds` takes precedence over `quay.io` for any image under `quay.io/rhpds/*`, while the existing `quay.io` entry (OCM robot) continues to serve OpenShift release images.

## RBAC

The controller uses minimal permissions:

- **Role** in `openshift-config` — `get` + `patch` on secrets, scoped to `resourceNames: ["pull-secret"]`
- **RoleBinding** — binds the Role to the controller's ServiceAccount from the dedicated namespace
- The controller cannot list, create, or delete secrets, and cannot access any secret other than `pull-secret`

## Validation

### First deployment (recommended)

Deploy with `dryRun: true` and `debug: true` to validate behavior via logs before applying:

```yaml
rhpdsPullsecretAuth:
  enable: true
  dryRun: true
  debug: true
```

Check logs:

```bash
oc logs -n rhpds-pullsecret-auth -l app.kubernetes.io/name=rhpds-pullsecret-auth-merge
```

Expected output:

```
[...] starting with interval=600s, dry_run=True, debug=True
[...] debug: current auths keys: ['cloud.openshift.com', 'quay.io', 'registry.connect.redhat.com', 'registry.redhat.io']
[...] debug: intermediary registries: ['quay.io/rhpds']
[...] debug: resulting auths keys: ['cloud.openshift.com', 'quay.io', 'quay.io/rhpds', 'registry.connect.redhat.com', 'registry.redhat.io']
[...] dry-run: would merge ['quay.io/rhpds']
```

Once validated, set `dryRun: false` to apply.

## Contributing

Contributions are welcome. Please open an issue or pull request.
