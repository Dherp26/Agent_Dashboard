#!/usr/bin/env bash
# PR Review Board. Created by Siddharta. MIT License, see LICENSE.
# Compile a Maven Java checkout and run JUnit 5 test classes without Maven (fast, no mvn needed).
# Only needs the dependencies to be in ~/.m2 already (one earlier Maven build, or a copied ~/.m2).
#
# usage: javatest.sh <repo-dir> <TestClass|package.> [...]
#   e.g. javatest.sh ~/code/my-service com.example.orders.OrderServiceTest
#
# Classpath = newest version of every jar in ~/.m2 (cached). Output goes to <repo-dir>/.javatest/
# (untracked; add it to .git/info/exclude). Exit 0 only if tests were found and all passed.
set -euo pipefail

REPO="$(cd "$1" && pwd)"; shift
[ "$#" -gt 0 ] || { echo "usage: javatest.sh <repo-dir> <TestClass|package.> ..." >&2; exit 2; }
TOOLS="$(cd "$(dirname "$0")" && pwd)"
OUT="$REPO/.javatest"
CP_CACHE="$TOOLS/.m2-classpath.txt"
mkdir -p "$OUT"
grep -qx '.javatest/' "$REPO/.git/info/exclude" 2>/dev/null || \
  { gitdir=$(git -C "$REPO" rev-parse --git-common-dir); echo '.javatest/' >> "$gitdir/info/exclude"; }

if [ ! -s "$CP_CACHE" ] || [ -n "$(find ~/.m2/repository -newer "$CP_CACHE" -name '*.jar' -print -quit)" ]; then
  python3 -I "$TOOLS/m2_classpath.py" "$CP_CACHE"
fi
CP="$(cat "$CP_CACHE")"
# Processor order matters (pom annotationProcessorPaths): Lombok must run before MapStruct.
jar_of() { tr ':' '\n' <<<"$CP" | grep -m1 "/$1/[^/]*/$1-[0-9][^/]*\.jar$"; }
PROC="$(jar_of lombok):$(jar_of mapstruct-processor)"

compile() {  # $1 = output dir, $2 = extra classpath, rest = source roots
  local dest="$1" extra="$2"; shift 2
  rm -rf "$dest"; mkdir -p "$dest"
  local args="$OUT/javac-args-$(basename "$dest").txt" log="$OUT/javac-$(basename "$dest").log"
  printf -- "-cp\n%s\n-processorpath\n%s\n-d\n%s\n-proc:full\n-parameters\n-nowarn\n-Xmaxerrs\n30\n-encoding\nUTF-8\n" \
    "${extra:+$extra:}$CP" "$PROC" "$dest" > "$args"
  find "$@" -name '*.java' >> "$args"
  if javac @"$args" > "$log" 2>&1; then
    return 0
  fi
  grep -v '^Note: ' "$log" | head -60
  return 1
}

echo "== compiling main"
compile "$OUT/main" "" "$REPO/src/main/java" || { echo "MAIN COMPILE FAILED"; exit 1; }
[ -d "$REPO/src/main/resources" ] && cp -r "$REPO/src/main/resources/." "$OUT/main/"
echo "== compiling tests"
compile "$OUT/test" "$OUT/main" "$REPO/src/test/java" || { echo "TEST COMPILE FAILED"; exit 1; }
[ -d "$REPO/src/test/resources" ] && cp -r "$REPO/src/test/resources/." "$OUT/test/"
javac -cp "$CP" -d "$OUT/runner" "$TOOLS/RunTests.java"

echo "== running $*"
cd "$REPO"
java -cp "$OUT/runner:$OUT/test:$OUT/main:$CP" RunTests "$@"
