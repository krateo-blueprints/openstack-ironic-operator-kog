#!/usr/bin/env python3
"""Measure the gap between a generated CRD being UPDATED and its new schema being SERVED.

oasgen#446: a RestDefinition reporting Ready=True means oasgen finished its
reconcile, NOT that the apiserver is answering with the new schema. A consumer
that acts on that readiness -- creating a CR with a newly-added field -- can get
the old contract and a rejection it cannot explain.

Two clocks are sampled, as fast as the apiserver will answer:

  SCHEMA   the CRD object's own spec: is `field` in the served version's
           spec.properties? This is what oasgen wrote.
  HONOURED a server-side dry-run apply of a CR carrying that field: does the
           apiserver ACCEPT it? This is what the apiserver enforces.

           Measured, not assumed: `kubectl apply` uses STRICT decoding, so a
           field absent from the served schema comes back as an explicit
           `strict decoding error: unknown field "spec.<field>"` rather than
           being pruned in silence. I designed this around pruning and the
           calibration run corrected me. The explicit error is the better
           instrument -- "rejected for this exact field" is unambiguous where a
           pruned field has to be inferred from a diff.

The interesting number is HONOURED minus SCHEMA. If it is non-zero there is a
window in which the CRD says one thing and the apiserver does another, which is
exactly what #446 describes. If SCHEMA never flips, the generator did not change
the schema and the run says nothing about the window.

Deliberately does NOT create anything: dry-run only, so it is safe to point at a
cluster holding live state.

THE WATCH IS KEYED ON THE CORE-PROVIDER VERSION (#237). From core-provider 2.13.85
(#457) a removed CRD version stays served for a 5-minute grace window, so a watch of
300 s -- the old default -- is exactly the window it has to see past and can only end
in rc=1. Give `--core-provider X.Y.Z` and the default watch is BASE_WATCH plus that
grace; or give `--seconds` yourself. Versions are compared as integer tuples, never
as strings: as strings 2.13.9 sorts above 2.13.85, which is wrong.

Exit codes: 0 measured gap, 1 the window is larger than the watch (an honest
"too short", kept reachable on purpose), 2 SCHEMA never flipped (a non-result),
64 usage.
"""
import argparse
import json
import subprocess
import sys
import time

TEMPLATE = {
    "apiVersion": None,          # filled from the CRD's served version
    "kind": None,
    "metadata": {"name": "serving-window-probe", "namespace": None},
    "spec": {},
}


BASE_WATCH = 300          # seconds; the pre-grace default, unchanged
GRACE_FROM = (2, 13, 85)  # core-provider #457: removed versions stay served 5 minutes
GRACE_S = 300
RESYNC_S = 180            # core-provider resync period


def parse_version(v):
    """'2.13.85' or 'v2.13.85' -> (2, 13, 85); anything else -> None."""
    parts = v.strip().lstrip("v").split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def assumed_grace(cp):
    """Grace seconds the watch must see past, for a parsed core-provider version."""
    return GRACE_S if cp >= GRACE_FROM else 0


def default_watch(cp):
    return BASE_WATCH + assumed_grace(cp)


