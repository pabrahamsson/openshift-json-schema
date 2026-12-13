#!/usr/bin/env python3
"""Build public kubeconform schemas for one OpenShift release, from public sources only (no cluster, no auth).

Usage: build-public.py CONFIG.yaml VERSION OUTDIR [--work DIR]
Writes OUTDIR/v<VERSION>/{standalone-strict,standalone}/<group>/<kind>_<version>.json and provenance.json.
Needs: oc, python3 with pyyaml, k8s-schemas.py next to this script (or K8S_SCHEMAS).
Set GITHUB_TOKEN to avoid GitHub's anonymous API rate limit.
"""
import fnmatch, glob, hashlib, json, os, re, subprocess, sys, tarfile, tempfile, urllib.request
import yaml

yaml.SafeLoader.add_constructor("tag:yaml.org,2002:value", lambda l, n: l.construct_scalar(n))
HERE = os.path.dirname(os.path.abspath(__file__))
CONVERT = os.environ.get("K8S_SCHEMAS", os.path.join(HERE, "k8s-schemas.py"))
IF = re.compile(r"^\s*\{\{-?\s*if\s+\.(\w+)\s*-?\}\}\s*$")
END = re.compile(r"^\s*\{\{-?\s*end\s*-?\}\}\s*$")


PROFILE_NAMES = {"self-managed-high-availability": "SelfManagedHA", "ibm-cloud-managed": "Hypershift"}


def oc(*args):
    r = subprocess.run(["oc", *args], capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"oc {' '.join(args[:3])} failed:\n{r.stderr.strip()}")
    return r.stdout


def fetch(url, dst):
    if not os.path.exists(dst):
        tmp = dst + ".part"
        urllib.request.urlretrieve(url, tmp)
        os.replace(tmp, dst)
    return dst


def render(text, flags):
    """Render Go templates that only use `{{ if .FLAG }}`/`{{ end }}`, with flags from the config.
    Any other construct, or a flag the config doesn't set, is an error: the component changed."""
    out, stack = [], []
    for line in text.splitlines():
        m = IF.match(line)
        if m:
            if m[1] not in flags:
                raise ValueError(f"template flag {m[1]} is not set in the config")
            stack.append(flags[m[1]])
        elif END.match(line):
            stack.pop()
        elif "{{" in line:
            raise ValueError("unsupported template construct: " + line.strip())
        elif all(stack):
            out.append(line)
    if stack:
        raise ValueError("unbalanced if/end")
    return "\n".join(out)


def crds_from_text(text, where, flags=None):
    if "CustomResourceDefinition" not in text:
        return []
    try:
        docs = list(yaml.safe_load_all(text))
    except yaml.YAMLError:
        try:  # `{{` inside YAML strings (alert templates) is fine; only render when plain YAML fails
            docs = list(yaml.safe_load_all(render(text, flags or {})))
        except (yaml.YAMLError, ValueError) as e:
            sys.exit(f"{where}: {e}")
    return [d for d in docs if isinstance(d, dict) and d.get("kind") == "CustomResourceDefinition" and "spec" in d]


def for_major(doc, major):
    """Since 4.23 the payload carries per-major variants (e.g. "4" and "5,6,...,10") of some manifests."""
    mv = doc["metadata"].get("annotations", {}).get("release.openshift.io/major-version")
    return not mv or major in mv.split(",")


def default_featureset(crd, profile, major):
    a = crd["metadata"].get("annotations", {})
    if not for_major(crd, major):
        return False
    fs = a.get("release.openshift.io/feature-set")
    if fs and "Default" not in fs.split(","):
        return False
    # openshift/api manifests carry the profile annotation; payload ones too
    return a.get(f"include.release.openshift.io/{profile}", "true") == "true"


