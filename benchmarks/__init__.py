"""In-repo benchmark harness for the Ontexus product workspace.

Replays the three historical Ontexus benchmark drivers (BIRD Mini-Dev,
InsightBench, DDR-Bench 10-K) against the current workspace. Everything lives
under ``benchmarks/`` and never imports or modifies product code except through
the read-only ``benchmarks.runner.bridge`` that drives the production runtime.
"""
