#!/usr/bin/env python3
"""Read the tailnet policy offline: parse HuJSON, work out who reaches what, compare with a live copy.

  ./policy.py compare LIVE_FILE   compare a private copy of the live policy with the public file

`compare` ignores comments, layout and group members, and names only where the two differ, never the
values, so its output holds no logins. Exit codes: 0 same meaning, 1 different, 2 can't read a file.

Stdlib only. It understands the grant forms this policy uses and refuses anything else, so a new form
can't be silently misread.
"""
import json
import re
import sys
from pathlib import Path

POLICY = Path(__file__).resolve().parents[2] / "tailscale" / "policy.example.hujson"
TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/|,(?=(?:\s|//[^\n]*|/\*.*?\*/)*[}\]])', re.S)


def loads(text):
    """HuJSON to Python: drop comments and trailing commas, leave strings alone."""
    return json.loads(TOKEN.sub(lambda m: m[0] if m[0].startswith('"') else " ", text))


def reach(policy, src):
    """{dst: {"tcp:22", ...}} for one source selector, from the grants that name it."""
    out = {}
    for grant in policy.get("grants", []):
        extra = set(grant) - {"src", "dst", "ip"}
        if extra:
            raise ValueError(f"grant uses fields this reader doesn't know: {sorted(extra)}")
        for ip in grant["ip"]:
            if ip != "*" and not re.fullmatch(r"tcp:\d+", ip):
                raise ValueError(f"grant uses a port form this reader doesn't know: {ip}")
        if src in grant["src"] or "*" in grant["src"]:
            for dst in grant["dst"]:
                out.setdefault(dst, set()).update(grant["ip"])
    return out


def allows(policy, src, target):
    """Would the grants let `src` open TCP to `target` ("tag:server:22")?"""
    dst, port = target.rsplit(":", 1)
    got = reach(policy, src)
    ports = got.get(dst, set()) | got.get("*", set())
    return "*" in ports or f"tcp:{port}" in ports


def failed_tests(policy):
    """The policy's own "tests" that its grants don't satisfy, as readable lines."""
    bad = []
    for test in policy.get("tests", []):
        for want, key in ((True, "accept"), (False, "deny")):
            bad += [f'{test["src"]} should {key} {t}' for t in test.get(key, []) if allows(policy, test["src"], t) != want]
    return bad


def differences(public, live):
    """Where two policies differ in meaning. Positions and section names only, never values."""
    out = []
    for section in sorted(set(public) | set(live)):
        if section not in live or section not in public:
            out.append(f"{section}: only in the {'public file' if section in public else 'live policy'}")
            continue
        a, b = public[section], live[section]
        if section == "groups":
            if set(a) != set(b):
                out.append("groups: the group names differ")
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                out.append(f"{section}: {len(a)} in the public file, {len(b)} live")
            out += [f"{section}[{i}]: differs" for i, (x, y) in enumerate(zip(a, b)) if x != y]
        elif a != b:
            out.append(f"{section}: differs")
    return out


def main(argv):
    if len(argv) != 2 or argv[0] != "compare":
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        public, live = loads(POLICY.read_text()), loads(Path(argv[1]).read_text())
    except (OSError, ValueError) as e:
        print(f"policy.py: can't read a policy ({type(e).__name__})", file=sys.stderr)
        return 2
    diffs = differences(public, live)
    print("\n".join(diffs) if diffs else "Same meaning (comments, layout and group members not compared).")
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
