"""Restricted Python sandbox for InsightBench's raw code tool.

Ported from the frozen Insight driver's ``_run_restricted_python`` so the
harness no longer imports a helper from an old script path. The InsightBench
package directory is configurable through ``ONTEXUS_BENCH_INSIGHTBENCH_DIR``
(or ``ONTEXUS_BENCH_EVO_ROOT``), defaulting to a relative path under the evo
root when available.
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

_ALLOWED_IMPORTS = {
    "pandas", "numpy", "matplotlib", "matplotlib.pyplot", "seaborn",
    "insightbench", "insightbench.tools", "json", "math", "statistics",
    "datetime", "dateutil",
}
_BANNED_IMPORTS = {
    "os", "sys", "subprocess", "socket", "ssl", "requests", "httpx", "urllib",
    "pathlib", "shutil", "glob", "importlib", "pickle", "builtins",
}
_BANNED_CALLS = {"eval", "exec", "compile", "__import__", "open", "input", "breakpoint"}
_BANNED_ATTRS = {
    "system", "popen", "remove", "unlink", "rmdir", "rmtree", "chmod", "chown",
    "connect", "request", "urlopen", "run",
}


def insightbench_dir() -> Path | None:
    value = os.environ.get("ONTEXUS_BENCH_INSIGHTBENCH_DIR") or ""
    if value:
        return Path(value)
    evo = os.environ.get("ONTEXUS_BENCH_EVO_ROOT") or ""
    if evo:
        candidate = Path(evo) / "benchmarks" / "insightbench"
        if candidate.is_dir():
            return candidate
    return None


class _CodeGuard(ast.NodeVisitor):
    """Reject obvious filesystem/network/process escapes before subprocess."""

    def __init__(self, data_paths: list[Path]):
        self.data_paths = {str(path) for path in data_paths}
        self.errors: list[str] = []

    def visit_Import(self, node: ast.Import) -> Any:
        for alias in node.names:
            name = alias.name
            root = name.split(".", 1)[0]
            if root in _BANNED_IMPORTS or name not in _ALLOWED_IMPORTS:
                self.errors.append(f"import_not_allowed:{name}")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> Any:
        name = node.module or ""
        root = name.split(".", 1)[0]
        if root in _BANNED_IMPORTS or name not in _ALLOWED_IMPORTS:
            self.errors.append(f"import_not_allowed:{name}")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> Any:
        if isinstance(node.func, ast.Name) and node.func.id in _BANNED_CALLS:
            self.errors.append(f"call_not_allowed:{node.func.id}")
        if isinstance(node.func, ast.Attribute) and node.func.attr in _BANNED_ATTRS:
            self.errors.append(f"attribute_not_allowed:{node.func.attr}")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> Any:
        if node.attr.startswith("__"):
            self.errors.append(f"dunder_not_allowed:{node.attr}")
        self.generic_visit(node)


def _sandbox_profile(*, workdir: Path, data_paths: list[Path], python_bin: Path,
                     insightbench: Path | None, venv_path: Path) -> str:
    def variants(path: Path | str) -> list[str]:
        raw = str(path)
        resolved = str(Path(path).resolve())
        return [raw] if raw == resolved else [raw, resolved]

    allowed_reads = [
        "/System", "/usr", "/Library", "/private/etc",
        "/private/var/db/timezone", "/private/var/folders",
        *variants(venv_path), "/dev/null", "/dev/urandom",
    ]
    if insightbench is not None:
        allowed_reads.extend(variants(insightbench))
    for extra in os.environ.get("ONTEXUS_BENCH_SANDBOX_EXTRA_READ", "").split(os.pathsep):
        if extra:
            allowed_reads.extend(variants(extra))
    exec_paths = variants(python_bin)
    lines = [
        "(version 1)",
        '(import "/System/Library/Sandbox/Profiles/system.sb")',
        "(deny default)",
        "(allow process-fork)",
        "(deny network*)",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
        "(allow ipc-posix-shm*)",
        "(allow signal (target self))",
    ]
    lines.extend(f'(allow process-exec (literal "{path}"))' for path in exec_paths)
    for path in allowed_reads:
        lines.append(f'(allow file-read* (subpath "{path}"))')
    for data_path in data_paths:
        for path in variants(data_path):
            lines.append(f'(allow file-read* (literal "{path}"))')
    for path in variants(workdir):
        lines.append(f'(allow file-write* (subpath "{path}"))')
        lines.append(f'(allow file-read* (subpath "{path}"))')
    return "\n".join(lines) + "\n"


def run_restricted_python(code: str, *, workdir: Path, data_paths: list[Path]) -> dict[str, Any]:
    """Execute model code without host secrets, network, or broad writes."""
    if len(code) > 120_000:
        return {"status": "error", "stderr": "code_too_large", "stdout": ""}
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return {"status": "error", "stderr": f"syntax_error:{exc}", "stdout": ""}
    guard = _CodeGuard(data_paths)
    guard.visit(tree)
    if guard.errors:
        return {"status": "error", "stderr": ";".join(guard.errors)[:4000], "stdout": ""}

    workdir.mkdir(parents=True, exist_ok=True)
    temp_dir = workdir / "tmp"
    temp_dir.mkdir(exist_ok=True)
    wrapper = workdir / "__ontexus_exec__.py"
    insightbench = insightbench_dir()
    insightbench_snippet = f"sys.path.insert(0, {str(insightbench)!r})\n" if insightbench else ""
    wrapper.write_text(
        "import sys\n"
        f"{insightbench_snippet}"
        f"exec(compile({code!r}, {str(wrapper)!r}, 'exec'), {{'__name__': '__main__', '__file__': {str(wrapper)!r}}})\n",
        encoding="utf-8",
    )
    profile = workdir / "__ontexus_sandbox.sb"
    python_bin = Path(sys.executable).resolve()
    venv_path = Path(sys.prefix).resolve()
    venv_site = Path(sys.prefix) / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    profile.write_text(
        _sandbox_profile(workdir=workdir, data_paths=data_paths, python_bin=python_bin,
                         insightbench=insightbench, venv_path=venv_path),
        encoding="utf-8",
    )
    env = {
        "PATH": str(Path(sys.executable).parent),
        "HOME": str(workdir),
        "TMPDIR": str(temp_dir),
        "MPLCONFIGDIR": str(temp_dir),
        "MPLBACKEND": "Agg",
        "PYTHONNOUSERSITE": "1",
        "PYTHONPATH": os.pathsep.join([p for p in [str(venv_site), str(insightbench) if insightbench else ""] if p]),
    }
    command = ["/usr/bin/sandbox-exec", "-f", str(profile), str(python_bin), str(wrapper)]
    try:
        completed = subprocess.run(command, cwd=str(workdir), env=env,
                                   capture_output=True, text=True, timeout=90, check=False)
    except Exception as exc:
        return {"status": "error", "stderr": f"executor_error:{type(exc).__name__}:{exc}", "stdout": ""}
    stdout = (completed.stdout or "")[-16000:]
    stderr = (completed.stderr or "")[-8000:]
    if completed.returncode != 0:
        return {"status": "error", "returncode": completed.returncode, "stdout": stdout, "stderr": stderr}
    return {"status": "ok", "returncode": 0, "stdout": stdout, "stderr": stderr}
