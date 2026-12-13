#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["pyyaml", "jsonschema"]
# ///
"""Publish schemas for each new stable z-stream of every configured minor (build/config/<minor>.yaml).

Usage: build/update.py                   build every stable release newer than the newest published one per minor,
                                         test it, refresh the v<minor> aliases
       build/update.py --version 4.22.25  build one exact version (backfill); doesn't move the alias
       build/update.py --test v4.22.25    only test an existing directory
       build/update.py --dry-run          rebuild every minor's latest release (or newest candidate) and test it; publish nothing (PRs)
       build/update.py --dry-run 4.23.0-rc.0   same for given versions, e.g. a release candidate for a new minor

A version is moved into the repo only after its tests pass. Needs: oc, kubeconform, and either uv (the block above
supplies pyyaml + jsonschema) or python3 with them installed.
Writes the commit message for CI to build/.work/commit-msg (absent when nothing changed).
"""
import glob, json, os, re, shutil, subprocess, sys, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(ROOT, "build")
WORK = os.path.join(BUILD, ".work")
TEMPLATE = "{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"


def key(v):
    return [int(x) for x in v.split(".")]


def releases(minor, channel="stable"):
    url = f"https://api.openshift.com/api/upgrades_info/v1/graph?channel={channel}-{minor}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    return [n["version"] for n in json.load(urllib.request.urlopen(req))["nodes"] if n["version"].startswith(minor + ".")]


def latest(minor):
    versions = releases(minor)
    return max(versions, key=key) if versions else None


def order(r):
    return (key(r.split("-")[0]), "-" not in r, r)  # numeric, pre-releases before their GA


def pending(minor):
    """Stable releases to publish, oldest first: all newer than the newest published one, so two releases
    landing between runs are both built. A minor with nothing published yet starts at its latest release;
    older ones are backfilled only on request (--version)."""
    stable = sorted(releases(minor), key=key)
    published = [d[1:] for d in os.listdir(ROOT) if re.fullmatch(rf"v{re.escape(minor)}\.\d+", d)]
    if not published:
        return stable[-1:]
    newest = max(published, key=key)
    return [v for v in stable if key(v) > key(newest)]


def check_version(v, allow_prerelease):
    """Exact release required (4.23.0, or 4.23.0-rc.0 for --dry-run); a bad one gets the real choices."""
    m = re.fullmatch(r"(\d+\.\d+)\.\d+(-[0-9A-Za-z.]+)?", v)
    if m and (allow_prerelease or not m[2]):
        return
    minor = ".".join(v.split(".")[:2])
    found = sorted(set(releases(minor, "stable") + releases(minor, "candidate")), key=order)
    hint = f"available for {minor}: {', '.join(found[-6:])}" if found else f"no {minor} releases found"
    why = "pre-releases can't be published; use --dry-run to test one" if m else "give an exact release"
    sys.exit(f"{v}: {why} ({hint})")


