#!/usr/bin/env python3
"""Generate kubeconform schemas (<group>-<kind>-<version>.json, lowercase) into OUTDIR from
  - CRD lists:          oc get crd -o json
  - OpenAPI v3 docs:    oc get --raw /openapi/v3/apis/<group>/<version>   (aggregated APIs, e.g. Route)
  - OpenAPI v2 doc:     openshift/api openapi/openapi.json                 (same, offline)
  - Kubernetes swagger: kubernetes/kubernetes api/openapi-spec/swagger.json  (core kinds, with --core)
Usage: k8s-schemas.py [--core] [--loose] [--dirs] OUTDIR FILE.json [FILE.json ...]   (stdlib only)
  --core   also write core Kubernetes kinds (normally taken from kubeconform's default location)
  --loose  don't reject unknown fields (the "standalone" variant; default is strict)
  --dirs   write <group>/<kind>_<version>.json instead of <group>-<kind>-<version>.json
Use with: kubeconform -strict -schema-location default \
            -schema-location 'OUTDIR/{{.Group}}-{{.ResourceKind}}-{{.ResourceAPIVersion}}.json'
     or, with --dirs:       'OUTDIR/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
"""
import json, os, re, sys

SCHEMA_MAPS = ("properties", "patternProperties", "definitions")   # name -> schema
SCHEMA_LISTS = ("allOf", "anyOf", "oneOf")
OPTS = set()  # --core / --loose / --dirs


def nullable(prop):
    if isinstance(prop.get("type"), str):
        return dict(prop, type=[prop["type"], "null"])
    if "$ref" in prop or "allOf" in prop:
        return {"anyOf": [{"type": "null"}, prop]}
    return prop


def strict(s, null_optional=False):
    """Walk a schema (and only schemas: a field *named* "properties" is not a keyword).
    null_optional: built-in types accept null for optional fields (e.g. `creationTimestamp: null`
    in rendered Helm output), as the apiserver treats it as unset."""
    if not isinstance(s, dict):
        return s
    walk = lambda x: strict(x, null_optional)
    if s.get("x-kubernetes-int-or-string") or s.get("format") == "int-or-string":
        return {"oneOf": [{"type": "string"}, {"type": "integer"}]}
    out = {}
    for k, v in s.items():
        if k in SCHEMA_MAPS and isinstance(v, dict):
            out[k] = {n: walk(x) for n, x in v.items()}
        elif k in SCHEMA_LISTS or (k == "items" and isinstance(v, list)):
            out[k] = [walk(x) for x in v]
        elif k in ("items", "additionalProperties", "not") and isinstance(v, dict):
            out[k] = walk(v)
        else:
            out[k] = v
    # unknown fields fail under -strict, unless the API itself keeps them
    if "--loose" not in OPTS and "properties" in out and "additionalProperties" not in out \
            and not s.get("x-kubernetes-preserve-unknown-fields"):
        out["additionalProperties"] = False
    # the apiserver applies defaults before validating, so a defaulted field is never missing
    if "required" in out:
        props = out.get("properties", {})
        out["required"] = [r for r in out["required"] if "default" not in props.get(r, {})]
        if not out["required"]:
            del out["required"]
    if s.get("nullable") and isinstance(out.get("type"), str):
        out["type"] = [out["type"], "null"]
    if null_optional and isinstance(out.get("properties"), dict):
        req = set(out.get("required", []))
        out["properties"] = {n: p if n in req or not isinstance(p, dict) else nullable(p) for n, p in out["properties"].items()}
    return out


def write(outdir, group, kind, version, schema):
    # kubeconform's {{.Group}} is the part of apiVersion before "/", so it is "v1" for core kinds
    group = group or version
    name = (f"{group}/{kind}_{version}" if "--dirs" in OPTS else f"{group}-{kind}-{version}").lower() + ".json"
    os.makedirs(os.path.dirname(os.path.join(outdir, name)), exist_ok=True)
    with open(os.path.join(outdir, name), "w") as f:
        json.dump(schema, f)
    return name


