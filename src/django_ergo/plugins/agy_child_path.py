"""Child-only POSIX search-path preparation for interactive AGY launches.

No shell startup files, parent environment, permission flags or sandbox options
are changed. Relative entries are discarded, never promoted to trusted paths.
"""

import shlex

# Executed on the worker host, not the orchestration server. Keep self-contained.
AGY_CHILD_PATH_SCRIPT = r"""import os
import shutil
import sys

raw = os.environ.get("PATH", "")
path = os.pathsep.join(p for p in raw.split(os.pathsep) if p and os.path.isabs(p))
if not path:
    raise SystemExit("AGY launch refused: no absolute executable search paths")
resolved = {}
for name in ("agy", "bash", "git", "python3"):
    executable = shutil.which(name, path=path)
    if not executable or not os.path.isabs(executable):
        raise SystemExit("AGY launch refused: required executable unavailable: " + name)
    resolved[name] = executable
child = dict(os.environ)
child["PATH"] = path
os.execve(resolved["agy"], [resolved["agy"], *sys.argv[1:]], child)
"""


def agy_child_argv(flags: list[str]) -> list[str]:
    """Canonical accepted-command argv for execution and durable audit receipts."""
    return ["/usr/bin/python3", "-I", "-S", "-c", AGY_CHILD_PATH_SCRIPT, *flags]


def agy_child_command(flags: list[str]) -> str:
    """Quote canonical argv without changing flags or permission controls."""
    return shlex.join(agy_child_argv(flags))