def check_tools():
    missing = [m for m in ("yaml", "jsonschema") if not _importable(m)]
    if missing:
        sys.exit(f"{sys.executable} lacks {', '.join(missing)}. Install them with one of:\n"
                 f"  uv pip install --python {sys.executable} pyyaml jsonschema   # venvs made by `uv venv` have no pip\n"
                 f"  {sys.executable} -m pip install pyyaml jsonschema")
    for tool in ("oc", "kubeconform"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found on PATH")


def _importable(name):
    try:
        __import__(name)
        return True
    except ImportError:
        return False


def kubeconform(schemas, files):
    r = subprocess.run(["kubeconform", "-strict", "-summary", "-output", "json",
                        "-schema-location", os.path.join(schemas, TEMPLATE), *files], capture_output=True, text=True)
    return {x["filename"]: x["msg"] for x in json.loads(r.stdout)["resources"]}  # only non-valid resources are listed


def test(vdir):
    """Every schema compiles (Draft 4, as kubeconform needs); valid fixtures pass and invalid ones fail."""
    import jsonschema
    meta = jsonschema.Draft4Validator(jsonschema.Draft4Validator.META_SCHEMA)
    errors = []
    for f in glob.glob(os.path.join(vdir, "*", "*", "*.json")):
        if next(meta.iter_errors(json.load(open(f))), None):
            errors.append(f"not a valid Draft 4 schema: {os.path.relpath(f, vdir)}")
    valid = sorted(glob.glob(os.path.join(BUILD, "fixtures", "valid", "*.yaml")))
    invalid = sorted(glob.glob(os.path.join(BUILD, "fixtures", "invalid", "*.yaml")))
    for variant in ("standalone-strict", "standalone"):
        bad = kubeconform(os.path.join(vdir, variant), valid)
        errors += [f"{variant}: {os.path.basename(f)} should be valid: {msg[-200:]}" for f, msg in bad.items()]
    caught = kubeconform(os.path.join(vdir, "standalone-strict"), invalid)
    for f in invalid:
        if f not in caught:
            errors.append(f"standalone-strict: {os.path.basename(f)} should be invalid")
        elif "could not find schema" in caught[f]:
            errors.append(f"standalone-strict: {os.path.basename(f)}: {caught[f]}")
    if errors:
        print(f"{vdir}: {len(errors)} test failures", *errors, sep="\n  ", file=sys.stderr)
        return False
    print(f"{os.path.basename(vdir)}: tests passed ({len(valid)} valid, {len(invalid)} invalid fixtures)")
    return True


def build(version, publish=True):
    minor = ".".join(version.split(".")[:2])
    config = os.path.join(BUILD, "config", f"{minor}.yaml")
    dst = os.path.join(ROOT, f"v{version}")
    if publish and os.path.exists(dst):
        return False
    out = os.path.join(WORK, "out")
    shutil.rmtree(os.path.join(out, f"v{version}"), ignore_errors=True)
    if not os.path.exists(config):
        sys.exit(f"{version}: no build/config/{minor}.yaml (see README: Adding a minor)")
    r = subprocess.run([sys.executable, os.path.join(BUILD, "build-public.py"), config, version, out,
                        "--work", os.path.join(WORK, "cache")])
    if r.returncode:
        sys.exit(f"v{version}: build failed (error above)")
    if not test(os.path.join(out, f"v{version}")):
        sys.exit(f"v{version} failed its tests: not published")
    if not publish:
        return False
    shutil.move(os.path.join(out, f"v{version}"), dst)
    return True


def alias(minor, version):
    """v<minor> is a copy of the newest published z-stream (git stores identical files once)."""
    dst = os.path.join(ROOT, f"v{minor}")
    current = os.path.join(dst, "provenance.json")
    if os.path.exists(current) and key(json.load(open(current))["openshift"]) >= key(version):
        return False
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(os.path.join(ROOT, f"v{version}"), dst)
    return True


def main():
    check_tools()
    os.makedirs(WORK, exist_ok=True)
    msg = os.path.join(WORK, "commit-msg")
    if os.path.exists(msg):
        os.remove(msg)
    if sys.argv[1:2] == ["--test"]:
        sys.exit(0 if all([test(os.path.normpath(os.path.join(ROOT, d))) for d in sys.argv[2:]]) else 1)
    if sys.argv[1:2] == ["--dry-run"] and sys.argv[2:]:
        for v in sys.argv[2:]:
            check_version(v, allow_prerelease=True)
            build(v, publish=False)
        return
    if sys.argv[1:2] == ["--dry-run"]:
        for cfg in sorted(glob.glob(os.path.join(BUILD, "config", "*.yaml"))):
            minor = os.path.basename(cfg)[:-5]
            # a minor that isn't GA yet is tested against its newest candidate, so its config PR gets CI
            version = latest(minor) or max(releases(minor, "candidate"), key=order, default=None)
            if version:
                build(version, publish=False)
        return
    if sys.argv[1:2] == ["--version"]:
        for v in sys.argv[2:]:
            check_version(v, allow_prerelease=False)
        added = [v for v in sys.argv[2:] if build(v)]
    else:
        added = []
        for cfg in sorted(glob.glob(os.path.join(BUILD, "config", "*.yaml")), key=lambda p: key(os.path.basename(p)[:-5])):
            minor = os.path.basename(cfg)[:-5]
            for v in pending(minor):
                if build(v):
                    added.append(v)
            version = latest(minor)
            if not version:
                print(f"{minor}: no stable releases yet")
                continue
            if alias(minor, version):
                print(f"v{minor} -> v{version}")
                if version not in added:
                    added.append(f"v{minor} alias")
    if added:
        with open(msg, "w") as f:
            f.write("Add schemas for OpenShift " + ", ".join(added) + "\n")
        print("changed:", ", ".join(added))
    else:
        print("nothing to do")


if __name__ == "__main__":
    main()
