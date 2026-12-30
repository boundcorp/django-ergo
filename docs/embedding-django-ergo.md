# Embedding `django-ergo` in Downstream Django Apps

The standalone persistence apps need Django, django-environ and Pydantic only.
They migrate on SQLite or plain PostgreSQL without the legacy factory app or
pgvector. Provider, task broker and factory transport dependencies remain extras.

## Persistence app catalog

| Install in `INSTALLED_APPS` | App label | Models / purpose | Factory required? |
| --- | --- | --- | --- |
| `django_ergo.assistants` | `ergo_assistants` | Standalone `StructuredCall` | No |
| `django_ergo.decisions` | `ergo_decisions` | `DecisionCall`, persisted offline Decisions | No |
| `django_ergo.costs` | `ergo_costs` | `CostOperation`, `CostObservation` | No |
| `django_ergo.attention` | `ergo_attention` | `AttentionItem` | No |
| `django_ergo.knowledge` | `ergo_knowledge` | `CorpusRevision`, `CorpusHead`, `CorpusOperation`, `CorpusUsage` | No |
| `django_ergo` | `django_ergo` | Legacy `Knowledgebase`, `Article`, conversations, factory `StructuredCall`, workers, budgets | PostgreSQL + `legacy` extra |
| `django_ergo.analysis` | `ergo_analysis` | `AnalysisWorkspace`, `AnalysisJob`, `AnalysisDataset` | Yes |
| `django_ergo.telegram` | `ergo_telegram` | `TelegramMediaDelivery`, `TelegramNotice` | Yes |
| `django_ergo.plugins.runpod.apps.RunpodConfig` | `ergo_runpod` | RunPod jobs and artifacts | Yes |

`django_ergo.telegram` contains channel receipts only. Installing it never imports
Telethon or the Telegram plugin; the transport still uses `django-ergo[telegram]`.
Analysis execution/controller dependencies also remain optional extras.
`NoticeDeliveryReceipt` stays in the legacy app.

There is no model named `Knowledge`: backend-neutral knowledge persistence is the
existing `Corpus*` API. `Knowledgebase` and `Article` remain **strictly** on
`django_ergo`, with their original tables, FK labels and workflow through table.
In particular, `Article.knowledgebase.remote_field.model._meta.label` remains
`django_ergo.Knowledgebase`.

## Yodel and PDS: standalone persistence

```toml
dependencies = ["django-ergo[core]"]
# Add decisions for live HTTP clients; add provider / async-tasks extras as needed.
```

```python
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django_ergo.assistants",
    "django_ergo.decisions",
    "django_ergo.costs",
    "django_ergo.attention",
    "django_ergo.knowledge",
]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": "app.sqlite3"}}
```

Run `migrate` normally. This graph has no dependency on `django_ergo` or its
historical factory migrations. Core model imports and SQLite migration/CRUD never
import pgvector, psycopg, factory models, analysis or channel plugins. PostgreSQL
consumers install a PostgreSQL driver separately; they do not need vector.

```python
from django_ergo.assistants import get_structured_call_model
from django_ergo.costs.models import CostOperation
from django_ergo.decisions.models import DecisionCall

StructuredCall = get_structured_call_model()
call = StructuredCall.objects.create(kind="summary", request="Summarize this")
```

The standalone model's optional `session_id` is an opaque UUID, not a factory FK.
User and parent relations remain ordinary FKs. Both call models inherit the same
`AbstractStructuredCall` schema and status enum. The resolver returns
`django_ergo.StructuredCall` when the factory app is installed, otherwise
`ergo_assistants.StructuredCall`; it never changes a model's `Meta.app_label`.

Offline `DecisionAssistant` calls with `FakeDecisionClient` can persist normally:
`persist=False` is no longer necessary for standalone offline decisions. Paid
Decisions retain the existing factory spend-reservation integration; this split
does not substitute or weaken its spend controls. Conversational engine execution
and its factory session features still use the legacy runtime.

## Storytime: legacy-only consumer

```toml
dependencies = ["django-ergo[legacy]"]
```

```python
INSTALLED_APPS = [
    "django.contrib.auth", "django.contrib.contenttypes", "django_ergo",
]
```

Fresh migration and upgrades from `0078_message_tags` both work without installing
any new sub-apps. Migration `0079_split_persistence_state` has **no dependency on
optional apps**. It removes transferred models from legacy migration state only;
historical tables and rows remain. Legacy Knowledgebase/Article labels and all
their storage identities are unchanged.

The `legacy` extra and PostgreSQL/vector remain necessary for this consumer,
because the legacy article models intentionally retain semantic vector fields.