def tar_crds(tgz, globs, flags=None):
    """CRDs from files in a source tarball whose repo-relative path matches one of globs."""
    found = []
    with tarfile.open(tgz) as t:
        for m in t:
            path = m.name.split("/", 1)[-1]
            if m.isfile() and path.endswith((".yaml", ".yml")) and any(fnmatch.fnmatch(path, g) for g in globs):
                text = t.extractfile(m).read().decode()
                if "CustomResourceDefinition" in text:
                    found += [(path, d) for d in crds_from_text(text, f"{os.path.basename(tgz)}:{path}", flags)]
    return found


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--work")]
    cfg_path, version, outdir = args[:3]
    cfg = yaml.safe_load(open(cfg_path))
    work = sys.argv[sys.argv.index("--work") + 1] if "--work" in sys.argv else tempfile.mkdtemp()
    minor = ".".join(version.split(".")[:2])
    major = version.split(".")[0]
    profile = cfg.get("profile", "self-managed-high-availability")
    release = f"quay.io/openshift-release-dev/ocp-release:{version}-{cfg.get('arch', 'x86_64')}"
    os.makedirs(work, exist_ok=True)
    prov = {"openshift": version, "release": release, "sources": {}}

    # 1. release metadata: Kubernetes version and the source commit of every component
    info = json.loads(oc("adm", "release", "info", "-o", "json", release))
    kube = info["displayVersions"]["kubernetes"]["Version"]
    commits = {}
    for line in oc("adm", "release", "info", "--commit-urls", release).splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].startswith("https://github.com/"):
            commits[parts[0]] = parts[1]
    prov["kubernetes"] = kube

    # 2. payload CRDs (highest precedence: what the CVO applies)
    payload, gates, known = {}, set(), set()
    with tempfile.TemporaryDirectory() as tmp:
        oc("adm", "release", "extract", f"--to={tmp}", release)
        # the feature gates a Default cluster of this profile starts with: they decide which APIs components render
        fg = [yaml.safe_load(open(f)) for f in glob.glob(os.path.join(tmp, f"*featureGate-*{PROFILE_NAMES[profile]}-Default.yaml"))]
        fg = [d for d in fg if for_major(d, major)]
        if len(fg) != 1:
            sys.exit(f"expected one Default FeatureGate manifest for {profile} and major {major}, found {len(fg)}")
        for entry in fg[0]["status"]["featureGates"]:
            gates.update(g["name"] for g in entry.get("enabled", []))
            known.update(g["name"] for g in entry.get("enabled", []) + entry.get("disabled", []))
        for f in sorted(glob.glob(os.path.join(tmp, "*.yaml"))):
            for d in crds_from_text(open(f).read(), f):
                if default_featureset(d, profile, major):
                    payload[d["metadata"]["name"]] = d
    prov["sources"]["payload"] = {"image": info.get("digest", release), "crds": len(payload)}
    prov["default_feature_gates"] = sorted(gates)

    # 3. openshift/api: aggregated APIs (openapi.json) + CRD manifests the payload doesn't carry (e.g. ClusterVersion)
    req = urllib.request.Request(f"https://api.github.com/repos/openshift/api/commits/release-{minor}")
    if os.environ.get("GITHUB_TOKEN"):  # CI: avoid the anonymous API rate limit
        req.add_header("Authorization", "Bearer " + os.environ["GITHUB_TOKEN"])
    api_sha = json.load(urllib.request.urlopen(req))["sha"]
    api_tgz = fetch(f"https://codeload.github.com/openshift/api/tar.gz/{api_sha}", os.path.join(work, f"openshift-api-{api_sha}.tgz"))
    # allowlist: openshift/api also holds CRD variants for other topologies (e.g. a Route CRD for
    # MicroShift that would shadow the real aggregated Route), removed SDN types and examples
    wanted = set(cfg.get("openshift_api_crds", []))
    api_crds = {d["metadata"]["name"]: d for _, d in tar_crds(api_tgz, ["*/zz_generated.crd-manifests/*.yaml"])
                if d["metadata"]["name"] in wanted and default_featureset(d, profile, major)}
    if wanted - set(api_crds):
        sys.exit(f"openshift/api {api_sha}: not found: {sorted(wanted - set(api_crds))}")
    with tarfile.open(api_tgz) as t:
        m = next(m for m in t if m.name.endswith("/openapi/openapi.json") and m.name.count("/") == 2)
        openapi = os.path.join(work, f"openshift-api-openapi-{api_sha}.json")
        with open(openapi, "wb") as f:
            f.write(t.extractfile(m).read())
    prov["sources"]["openshift/api"] = {"commit": api_sha, "crds": len(api_crds)}

    # 4. runtime CRDs from component source repos, at the commits in the release
    runtime = {}
    for comp, spec in cfg["components"].items():
        spec = spec if isinstance(spec, dict) else {"paths": spec}
        globs = spec.get("paths")
        for v in spec.get("variants", []):  # first variant whose gate condition holds
            if not v.get("when_any_gate") or gates & set(v["when_any_gate"]):
                globs = v["paths"]
                break
        # template flag values: a gate name (on if Default enables it) or a fixed true/false
        named = {v for v in spec.get("template", {}).values() if isinstance(v, str)}
        named |= {g for v in spec.get("variants", []) for g in v.get("when_any_gate", [])}
        if named - known:  # a typo or a gate this release dropped would silently read as "off"
            sys.exit(f"{comp}: feature gates not in release {version}: {sorted(named - known)}")
        flags = {k: (v in gates if isinstance(v, str) else bool(v)) for k, v in spec.get("template", {}).items()}
        if comp not in commits:
            sys.exit(f"component {comp} is not in release {version}")
        url = commits[comp]
        repo, sha = url.split("/")[3] + "/" + url.split("/")[4], url.rsplit("/", 1)[1]
        tgz = fetch(f"https://codeload.github.com/{repo}/tar.gz/{sha}", os.path.join(work, f"{comp}-{sha}.tgz"))
        found = tar_crds(tgz, globs, flags)
        if not found:
            sys.exit(f"{comp}: no CRDs match {globs}: paths moved? update the config")
        for path, d in found:
            name = d["metadata"]["name"]
            if name in runtime and runtime[name][1]["spec"] != d["spec"]:
                sys.exit(f"{name}: different copies in {runtime[name][0]} and {comp}:{path}: narrow the globs")
            runtime[name] = (f"{comp}:{path}", d)
        prov["sources"][comp] = {"repo": repo, "commit": sha, "paths": globs, "template": flags,
                                 "crds": len({d['metadata']['name'] for _, d in found})}

    # 5. core Kubernetes from the upstream tag the release declares
    swagger = fetch(f"https://raw.githubusercontent.com/kubernetes/kubernetes/v{kube}/api/openapi-spec/swagger.json",
                    os.path.join(work, f"kubernetes-{kube}-swagger.json"))
    prov["sources"]["kubernetes"] = {"tag": f"v{kube}"}

    # precedence: component repos < openshift/api manifests < payload
    merged = {n: d for n, (_, d) in runtime.items()}
    merged.update(api_crds)
    merged.update(payload)
    crds = os.path.join(work, f"crds-{version}.json")
    with open(crds, "w") as f:
        json.dump({"kind": "List", "items": list(merged.values())}, f)
    prov["crds"] = len(merged)

    base = os.path.join(outdir, f"v{version}")
    for variant, extra in (("standalone-strict", []), ("standalone", ["--loose"])):
        dst = os.path.join(base, variant)
        if os.path.exists(dst):
            sys.exit(f"{dst} exists: build into an empty directory")
        subprocess.run([sys.executable, "-I", CONVERT, "--core", "--dirs", *extra, dst, swagger, openapi, crds], check=True)
    files = sorted(glob.glob(os.path.join(base, "standalone-strict", "*", "*.json")))
    prov["schemas"] = len(files)
    prov["sha256"] = hashlib.sha256(b"".join(open(f, "rb").read() for f in files)).hexdigest()
    with open(os.path.join(base, "provenance.json"), "w") as f:
        json.dump(prov, f, indent=2)
    print(json.dumps({k: v for k, v in prov.items() if k != "sources"}), file=sys.stderr)


if __name__ == "__main__":
    main()
