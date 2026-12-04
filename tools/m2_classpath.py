# PR Review Board. Created by Siddharta. MIT License, see LICENSE.
"""Write a classpath made of the newest version of every artifact in ~/.m2/repository."""
import os
import re
import sys

ROOT = os.path.expanduser("~/.m2/repository")
SKIP = ("-sources.jar", "-javadoc.jar", "-tests.jar", "-test-sources.jar")


def version_key(v):
    return [(0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"[.\-_]", v)]


best = {}
for dirpath, _dirs, files in os.walk(ROOT):
    version = os.path.basename(dirpath)
    artifact_dir = os.path.dirname(dirpath)
    artifact = os.path.basename(artifact_dir)
    for f in files:
        if not f.endswith(".jar") or f.endswith(SKIP) or not f.startswith(f"{artifact}-{version}"):
            continue
        current = best.get(artifact_dir)
        if current is None or version_key(version) > version_key(current[0]):
            best[artifact_dir] = (version, os.path.join(dirpath, f))

with open(sys.argv[1], "w") as out:
    out.write(":".join(path for _v, path in sorted(best.values(), key=lambda x: x[1])))
print(f"{len(best)} jars", file=sys.stderr)