def sh(cmd, inp=None):
    r = subprocess.run(cmd, shell=True, input=inp, capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


def crd_state(kubectl, crd, field):
    """(served_version, field_in_schema, resourceVersion) or (None, None, None)."""
    rc, out, _ = sh(f"{kubectl} get crd {crd} -o json")
    if rc != 0 or not out:
        return None, None, None
    d = json.loads(out)
    rv = d["metadata"]["resourceVersion"]
    for v in d["spec"]["versions"]:
        if v.get("served"):
            props = (v["schema"]["openAPIV3Schema"]["properties"]["spec"]
                     .get("properties") or {})
            return v["name"], field in props, rv
    return None, None, rv


def honoured(kubectl, group, version, kind, ns, field, extra):
    """True when the apiserver ACCEPTS a CR carrying `field`.

    Returns (True | False | None, note). False means the apiserver explicitly
    rejected THIS field as unknown -- the served schema does not have it yet.
    None means something else went wrong and the sample is not evidence either
    way, which is kept distinct from False on purpose: a probe that cannot tell
    "the field is not served" from "my request was malformed" would report the
    window closing the moment I fixed my own body.
    """
    body = dict(TEMPLATE)
    body["apiVersion"] = f"{group}/{version}"
    body["kind"] = kind
    body["metadata"] = dict(TEMPLATE["metadata"], namespace=ns)
    body["spec"] = dict(extra)
    body["spec"][field] = "serving-window-probe-value"
    rc, out, err = sh(f"{kubectl} apply --dry-run=server -o json -f -",
                      inp=json.dumps(body))
    if rc == 0:
        return True, ""
    blob = (err or "") + (out or "")
    if f'unknown field "spec.{field}"' in blob:
        return False, ""
    return None, blob.strip().replace("\n", " ")[:140]


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--kubectl")
    ap.add_argument("--crd", help="e.g. nodepowers.baremetal.ogen.krateo.io")
    ap.add_argument("--kind", help="e.g. NodePower")
    ap.add_argument("--field", help="the field only the NEW schema declares")
    ap.add_argument("--namespace", default="openstack")
    ap.add_argument("--required", default="{}",
                    help="JSON of other required spec fields, so the probe validates")
    ap.add_argument("--core-provider", help="core-provider version on the cluster, e.g. 2.13.65; "
                    "sets the default watch (required unless --seconds is given)")
    ap.add_argument("--seconds", type=float, default=None)
    # Default 0: the two kubectl calls already cost ~1.4-2.1s per sample pair
    # against a local kind cluster (measured 2026-11-05), so that is the
    # instrument's resolution and an added sleep only makes it coarser.
    #
    # The first sample can cost ~28s, and the cause is narrower than I first
    # wrote: it is the `apply --dry-run=server` leg fetching OpenAPI v3 schemas,
    # NOT the discovery cache in general. Re-measured: a `get crd -o jsonpath`
    # costs 1.25-2.51s on a first call, so a polling-only probe never pays it.
    # It matters because a one-off ~28s first sample looks exactly like a long
    # serving window, and because it is the leg that only THIS probe uses.
    ap.add_argument("--interval", type=float, default=0.0)
    ap.add_argument("--self-test", "--selftest", dest="self_test", action="store_true",
                    help="run the controls against a stub kubectl; needs no cluster")
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    missing = [f"--{k}" for k in ("kubectl", "crd", "kind", "field") if not getattr(args, k)]
    if missing:
        print(f"  required: {' '.join(missing)}", file=sys.stderr)
        return 64
    cp = parse_version(args.core_provider) if args.core_provider else None
    if args.core_provider and cp is None:
        print(f"  --core-provider {args.core_provider!r} is not X.Y.Z", file=sys.stderr)
        return 64
    if args.seconds is None:
        if cp is None:
            print("  give --core-provider X.Y.Z (or --seconds): from 2.13.85 a removed version "
                  "stays served 5 minutes, so no single default watch fits every cluster",
                  file=sys.stderr)
            return 64
        args.seconds = default_watch(cp)
    if cp is not None:
        print(f"  core-provider {'.'.join(map(str, cp))}: assumed grace {assumed_grace(cp)}s "
              f"(floor {'.'.join(map(str, GRACE_FROM))})")
    print(f"  watch {args.seconds:g}s = {args.seconds / RESYNC_S:.2f} resync periods of {RESYNC_S}s")

    group = args.crd.split(".", 1)[1]
    extra = json.loads(args.required)
    t0 = time.time()
    first_schema = first_honoured = None
    last = None
    samples = 0

    print(f"  watching {args.crd} for spec.{args.field}")
    print(f"  SCHEMA = the CRD says so | HONOURED = a dry-run apply keeps the field\n")
    while time.time() - t0 < args.seconds:
        ver, in_schema, rv = crd_state(args.kubectl, args.crd, args.field)
        hon, note = (None, "")
        if ver:
            hon, note = honoured(args.kubectl, group, ver, args.kind,
                                 args.namespace, args.field, extra)
        samples += 1
        now = round(time.time() - t0, 2)
        state = (ver, in_schema, hon)
        if state != last:
            print(f"  t+{now:7.2f}s  version={ver}  SCHEMA={in_schema}  "
                  f"HONOURED={hon}  rv={rv}" + (f"  [{note}]" if note else ""))
            last = state
        if in_schema and first_schema is None:
            first_schema = now
        if hon is None and note:
            # Surface a malformed probe immediately rather than letting it look
            # like a long window. This fired on the first calibration run.
            print(f"  t+{now:7.2f}s  PROBE ERROR (not evidence): {note}")
        if hon is True and first_honoured is None:
            first_honoured = now
        if first_schema is not None and first_honoured is not None:
            break
        time.sleep(args.interval)

    print(f"\n  samples: {samples}")
    if first_schema is None:
        print("  SCHEMA never flipped -- the generator did not add the field, so this")
        print("  run says NOTHING about the serving window. Not a zero; a non-result.")
        return 2
    if first_honoured is None:
        print(f"  SCHEMA flipped at t+{first_schema}s but a dry-run apply still prunes")
        print(f"  the field after {args.seconds}s -- the window is larger than the watch.")
        if args.seconds < RESYNC_S:
            print(f"  The watch is shorter than one resync period ({RESYNC_S}s): it could not")
            print("  observe a single reconcile, so this says nothing about a recovery.")
        return 1
    gap = round(first_honoured - first_schema, 2)
    print(f"  SCHEMA at t+{first_schema}s | HONOURED at t+{first_honoured}s")
    print(f"  SERVING WINDOW: {gap}s")
    print(f"  (sampled every {args.interval}s, so a gap below that is reported as 0.0")
    print(f"   and means 'smaller than the resolution', not 'absent')")
    return 0


STUB = r"""
import json, sys
mode = sys.argv[1]
argv = sys.argv[2:]
if argv[:2] == ["get", "crd"]:
    props = {"existing": {}} if mode == "absent" else {"existing": {}, "probe": {}}
    print(json.dumps({"metadata": {"resourceVersion": "1"}, "spec": {"versions": [
        {"name": "v1", "served": True,
         "schema": {"openAPIV3Schema": {"properties": {"spec": {"properties": props}}}}}]}}))
    sys.exit(0)
if argv[:1] == ["apply"]:
    sys.stdin.read()
    if mode == "honoured":
        print("{}"); sys.exit(0)
    sys.stderr.write('Error: strict decoding error: unknown field "spec.probe"\n'); sys.exit(1)
sys.exit(99)
"""


def self_test():
    import contextlib
    import io
    import os
    import shlex
    import tempfile
    n = fails = 0

    def check(label, ok):
        nonlocal n, fails
        n += 1
        fails += 0 if ok else 1
        print("  %s %s" % ("ok  " if ok else "FAIL", label))

    # version keying, by value
    check("2.13.65 (the lab) -> no grace, watch 300", default_watch((2, 13, 65)) == 300)
    check("2.13.85 (the floor) -> grace 300, watch 600", default_watch((2, 13, 85)) == 600)
    check("2.13.84 -> no grace", assumed_grace((2, 13, 84)) == 0)
    check("2.13.9 compares as a tuple: below 2.13.85 (as strings it would sort above)",
          parse_version("2.13.9") < GRACE_FROM and "2.13.9" > "2.13.85")
    check("v-prefix accepted", parse_version("v2.13.160") == (2, 13, 160))
    check("not X.Y.Z -> None", parse_version("2.13") is None and parse_version("2.13.x") is None)

    stub = os.path.join(tempfile.mkdtemp(), "kubectl_stub.py")
    with open(stub, "w") as fh:
        fh.write(STUB)

    def drive(mode, extra):
        argv = ["--kubectl", "%s -I %s %s" % (shlex.quote(sys.executable), shlex.quote(stub), mode),
                "--crd", "probes.example.io", "--kind", "Probe", "--field", "probe",
                "--interval", "0.05"] + extra
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = main(argv)
        return rc, buf.getvalue()

    rc, out = drive("rejected", ["--seconds", "1"])
    check("rc=1 still reachable with a short watch (field in schema, never honoured)",
          rc == 1 and "the window is larger than the watch" in out)
    check("a watch under one resync period says so",
          "shorter than one resync period (180s)" in out)
    rc, out = drive("absent", ["--seconds", "0.3"])
    check("rc=2 when SCHEMA never flips", rc == 2 and "Not a zero; a non-result." in out)
    rc, out = drive("honoured", ["--seconds", "5"])
    check("rc=0 with a measured gap", rc == 0 and "SERVING WINDOW:" in out)
    rc, out = drive("honoured", [])
    check("no --core-provider and no --seconds -> refused (64)", rc == 64 and "give --core-provider" in out)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        rc = main(["--crd", "x.example.io"])
    check("missing --kubectl/--kind/--field -> refused (64)",
          rc == 64 and "required: --kubectl --kind --field" in buf.getvalue())
    rc, out = drive("honoured", ["--core-provider", "2.13.x"])
    check("malformed --core-provider -> refused (64)", rc == 64 and "is not X.Y.Z" in out)
    rc, out = drive("honoured", ["--core-provider", "2.13.85"])
    check("the run states the floor it assumed",
          rc == 0 and "core-provider 2.13.85: assumed grace 300s (floor 2.13.85)" in out
          and "watch 600s" in out)
    if fails:
        print("SELF-TEST FAILED")
        return 1
    print("SELF-TEST: %d/%d assertions passed" % (n, n))
    return 0


if __name__ == "__main__":
    sys.exit(main())
