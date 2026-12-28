"""Thin dataset adapters. Each adapter owns prompts/protocol, and reuses the
shared timing/checkpoint/manifest/bridge modules for everything else."""

from . import bird, ddr, insight

ADAPTERS = {"bird": bird, "insight": insight, "ddr": ddr}

__all__ = ["ADAPTERS", "bird", "insight", "ddr"]
