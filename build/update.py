#!/usr/bin/env python3
"""Publish schemas for the latest stable z-stream of every configured minor (build/config/<minor>.yaml).

Usage: build/update.py                   build what's missing, test it, refresh the v<minor> aliases
       build/update.py --version 4.22.25  build one exact version (backfill); doesn't move the alias
       build/update.py --test v4.22.25    only test an existing directory
       build/update.py --dry-run          rebuild every minor's latest release and test it; publish nothing (PRs)

A version is moved into the repo only after its tests pass. Needs: oc, kubeconform, python3 with pyyaml + jsonschema.
Writes the commit message for CI to build/.work/commit-msg (absent when nothing changed).
"""
import glob, json, os, shutil, subprocess, sys, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD = os.path.join(ROOT, "build")
WORK = os.path.join(BUILD, ".work")
TEMPLATE = "{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"


def key(v):
    return [int(x) for x in v.split(".")]


def latest(minor):
    url = f"https://api.openshift.com/api/upgrades_info/v1/graph?channel=stable-{minor}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    versions = [n["version"] for n in json.load(urllib.request.urlopen(req))["nodes"] if n["version"].startswith(minor + ".")]
    return max(versions, key=key) if versions else None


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
    subprocess.run([sys.executable, os.path.join(BUILD, "build-public.py"), config, version, out,
                    "--work", os.path.join(WORK, "cache")], check=True)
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
    os.makedirs(WORK, exist_ok=True)
    msg = os.path.join(WORK, "commit-msg")
    if os.path.exists(msg):
        os.remove(msg)
    if sys.argv[1:2] == ["--test"]:
        sys.exit(0 if all([test(os.path.normpath(os.path.join(ROOT, d))) for d in sys.argv[2:]]) else 1)
    if sys.argv[1:2] == ["--dry-run"]:
        for cfg in sorted(glob.glob(os.path.join(BUILD, "config", "*.yaml"))):
            version = latest(os.path.basename(cfg)[:-5])
            if version:
                build(version, publish=False)
        return
    if sys.argv[1:2] == ["--version"]:
        added = [v for v in sys.argv[2:] if build(v)]
    else:
        added = []
        for cfg in sorted(glob.glob(os.path.join(BUILD, "config", "*.yaml")), key=lambda p: key(os.path.basename(p)[:-5])):
            minor = os.path.basename(cfg)[:-5]
            version = latest(minor)
            if not version:
                print(f"{minor}: no stable releases yet")
                continue
            if build(version):
                added.append(version)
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