## Ergonaut: factory host

Keep the `legacy`, `bots`, provider and desired transport extras, and install:

```python
INSTALLED_APPS = [
    # auth, contenttypes, host apps ...
    "django_ergo",
    "django_ergo.analysis",
    "django_ergo.telegram",
    "django_ergo.decisions",
    "django_ergo.costs",
    "django_ergo.attention",
    "django_ergo.knowledge",
    "django_ergo.plugins.runpod.apps.RunpodConfig",
]
```

Ergonaut does not install `django_ergo.assistants`: its existing StructuredCall
stays in `django_ergo`, including the ConversationSession FK and incoming
ConversationCompaction, InferenceRequest, PrivateExport and ExternalServiceRequest
FKs. This avoids a migration cycle and preserves every factory call relation.

Existing imports from `django_ergo.models`, `django_ergo.conversation.models`,
`django_ergo.analysis.models`, `django_ergo.costs.models` and
`django_ergo.decisions.models` remain available. Transferred classes have their
new, unconditional app labels. Their `db_table`, columns, index names and
constraint names retain their legacy identities.

## Phase 2 migration and rolling-deployment behavior

1. Add the desired new sub-apps to an existing host **before applying 0079**.
   Their initial migrations depend on legacy 0078 only when it is installed and
   declare `run_before` 0079. Legacy 0079 never depends on an absent optional app.
2. Each initial migration carries frozen equivalent model state inside
   `SeparateDatabaseAndState`. Its database operations adopt an existing table
   without DDL, or create it if absent. Fresh factory installs get the historical
   legacy tables once; fresh standalone installs create only their core tables.
3. Legacy 0079 deletes source model state using `SeparateDatabaseAndState` with
   an empty `database_operations` list. No table is renamed, rebuilt or dropped.
4. Content types and permissions in the old `django_ergo` namespace are never
   renamed or deleted. Existing user and group grants are mirrored additively to
   the new namespaces. Older pods retain their original permission identities;
   newer pods receive equivalent grants.
5. Reversing legacy 0079 mirrors grants back, including grants made under a new
   namespace since upgrade. Reversing an initial adoption migration also mirrors
   back and retains physical tables. Additive content types, permission rows and
   grants remain available through rollback and re-upgrade; no identity is
   destroyed. The boundary re-mirrors grants on re-upgrade even when initial
   migrations remain applied.

App ordering is a rollout requirement: adding a split app to a database that has
already applied 0079 without it would introduce an unapplied predecessor in the
migration graph. Reverse the legacy boundary to 0078 first, add the app, and
reapply migrations; do not use `--fake` to bypass consistency checks. Converting
an existing standalone assistants database into a factory database is a separate
data-adoption task; the two call identities are intentionally distinct.

Permission mirroring covers existing grants at migration boundaries. It does not
synchronize administrative grant edits continuously between old and new pods.
Complete the rolling deployment before making permission-administration changes,
or apply those edits to both namespaces during the overlap. Do not run
`remove_stale_contenttypes` against the retained compatibility namespaces during
the rollback window.

## Verification

`tests/test_migration_split.py` exercises fresh factory PostgreSQL, a seeded 0078
upgrade/rollback/re-upgrade, a legacy-only Storytime graph, and standalone core
migration/CRUD/import isolation. Seeded probes capture SQL and assert zero DDL,
preserve table/index/constraint OIDs and column identities, and check original
content types, permission IDs, direct/group grants and rows. SQLite probes persist
all nine standalone models and an offline Decisions call with forbidden-import
hooks enabled. Migration drift is checked across all installed apps.

Existing boundary suites remain in place: `test_embeddable_core_boundary.py`,
`test_knowledge_boundary.py` and `test_import_layers.py`. The minimal-wheel CI job
runs the standalone persistence probe with zero extras and `ERGO_TEST_INSTALLED=1`.

Isolated full-suite runs clear Google/Gemini credentials as well as
OpenAI/Anthropic credentials. This keeps background tagging provider-free during
database teardown without changing application defaults or skipping its tests.
Standalone assistants rollback/re-upgrade also retains its call rows and runs
without DDL, using the same adoption primitive as the transferred apps.

## Client guides

Start with [client best practices](client-best-practices.md), then see [tiered thinking](tiered-thinking.md), [async assistants](async-assistants.md), [batching for cost](batching-for-cost.md), [RAG and memory](rag-and-memory.md), and [toolkits and bots](toolkits-and-bots.md). The [documentation index](README.md) also links the [assistants](assistants.md) and [decisions](decisions.md) references.
