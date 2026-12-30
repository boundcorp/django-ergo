# Embedding `django-ergo` in Downstream Django Apps

`django-ergo` separates its **embeddable core** packages from **opt-in factory plugins** so downstream Django applications can adopt the AI toolkit without pulling in Ergonaut's K8s, Orca, Telegram, RunPod, Playwright browser, or EPUB parser runtime weight.

## Embeddable Core vs. Opt-In Factory Plugins

### Embeddable core

| Package | Purpose | Extra required | Notes |
| --- | --- | --- | --- |
| `django_ergo.knowledge` | Backend-neutral corpus (`MemoryCorpus`, `DatabaseCorpus`, `GitCorpus`), paths, ingestion, usage tracking | None (`core` / base deps) | Standalone Django app (`django_ergo.knowledge`). SQLite-safe, zero `pgvector`/`psycopg` import. |
| `django_ergo.assistants` | Declarative `Assistant` / `StructuredAssistant` over `StructuredCallSpec` with `SpendHook` | Provider extra (`openai`, `claude`, or `google`) for live calls | Lazy-loads conversation models/engines only when called. |
| `django_ergo.decisions` | `DecisionAssistant`, `DecisionSpec`, ranking, offline `FakeDecisionClient` / `StubDecisionClient`, `GeminiDecision2Client` | `decisions` (`httpx`, `idna`) only for live `GeminiDecision2Client` | `DecisionCall` model is registered on `django_ergo` and lazy-loaded via `__getattr__`. |
| `django_ergo.async_tasks` | Model async task mixin (`AsyncTaskMixin`), reaper, registry | `async-tasks` (`celery>=5.3`) for broker dispatch | Falls back cleanly when Celery is not installed. |
| `django_ergo.costs` | Append-only cost ledger (`CostOperation`, `CostObservation`), passive adapters | None (uses `django_ergo` models when persisted) | Passive accounting only; never authorizes spend. |
| `django_ergo.attention` | *(Not yet present)* | — | Verified absent as a standalone module/package on `main` (only prose mentions and RunPod's `--attention-backend` flag exist). |

### Opt-in factory & heavy plugins

Bot plugins live under `django_ergo.plugins.*` and are resolved lazily by `django_ergo.bots.plugins.resolve_plugin_class`:

- `orca` (`django-ergo[orca]`): Orca CLI worktrees, terminals, and supervised coding workers.
- `telegram` (`django-ergo[telegram]`): Telegram bot channel (`telethon>=1.42,<2` for MTProto).
- `browser` (`django-ergo[browser]`): Headless/CDP Chrome control (`playwright>=1.64`, lazy-imported on execution).
- `kubectl` (`django-ergo[kubectl]`): Configured-cluster Kubernetes inspection and approved writes.
- `runpod` (`django-ergo[runpod]` + `django_ergo.plugins.runpod.apps.RunpodConfig` in `INSTALLED_APPS`): Native RunPod GPU rental workers.
- `observability` (`django-ergo[observability]`): Grafana/Prometheus queries and Matplotlib charts.
- `analysis` (`django-ergo[analysis-runner]` / `django-ergo[analysis-controller]`): Isolated pandas/DuckDB/Kubernetes analysis jobs.
- `epub` (`django_ergo.epub` / `django-ergo[epub]`): Zero-extraction in-memory EPUB 2/3 parser. Lightweight detection (`django_ergo.epub.detect`) is cheap; `django_ergo.epub.parser` is lazy-loaded only when an `.epub` is actually read. `django_ergo.conversation.epub` remains a 100% backward-compatible re-export shim.

### Composable `pyproject.toml` extras

- **Base dependencies (`django-ergo`)**: `django>=5.0`, `django-environ`, `pydantic>=2.0`.
- **Core extras**: `core`, `decisions` (`httpx`, `idna`), `async-tasks` / `celery`, `openai`, `claude`, `google`, `filesystem`, `legacy` (`psycopg[binary]`, `pgvector`, `openai<3`, `httpx`).
- **Factory extras**: `bots`, `epub`, `orca`, `kubectl`, `runpod`, `browser`, `images`, `observability`, `telegram`, `analysis-runner`, `analysis-controller`, `telemetry`, and `factory` (composes the full Ergonaut/bot-factory runtime dependencies).

---

## Downstream Consumer Recipes

### 1. AudioGraphic / Storytime

Storytime depends on the legacy `Knowledgebase` and `Article` models (`django_ergo.models`) and `django_ergo.fields.generate_embedding`, and asserts `relation.remote_field.model._meta.label == "django_ergo.Knowledgebase"`.

```toml
# pyproject.toml (or Poetry equivalent)
dependencies = [
    "django-ergo[legacy]",
]
```

```python
# settings.py
INSTALLED_APPS = [
    # ...
    "django_ergo",
]
```

- **Contract preserved**: `django_ergo.Knowledgebase`, `django_ergo.Article`, and `django_ergo.fields.generate_embedding` stay on `django_ergo` with zero migration graph changes.
- **No factory bloat**: Neither `django_ergo.plugins.runpod` nor any `orca`/`telegram`/`browser`/`kubectl`/`epub` parser module is imported.

### 2. Yodel

Yodel embeds core AI capabilities (`assistants`, `decisions`, `async_tasks`, `costs`, and/or `knowledge`) without the bot factory.

**Option A — Core models persisted in PostgreSQL (`StructuredCall`, `DecisionCall`, `CostOperation`):**

```toml
dependencies = [
    "django-ergo[core,decisions,async-tasks,openai,claude,google]",
    "psycopg[binary]",  # if using PostgreSQL
]
```

```python
INSTALLED_APPS = [
    # ...
    "django_ergo",
    "django_ergo.knowledge",  # optional, if using DatabaseCorpus
]
```

**Option B — Model-free / standalone `knowledge` + offline or stateless `assistants` / `decisions`:**

```toml
dependencies = [
    "django-ergo[core,decisions]",
]
```

```python
INSTALLED_APPS = [
    # ...
    "django_ergo.knowledge",
]
```

### 3. PDS

PDS embeds the lightweight backend-neutral knowledge corpus (`django_ergo.knowledge`) and/or `assistants`/`decisions`/`costs` without `pgvector`, `psycopg`, or any factory plugins:

```toml
dependencies = [
    "django-ergo[core,decisions]",
]
```

```python
INSTALLED_APPS = [
    # ...
    "django_ergo.knowledge",
]
```

### 4. Ergonaut (Bot-Factory Host)

Ergonaut runs the full bot runtime and opt-in factory plugins (`runpod`, `telegram`, `observability`, `images`, `bots`, `legacy`). Its existing `pyproject.toml` extras remain 100% supported (or can use `django-ergo[factory]`):

```python
INSTALLED_APPS = [
    # ...
    "django_ergo",
    "django_ergo.knowledge",
    "django_ergo.plugins.runpod.apps.RunpodConfig",
]
```

---

## Automated Boundary Enforcement

Import isolation is enforced continuously by automated tests and CI:

- `tests/test_embeddable_core_boundary.py`: Spawns clean Python subprocesses with a `MetaPathFinder` import blocker verifying that importing `django_ergo.assistants`, `django_ergo.decisions`, `django_ergo.async_tasks`, `django_ergo.costs`, `django_ergo.knowledge`, `django_ergo.conversation`, `django_ergo.conversation.attachments`, `django_ergo.apps`, `django_ergo.plugins`, and `django_ergo.bots.plugins` never loads `orca`, `telegram`/`telethon`, `runpod`, `browser`/`playwright`, `kubectl`/`kubernetes`, `observability`/`matplotlib`, `analysis`/`pandas`/`duckdb`, or `django_ergo.epub.parser`. Also verifies lazy plugin resolution and clear `ImportError` / `ImproperlyConfigured` messages when extras or sub-apps are missing.
- `tests/test_knowledge_boundary.py`: Verifies standalone `django_ergo.knowledge` never imports `pgvector`, `psycopg`, `openai`, `yaml`, `django_ergo.models`, or `django_ergo.conversation`.
- `tests/test_import_layers.py`: Enforces strict downward layering (`core < bots < plugins < ergonaut`).
- `.github/workflows/test.yml` (`minimal-wheel` job): Builds the wheel with `python -m build`, validates with `twine check`, installs `dist/*.whl` with **zero optional extras** into a fresh venv, and executes both `test_knowledge_boundary` and `test_embeddable_core_boundary` with `ERGO_TEST_INSTALLED=1`.

---

## Phase 2 Blueprint: Zero-Downtime Migration Split

Phase 1 intentionally performs **zero migration changes** so live `django_migrations` tables and downstream model labels in Ergonaut and Storytime remain untouched. When Phase 2 splits factory/optional models (for example `AnalysisWorkspace` / `AnalysisJob` / `AnalysisDataset` or bot-channel models like `TelegramNotice` / `TelegramMediaDelivery`) out of the `django_ergo` app into dedicated sub-apps (matching the `django_ergo.plugins.runpod` / `ergo_runpod` pattern), use this zero-downtime sequence:

### 1. Preserve physical tables and downstream FK labels

- **Never move `Knowledgebase` or `Article` out of `django_ergo`** without a coordinated downstream migration: Storytime and other embedders assert `remote_field.model._meta.label == "django_ergo.Knowledgebase"`.
- For every model moved out of `django_ergo` into a new sub-app (say `ergo_analysis` or `ergo_telegram`):
  - Set `Meta.db_table = "django_ergo_<model>"` explicitly on the moved model so its PostgreSQL table name does not change.
  - Keep `app_label` stable on the new `AppConfig` and keep every existing `ForeignKey` / `Index` / `UniqueConstraint` name intact.

### 2. Dual-app `SeparateDatabaseAndState` migration (zero DDL)

Use `migrations.SeparateDatabaseAndState` in **both** apps so Django updates only its internal migration state while executing **zero** `CREATE TABLE`, `ALTER TABLE`, or `DROP TABLE` SQL on live databases:

```python
# In the new sub-app, e.g. django_ergo/analysis/migrations/0001_initial.py
class Migration(migrations.Migration):
    initial = True
    dependencies = [
        ("django_ergo", "0077_decisioncall"),  # pin after last shared migration
    ]
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.CreateModel(
                    name="AnalysisWorkspace",
                    fields=[...],
                    options={"db_table": "django_ergo_analysisworkspace"},
                ),
            ],
        ),
    ]
```

```python
# In django_ergo/migrations/0078_split_analysis_state.py
class Migration(migrations.Migration):
    dependencies = [
        ("django_ergo", "0077_decisioncall"),
        ("ergo_analysis", "0001_initial"),  # ensure target app state exists before state removal
    ]
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.DeleteModel(name="AnalysisDataset"),
                migrations.DeleteModel(name="AnalysisJob"),
                migrations.DeleteModel(name="AnalysisWorkspace"),
            ],
        ),
    ]
```

### 3. Safe phased rollout order

1. **Add new sub-app to `INSTALLED_APPS` in Ergonaut first** (while keeping compatibility re-exports at the old import paths).
2. **Verify locally before deploy**:
   - `python -m django makemigrations --check --dry-run` produces 0 changes across all apps.
   - `python -m django migrate --plan` shows the state-only migrations with no destructive DDL.
   - Snapshot-test upgrading an existing `django_migrations` database seeded at `0077_decisioncall`.
3. **Deploy and run `migrate`**: Existing tables and rows in PostgreSQL remain live and uninterrupted during rolling deploys.
4. **Keep re-export shims**: Re-export moved model symbols from `django_ergo.models` / `django_ergo.conversation.models` for at least one release cycle before removing deprecated import paths.
