#!/usr/bin/env bash
# Regenerate app/services/v2/graph/cypher_parser/generated/ from the vendored grammar.
# Needs Docker (no local Java). The ANTLR tool version must match
# antlr4-python3-runtime in requirements.txt.
set -euo pipefail

ANTLR_VERSION=4.13.2
ANTLR_SHA1=7df86c341abb175a0f4b76a7845074cc45f82ff8
HERE="$(cd "$(dirname "$0")/.." && pwd)"
PKG="$HERE/app/services/v2/graph/cypher_parser"
# Docker Desktop / Colima only mount the home directory by default.
WORK="$(mktemp -d "$HOME/.ontexus-antlr.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

curl -sfLo "$WORK/antlr.jar" \
  "https://repo1.maven.org/maven2/org/antlr/antlr4/$ANTLR_VERSION/antlr4-$ANTLR_VERSION-complete.jar"
echo "$ANTLR_SHA1  $WORK/antlr.jar" | shasum -a 1 -c -
cp "$PKG/grammar/CypherLexer.g4" "$PKG/grammar/CypherParser.g4" "$WORK/"

docker run --rm -v "$WORK":/work -w /work eclipse-temurin:17-jre \
  java -jar antlr.jar -Dlanguage=Python3 -visitor -no-listener -o out CypherLexer.g4 CypherParser.g4

cp "$WORK/out/CypherLexer.py" "$WORK/out/CypherParser.py" "$WORK/out/CypherParserVisitor.py" "$PKG/generated/"
echo "regenerated $PKG/generated"
