# openshift-json-schema

JSON schemas for every API kind in an OpenShift 4 or 5 release, so tools like
[kubeconform](https://github.com/yannh/kubeconform) can validate OpenShift manifests offline: Route,
MachineConfig, IngressController, NetworkAttachmentDefinition, Gateway API, ClusterExtension and the rest.

Each release directory is self-contained. It covers core Kubernetes, the OpenShift APIs, and the CRDs the
platform creates at runtime, so a single `-schema-location` is enough. Everything is generated from public
sources, with no cluster and no credentials. A scheduled job publishes the latest stable z-stream of each
configured minor.

## Usage

```sh
kubeconform -strict -summary -cache /tmp/kubeconform-cache \
  -schema-location 'https://raw.githubusercontent.com/pabrahamsson/openshift-json-schema/main/v4.22/standalone-strict/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json' \
  manifests/
```

- `v4.22/` always holds the newest published 4.22 z-stream. To pin, use an exact version such as `v4.22.25/`.
- `standalone-strict/` rejects unknown fields, so a typo like `spec.replica` fails. `standalone/` allows unknown fields.
- Core kinds are under `v1/`, because kubeconform puts `v1` in `{{.Group}}` for `apiVersion: v1`.
- Pass `-cache` to fetch each schema once instead of on every run.

## Layout

```
v4.22.25/
  provenance.json                                    # every source and commit used, the feature gates applied
  standalone-strict/
    v1/configmap_v1.json                             # core group
    apps/deployment_v1.json
    route.openshift.io/route_v1.json                 # aggregated OpenShift API
    machineconfiguration.openshift.io/machineconfig_v1.json
    k8s.cni.cncf.io/networkattachmentdefinition_v1.json  # created at runtime by the network operator
  standalone/…
v4.22/                                               # copy of the newest v4.22.z
```

## What's included

| Source | Covers |
|---|---|
| Kubernetes `api/openapi-spec/swagger.json` at the release's Kubernetes tag | Core Kubernetes kinds |
| Release payload (`oc adm release extract`) | CRDs the cluster-version operator applies, for the `Default` feature set and the self-managed HA profile |
| [openshift/api](https://github.com/openshift/api) `openapi/openapi.json` | Aggregated APIs served by openshift-apiserver: Route, BuildConfig, ImageStream, DeploymentConfig, Template, Project, OAuth, User, … |
| Component source repos, at the commits recorded in the release image | CRDs operators create at runtime: OVN-Kubernetes, Multus/NAD, whereabouts, AdminNetworkPolicy, frr-k8s, Gateway API, VolumeSnapshot, OLM v1, APIRequestCount, VolumePopulator |

Some APIs depend on the release's **default feature gates**, read from the payload: for example, EVPN fields
in 4.22 and the OLM v1 CRD variant. Others depend on how a cluster is configured, such as Route
Advertisements. Those are included, so the set is a superset of what any one cluster serves.

**Not included:** operators installed through OLM (OpenShift Pipelines, ODF, cert-manager, …). For those, see
[datreeio/CRDs-catalog](https://github.com/datreeio/CRDs-catalog), or generate schemas from the operator's bundle.

### How the schemas behave

- Unknown fields are rejected in `standalone-strict`, except where the API itself keeps them
  (`x-kubernetes-preserve-unknown-fields`).
- Fields that are `required` but have a `default` aren't treated as required. The API server applies defaults
  before it validates.
- Built-in and aggregated types accept `null` in optional fields (e.g. `creationTimestamp: null` in rendered
  Helm output), as the API server does. CRD fields accept `null` only where the CRD marks them `nullable`.
- Only structure is checked. Admission webhooks, CEL rules (`x-kubernetes-validations`) and references
  between resources are not. Fields that an admission plugin fills in (e.g. SCC `priority`) can show as
  missing.

## How it's built

`build/update.py` finds the latest version of each configured minor in the `stable-4.y` channel of the update
graph. For any version not yet published, it builds the schemas, tests them, and only then adds them and
refreshes the `v4.y` copy. The tests check that every schema is valid Draft 4 (which kubeconform needs), that
everything in `build/fixtures/valid/` passes, and that everything in `build/fixtures/invalid/` fails.

```sh
# needs oc and kubeconform on PATH; uv installs the Python dependencies declared in build/update.py
# (without uv: pip install pyyaml jsonschema, then python3 build/update.py …)
build/update.py                   # publish what's missing
build/update.py --version 4.22.20 # backfill one exact version
build/update.py --dry-run         # rebuild each minor's latest release (newest candidate if not GA) and test it
build/update.py --dry-run 4.23.0-rc.0   # same for exact versions, including release candidates
```

Versions must be exact (`4.22.20`, not `4.22`). Only GA releases can be published. When a version doesn't
exist, the error lists the ones that do.

`build/config/<minor>.yaml` lists, for each component that creates CRDs at runtime, where its CRDs live in its
source repo, and how its templates and manifest variants map to feature gates. That mapping can change
between minors. The build **fails** when a template flag or feature gate isn't recognised, rather than
guessing.

### Adding a minor

You can do this before the minor is GA, by testing against a release candidate.

1. Copy the previous minor's config to `build/config/4.y.yaml`.
2. Run `build/update.py --dry-run 4.y.0-rc.N` (`build/update.py --version 4.y` lists the available
   candidates). If a component changed, the error names the template flag, the feature gate or the paths.
   Check that component's code at the commit `oc adm release info --commit-urls` shows (the config comments
   point to the files), and update the config. Repeat until the tests pass.
3. Open a PR. Until the minor reaches the `stable-4.y` channel, the scheduled job reports "no stable
   releases yet" for it. From then on it publishes the minor like the others.

## Not affiliated with Red Hat

This is a community project. OpenShift is a trademark of Red Hat, Inc. The schemas are derived from
Apache-2.0-licensed sources (Kubernetes, openshift/api and the OpenShift component repositories). The build
tooling is released under the Apache License 2.0, in [LICENSE](LICENSE).

Inspired by [garethr/openshift-json-schema](https://github.com/garethr/openshift-json-schema) (OpenShift up
to 4.1) and [yannh/kubernetes-json-schema](https://github.com/yannh/kubernetes-json-schema).
