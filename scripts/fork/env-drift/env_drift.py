#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Compare the scylla deploy dir's compose environment with upstream's catalog.

Upstream runs Fluxer as one container: fluxerd starts each part as a child
process, with the environment that fluxer_native/internal/children/catalog.go
describes. Its maps still use compose-style service names and `${VAR:-default}`
expressions, so they are the reference for what each of our compose services
should get.

Reads `docker compose config --no-interpolate --format json` on stdin and
reports, per service:

  missing  catalog sets the variable, our compose doesn't
  extra    our compose sets the variable, catalog doesn't
  value    both set it, to different expressions

It also reports every `${VAR}` that the compose file references but
.env.example doesn't mention.

Entries in allow.txt are differences we intend. A line is
`<service|*> <VAR> <missing|extra|value|undocumented> [# why]`. Any other
difference fails the run, and so does an allow.txt line that matches nothing.
"""

import argparse
import json
import re
import sys
from pathlib import Path

# Catalog children that have no compose service here, or compose services that
# have no catalog child. Neither side is compared.
CATALOG_ONLY = {"postgres"}
COMPOSE_ONLY = {"scylladb", "cassandra-migrate", "pg-migrate", "valkey", "static-proxy"}
# The worker runs inside the api process upstream. Compare it with the api.
COMPOSE_TO_CHILD = {"worker": "api"}

ENTRY = re.compile(r'^\s*"([A-Za-z_][A-Za-z0-9_]*)":\s*("(?:[^"\\]|\\.)*"),?\s*$')
TOP_VAR = re.compile(r"^var (\w+) = (?:with\((\w+), )?map\[string\]string\{\s*$")
CHILD = re.compile(r"^\t([\w.]+|\"[\w-]+\"): (?:with\((\w+), )?(?:map\[string\]string)?\{\s*$")
CONST = re.compile(r'^\s*(\w+)\s*=\s*"([^"]*)"')
VAR_REF = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)")


def go_consts(paths):
    consts = {}
    for path in paths:
        for line in path.read_text().splitlines():
            m = CONST.match(line)
            if m:
                consts[m.group(1)] = m.group(2)
    return consts


def parse_catalog(catalog, spec_dir):
    """Return {child name: {VAR: expression}} with `with(base, ...)` resolved."""
    consts = go_consts([catalog, *sorted(spec_dir.glob("*.go"))])
    tops, children = {}, {}
    current, in_child_env = None, False
    for line in catalog.read_text().splitlines():
        if line.startswith("var childEnv = "):
            in_child_env = True
            continue
        if in_child_env and line == "}":
            in_child_env = False
            continue
        m = TOP_VAR.match(line)
        if m and not in_child_env:
            current = tops[m.group(1)] = dict(tops.get(m.group(2), {}))
            continue
        m = CHILD.match(line) if in_child_env else None
        if m:
            key = m.group(1)
            if key.startswith('"'):
                name = key.strip('"')
            else:
                name = consts.get(key.split(".")[-1])
                if name is None:
                    sys.exit(f"env_drift: catalog child {key} names an unknown constant")
            current = children[name] = dict(tops.get(m.group(2), {}))
            continue
        if line.startswith("}") or line.startswith("\t}"):
            current = None
            continue
        m = ENTRY.match(line)
        if m and current is not None:
            current[m.group(1)] = json.loads(m.group(2))
    if not children:
        sys.exit("env_drift: found no childEnv entries; catalog.go changed shape")
    return children


def load_allow(path):
    allow = {}
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 3 or parts[2] not in {"missing", "extra", "value", "undocumented"}:
            sys.exit(f"env_drift: {path}:{n}: expected `<service|*> <VAR> <kind>`")
        allow[tuple(parts)] = False
    return allow


def env_dict(service):
    env = service.get("environment") or {}
    if isinstance(env, list):
        env = dict(item.split("=", 1) if "=" in item else (item, None) for item in env)
    return env


def main():
    p = argparse.ArgumentParser(description="Compare the scylla deploy dir with upstream's fluxerd catalog.")
    p.add_argument("--catalog", type=Path, required=True)
    p.add_argument("--spec-dir", type=Path, required=True)
    p.add_argument("--compose-file", type=Path, required=True, help="raw compose file, for ${VAR} references")
    p.add_argument("--env-example", type=Path, required=True)
    p.add_argument("--allow", type=Path, required=True)
    args = p.parse_args()

    children = parse_catalog(args.catalog, args.spec_dir)
    services = json.load(sys.stdin)["services"]
    allow = load_allow(args.allow)
    problems = []

    def report(service, var, kind, detail):
        for key in ((service, var, kind), ("*", var, kind)):
            if key in allow:
                allow[key] = True
                return
        problems.append(f"{kind:12} {service:16} {var}{detail}")

    for name in sorted(services):
        if name in COMPOSE_ONLY:
            continue
        child = COMPOSE_TO_CHILD.get(name, name)
        if child not in children:
            problems.append(f"{'service':12} {name:16} has no catalog child (add it to COMPOSE_ONLY?)")
            continue
        ours, theirs = env_dict(services[name]), children[child]
        for var in sorted(theirs.keys() - ours.keys()):
            report(name, var, "missing", f" = {theirs[var]!r}")
        for var in sorted(ours.keys() - theirs.keys()):
            report(name, var, "extra", f" = {ours[var]!r}")
        for var in sorted(ours.keys() & theirs.keys()):
            if (ours[var] or "") != theirs[var]:
                report(name, var, "value", f"\n{'':30}ours:     {ours[var]!r}\n{'':30}catalog:  {theirs[var]!r}")

    for child in sorted(children.keys() - set(services) - CATALOG_ONLY - set(COMPOSE_TO_CHILD.values())):
        problems.append(f"{'service':12} {child:16} is a catalog child with no compose service")

    documented = set(re.findall(r"^#?\s*([A-Za-z_][A-Za-z0-9_]*)=", args.env_example.read_text(), re.M))
    for var in sorted(set(VAR_REF.findall(args.compose_file.read_text())) - documented):
        report("*", var, "undocumented", "")

    for key, used in allow.items():
        if not used:
            problems.append(f"{'stale-allow':12} {' '.join(key)}")

    for line in problems:
        print(line)
    if problems:
        print(f"\n{len(problems)} difference(s) not in {args.allow}", file=sys.stderr)
        return 1
    print("No unexpected differences.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