# Kinds whose required fields admission fills in before the CRD schema is checked, so manifests
# may omit them. SCC: the SCC admission plugin round-trips the object through its Go type.
ADMISSION_DEFAULTED = {("security.openshift.io", "SecurityContextConstraints")}


def from_crds(outdir, doc):
    for crd in doc["items"]:
        spec = crd["spec"]
        for v in spec["versions"]:
            schema = v.get("schema", {}).get("openAPIV3Schema")
            if schema and (spec["group"], spec["names"]["kind"]) in ADMISSION_DEFAULTED:
                schema = {k: x for k, x in schema.items() if k != "required"}
            if schema and v.get("served", True):
                if "properties" in schema:  # some CRDs omit the envelope; root stays strict so `sepc:` still fails
                    envelope = {"apiVersion": {"type": "string"}, "kind": {"type": "string"}, "metadata": {"type": "object"}}
                    schema = dict(schema, properties={**envelope, **schema["properties"]})
                yield write(outdir, spec["group"], spec["names"]["kind"], v["name"], strict(schema))


# Aggregated (non-CRD) OpenShift API groups. openshift/api's openapi.json (v2) has no GVK
# extension, so the GVK comes from the definition name: com.github.openshift.api.<g>.<v>.<Kind>
# shortcut: fixed list, extend it if a release adds an aggregated group
AGGREGATED = ("apps", "authorization", "build", "image", "oauth", "project", "quota", "route", "security", "template", "user")
V2_NAME = re.compile(r"^com\.github\.openshift\.api\.(%s)\.(v\w+)\.(\w+)$" % "|".join(AGGREGATED))


def gvks(name, s):
    if "x-kubernetes-group-version-kind" in s:  # v3 from a live apiserver
        return s["x-kubernetes-group-version-kind"]
    m = V2_NAME.match(name)
    if m and {"apiVersion", "kind", "metadata"} <= set(s.get("properties", {})):
        return [{"group": m[1] + ".openshift.io", "version": m[2], "kind": m[3]}]
    return []


def from_openapi(outdir, doc):
    v3 = "components" in doc
    raw, prefix = (doc["components"]["schemas"], "#/components/schemas/") if v3 else (doc["definitions"], "#/definitions/")
    schemas = {n: strict(s, null_optional=True) for n, s in raw.items()}

    def reachable(name, seen):
        if name not in seen:
            seen.add(name)
            for ref in re.findall('"%s([^"]+)"' % re.escape(prefix), json.dumps(schemas[name])):
                reachable(ref, seen)
        return seen

    for name, s in schemas.items():
        for gvk in gvks(name, s):
            # core types come from kubeconform's default location unless --core;
            # DeleteOptions/WatchEvent are repeated in every group
            if (not gvk["group"] and "--core" not in OPTS) or not name.endswith("." + gvk["kind"]) or gvk["kind"] in ("DeleteOptions", "WatchEvent"):
                continue
            # $refs are JSON pointers into this file: embed exactly what this kind uses
            deps = {d: schemas[d] for d in sorted(reachable(name, set()) - {name})}
            out = dict(s, **({"components": {"schemas": deps}} if v3 else {"definitions": deps}))
            yield write(outdir, gvk["group"], gvk["kind"], gvk["version"], out)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    OPTS.update(a for a in sys.argv[1:] if a.startswith("--"))
    if OPTS - {"--core", "--loose", "--dirs"}:
        sys.exit(f"unknown option {OPTS - {'--core', '--loose', '--dirs'}}")
    outdir, files = args[0], args[1:]
    os.makedirs(outdir, exist_ok=True)
    n = 0
    docs = [json.load(open(p)) for p in files]
    # CRD lists last: where a group mixes CRDs and aggregated types (e.g. SCC), the CRD schema wins
    for doc in sorted(docs, key=lambda d: "items" in d):
        gen = from_crds if "items" in doc else from_openapi  # oc returns kind: List
        for name in gen(outdir, doc):
            n += 1
    print(f"{n} schemas written to {outdir}")
