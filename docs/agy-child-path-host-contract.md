# Interactive AGY child PATH proposal — host contract (not activated)

Scoped to POSIX worker hosts with trusted executable `/usr/bin/python3` supporting
Python 3 isolated mode (`-I -S`, Python >=3.4) and its installed standard library.
Windows and hosts without this fixed bootstrap path are not supported by this
proposal; fail at launch rather than selecting another interpreter/fallback.
The bootstrap ignores Python startup environment/site/worktree imports, while
passing AGY the original environment mapping with only PATH filtered. It does
not scrub unrelated environment variables or change AGY auth, flags, permissions,
sandbox, audit or supervision.

The retained absolute PATH must locate executable `agy`, `bash`, `git`, `python3`.
Git and Python are intentional worker-tool requirements (repository operations
and existing worker protocol helpers); absent/non-executable tools refuse launch
before AGY. No path is added, reordered or resolved from a relative entry; absolute
entries and duplicates remain verbatim. Existing absolute search entries are not
newly ownership-validated or declared universally trusted.

The shared argv constructor drives terminal command serialization and both
planned/accepted-command audit receipts. A terminal handle proves acceptance,
not execution or downstream AGY path/model identity. Actual model remains
unobserved. These changes do not rewrite historic receipts.

Six bounded offline tests pass, including actual isolated-interpreter introspection
and extracted real receipt functions. Updated Django launcher/ledger assertions
still require the dependency-equipped targeted suite and independent delta review.
No live AGY trial or production activation has occurred. Subsequent shell startup
could rewrite PATH; live recovery is not inferred from these offline checks.
