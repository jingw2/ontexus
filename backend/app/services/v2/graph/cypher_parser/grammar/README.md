# Cypher grammar

`CypherLexer.g4` and `CypherParser.g4` are copied unchanged from
[antlr/grammars-v4](https://github.com/antlr/grammars-v4/tree/85e2dd1779ce556111ef98ead5d62a9858e95599/cypher)
at commit `85e2dd1779ce556111ef98ead5d62a9858e95599` (BSD licence, see the file headers;
derived from openCypher).

`../generated/` is produced from them by `backend/scripts/generate_cypher_parser.sh`
(ANTLR 4.13.2, Python3 target). Do not edit the generated files by hand.

The parser is only a recogniser: `app/services/v2/graph/safe_cypher.py` rebuilds every
accepted query itself, so Neo4j never runs text a user or model wrote.
