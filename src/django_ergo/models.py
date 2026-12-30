import uuid
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVectorField
from django.core.exceptions import ValidationError
from django.db import models
from pgvector.django import CosineDistance
from pgvector.django import HnswIndex
from pgvector.django import VectorField

from django_ergo.fields import SemanticTextField
from django_ergo.fields import generate_embedding
from django_ergo.fields import vector_search
from django_ergo.knowledge.paths import validate_path
from django_ergo.mixins import TimeStampedMixin

User = get_user_model()


class MessageRole(models.TextChoices):
    """Roles for chat messages."""

    USER = "user", "User"
    ASSISTANT = "assistant", "Assistant"
    SYSTEM = "system", "System"
    TOOL = "tool", "Tool"


class MessageType(models.TextChoices):
    """Types of messages that can be sent in a chat."""

    USER_INPUT = "user_input", "User Input"
    ASSISTANT_MESSAGE = "assistant_message", "Assistant Message"
    TOOL_REQUEST = "tool_request", "Tool Request"
    TOOL_RESPONSE = "tool_response", "Tool Response"
    TOOL_APPROVAL_REQUEST = "tool_approval_request", "Tool Approval Request"
    TOOL_APPROVAL_RESPONSE = "tool_approval_response", "Tool Approval Response"
    WORKFLOW_PAUSED = "workflow_paused", "Workflow Paused"
    WORKFLOW_RESUMED = "workflow_resumed", "Workflow Resumed"
    SYSTEM_MESSAGE = "system_message", "System Message"
    ERROR = "error", "Error"


class Workflow(TimeStampedMixin):
    """
    A workflow defines the AI logic and tools available for processing chat messages.
    Workflows can be associated with knowledgebases and have specific tools and instructions.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(
        max_length=255, help_text="Human-readable name for the workflow"
    )
    description = models.TextField(help_text="Description of what this workflow does")
    instructions = models.TextField(help_text="System instructions for the AI agent")
    tools_config = models.JSONField(
        default=dict, help_text="Configuration for tools available to this workflow"
    )
    is_active = models.BooleanField(
        default=True, help_text="Whether this workflow is available for use"
    )

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def get_tools_config(self) -> dict[str, Any]:
        """Get the tools configuration as a dictionary."""
        return self.tools_config or {}

    def get_knowledgebases_list(self) -> list[str]:
        """Get list of knowledgebase names this workflow can access."""
        return [kb.name for kb in self.knowledgebases.all()]


class Knowledgebase(TimeStampedMixin):
    """
    A model to store a knowledgebase. A KB is a nested hierarchy of articles.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    description = models.TextField()
    owner_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        db_index=True,
        help_text="Owner identifier for multi-tenant support",
    )
    organization_strategy = models.TextField(
        blank=True,
        default="",
        help_text="Describes the hierarchy layout for this KB — what each tree prefix means, how articles should be organized.",
    )
    workflows = models.ManyToManyField(
        Workflow,
        blank=True,
        related_name="knowledgebases",
        help_text="Workflows that can access this knowledgebase",
    )

    class Meta:
        ordering = ["name"]
        indexes = [
            models.Index(fields=["owner_id"]),
            models.Index(fields=["name"]),
        ]

    def __str__(self):
        return self.name

    def to_markdown(self):
        """Export knowledgebase metadata to markdown format."""
        return f"# KB ID: {self.id}\nName: {self.name}\nDescription: {self.description}"

    def get_table_of_contents(self):
        """List active mapped paths and explicitly unmapped legacy identities."""
        return "\n".join(
            f"# {article.display_path} {article.title}"
            for article in self.articles.visible_to_retrieval().order_by(
                "relative_path", "id"
            )
        )

    def get_legacy_table_of_contents(self):
        """Get table of contents for top-level articles."""
        return "\n".join(
            [
                f"# {article.hierarchy_code} {article.title}"
                for article in self.articles.visible_to_retrieval().filter(
                    hierarchy_code__regex=r"^.$"
                )
            ]
        )


class ArticleQuerySet(models.QuerySet):
    """Custom QuerySet for Article model with advanced semantic search capabilities."""

    def visible_to_retrieval(self):
        """Exclude unpublished and withdrawn Articles from ordinary reads."""
        return self.filter(status="active").filter(
            models.Q(source_document__isnull=True)
            | models.Q(
                source_document__state="active",
                source_document__status__in=["current", "active"],
            )
        )

    def semantic_search_content(self, query_text: str, top_k: int = 10):
        """
        Perform semantic search on article content.

        Args:
            query_text: User's search query
            top_k: Number of results to return

        Returns:
            QuerySet: Results ordered by semantic similarity to content
        """
        return self.vector_search_content(generate_embedding(query_text), top_k)

    def semantic_search_summary(self, query_text: str, top_k: int = 10):
        """
        Perform semantic search on article summaries.

        Args:
            query_text: User's search query
            top_k: Number of results to return

        Returns:
            QuerySet: Results ordered by semantic similarity to summary
        """
        return self.vector_search_summary(generate_embedding(query_text), top_k)

    def multi_field_semantic_search(
        self, query_text: str, top_k: int = 10, weights=None
    ):
        """
        Perform semantic search across multiple fields with optional weighting.

        Args:
            query_text: User's search query
            top_k: Number of results to return
            weights: Dict with field weights, e.g. {'content': 0.7, 'summary': 0.3}

        Returns:
            QuerySet: Combined results from multiple semantic fields
        """
        if weights is None:
            weights = {"content": 0.6, "summary": 0.4}

        # Generate embedding using the modular function
        query_vector = generate_embedding(query_text)

        # Use the modular approach for weighted search
        return self.multi_field_vector_search(query_vector, top_k, weights)

    def multi_field_vector_search(
        self, query_vector: list[float], top_k: int = 10, weights=None
    ):
        """
        Perform vector search across multiple fields with optional weighting using a pre-computed vector.

        Args:
            query_vector: Pre-computed embedding vector
            top_k: Number of results to return
            weights: Dict with field weights, e.g. {'content': 0.7, 'summary': 0.3}

        Returns:
            QuerySet: Combined results from multiple semantic fields
        """
        if weights is None:
            weights = {"content": 0.6, "summary": 0.4}

        # Build weighted semantic distance calculation
        content_distance = CosineDistance(
            "content_embedding", query_vector
        ) * weights.get("content", 0.6)
        summary_distance = CosineDistance(
            "summary_embedding", query_vector
        ) * weights.get("summary", 0.4)

        return (
            self.visible_to_retrieval()
            .exclude(content_embedding__isnull=True, summary_embedding__isnull=True)
            .annotate(
                content_distance=content_distance,
                summary_distance=summary_distance,
                combined_distance=content_distance + summary_distance,
            )
            .order_by("combined_distance")[:top_k]
        )

    def vector_search_content(self, query_vector: list[float], top_k: int = 10):
        """
        Perform low-level vector search on article content using a pre-computed vector.

        Args:
            query_vector: Pre-computed embedding vector
            top_k: Number of results to return

        Returns:
            QuerySet: Results ordered by semantic similarity to content
        """
        return vector_search(
            self.model, "content_embedding", query_vector, top_k, queryset=self
        )

    def vector_search_summary(self, query_vector: list[float], top_k: int = 10):
        """
        Perform low-level vector search on article summaries using a pre-computed vector.

        Args:
            query_vector: Pre-computed embedding vector
            top_k: Number of results to return

        Returns:
            QuerySet: Results ordered by semantic similarity to summary
        """
        return vector_search(
            self.model, "summary_embedding", query_vector, top_k, queryset=self
        )

    def hybrid_search(self, query_text: str, top_k: int = 10):
        """
        Legacy hybrid search method - now uses multi-field semantic search.

        Args:
            query_text: User's search query
            top_k: Number of results to return

        Returns:
            QuerySet: Top-k relevant results using multi-field semantic search
        """
        return self.multi_field_semantic_search(query_text, top_k)

    def by_hierarchy_prefix(self, prefix: str):
        """Get articles by hierarchy code prefix."""
        return self.filter(hierarchy_code__startswith=prefix)

    def by_relative_path_prefix(self, prefix: str):
        validate_path(prefix, allow_empty=True)
        return (
            self.exclude(relative_path="")
            if not prefix
            else self.filter(
                models.Q(relative_path=prefix)
                | models.Q(relative_path__startswith=prefix + "/")
            )
        )

    def to_prefetch_results(self, top_k: int = 5):
        """Convert queryset to prefetch-friendly format."""
        candidates = self if self.query.is_sliced else self.visible_to_retrieval()
        return [
            {
                "title": article.title,
                "content": article.content,
                "summary": article.summary,
                "relative_path": article.relative_path,
                "hierarchy_code": article.hierarchy_code,
                "id": str(article.id),
            }
            for article in candidates[:top_k]
            if article.status == "active"
        ]


class Article(TimeStampedMixin):
    """
    A model to store a knowledge base article.
    Each article has both semantic text fields and their corresponding embeddings.
    Optimized with pgvector indexes for high-performance semantic search.
    """

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        DRAFT = "draft", "Draft"
        STALE = "stale", "Stale"
        ARCHIVED = "archived", "Archived"
        SUPERSEDED = "superseded", "Superseded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.ACTIVE
    )
    hierarchy_code = models.CharField(
        max_length=16,
        default="0",
        null=True,
        blank=True,
        db_index=True,
        help_text="Legacy compatibility code; not a path or unique identity.",
    )
    title = models.CharField(max_length=512)
    relative_path = models.CharField(
        max_length=1024,
        default="",
        db_index=True,
        help_text="Primary logical path within its knowledgebase; empty means explicitly unmapped.",
    )

    # Semantic text fields with automatic embedding generation
    content = SemanticTextField(help_text="Main article content")
    content_embedding = VectorField(
        dimensions=1536,
        null=True,
        blank=True,
        editable=False,
        help_text="Auto-generated embedding for content",
    )

    summary = SemanticTextField(null=True, blank=True, help_text="Article summary")
    summary_embedding = VectorField(
        dimensions=1536,
        null=True,
        blank=True,
        editable=False,
        help_text="Auto-generated embedding for summary",
    )

    knowledgebase = models.ForeignKey(
        Knowledgebase, on_delete=models.CASCADE, related_name="articles"
    )

    objects = ArticleQuerySet.as_manager()

    class Meta:
        ordering = ["relative_path", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["knowledgebase", "relative_path"],
                condition=models.Q(relative_path__gt=""),
                name="article_kb_relative_path_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["knowledgebase", "relative_path"]),
            models.Index(fields=["knowledgebase", "hierarchy_code"]),
            models.Index(fields=["hierarchy_code"]),
        ]
        # Database settings for vector search optimization
        db_table_comment = "Articles with semantic embeddings and pgvector indexes for fast similarity search"

    @property
    def display_path(self):
        return self.relative_path or f"[unmapped:{self.pk}]"

    @property
    def is_managed(self):
        return (
            not self._state.adding
            and SourceDocument.objects.filter(article_id=self.pk).exists()
        )

    def save(self, *args, _allow_managed_write=False, **kwargs):
        validate_path(self.relative_path, allow_empty=True)
        if self.is_managed and not _allow_managed_write:
            raise PermissionError(
                "Source-managed Articles are read-only; publish through their source."
            )
        self._ergo_explicit_indexing = _allow_managed_write
        try:
            return super().save(*args, **kwargs)
        finally:
            self._ergo_explicit_indexing = False

    def delete(self, *args, _allow_managed_write=False, **kwargs):
        if self.is_managed and not _allow_managed_write:
            raise PermissionError("Source-managed Articles cannot be deleted directly.")
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f"{self.display_path}: {self.title}"


class KnowledgeSource(TimeStampedMixin):
    """A trusted Git repository projection into one knowledgebase."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    knowledgebase = models.ForeignKey(
        Knowledgebase,
        on_delete=models.CASCADE,
        related_name="knowledge_sources",
    )
    repository_alias = models.CharField(max_length=255)
    repository_subdirectory = models.CharField(
        max_length=1024,
        default="knowledge",
    )
    allowed_ref = models.CharField(max_length=255, default="HEAD")
    include_paths = models.JSONField(default=list, blank=True)
    exclude_paths = models.JSONField(default=list, blank=True)
    last_synced_commit = models.CharField(
        max_length=40,
        null=True,
        blank=True,
        editable=False,
    )
    last_sync_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_indexed_commit = models.CharField(
        max_length=40, null=True, blank=True, editable=False
    )
    last_indexed_at = models.DateTimeField(null=True, blank=True, editable=False)
    index_config_hash = models.CharField(
        max_length=64, blank=True, default="", editable=False
    )
    index_embedding_id = models.CharField(
        max_length=512, blank=True, default="", editable=False
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["knowledgebase", "repository_alias", "repository_subdirectory"],
                name="knowledge_source_location_unique",
            ),
        ]

    def __str__(self):
        return f"{self.repository_alias}:{self.repository_subdirectory}"


class SourceFile(TimeStampedMixin):
    """One current file in a committed repository source snapshot."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source = models.ForeignKey(
        KnowledgeSource, on_delete=models.CASCADE, related_name="source_files"
    )
    relative_path = models.CharField(max_length=1024)
    prior_paths = models.JSONField(default=list, blank=True)
    git_blob_oid = models.CharField(max_length=64)
    language = models.CharField(max_length=32)
    source_role = models.CharField(max_length=64)
    content_hash = models.CharField(max_length=64)
    last_indexed_commit = models.CharField(max_length=40)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "relative_path"], name="source_file_path_unique"
            )
        ]
        indexes = [models.Index(fields=["source", "relative_path"])]


class SourceUnit(TimeStampedMixin):
    """A bounded, structurally extracted source card."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_file = models.ForeignKey(
        SourceFile, on_delete=models.CASCADE, related_name="units"
    )
    unit_key = models.CharField(max_length=1024)
    prior_keys = models.JSONField(default=list, blank=True)
    kind = models.CharField(max_length=64)
    symbol = models.CharField(max_length=512, blank=True, default="")
    qualified_name = models.CharField(max_length=1024, blank=True, default="")
    start_line = models.PositiveIntegerField()
    end_line = models.PositiveIntegerField()
    signature = models.TextField(blank=True, default="")
    lexical_text = models.TextField()
    evidence_text = models.TextField()
    content_hash = models.CharField(max_length=64)
    embedding_input_hash = models.CharField(max_length=64)
    embedding = VectorField(dimensions=1536, null=True, blank=True)
    search_vector = SearchVectorField(null=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source_file", "unit_key"], name="source_unit_key_unique"
            )
        ]
        indexes = [
            models.Index(fields=["source_file", "kind"]),
            GinIndex(fields=["search_vector"], name="source_unit_search_gin"),
            HnswIndex(
                name="source_unit_embedding_hnsw",
                fields=["embedding"],
                m=16,
                ef_construction=64,
                opclasses=["vector_cosine_ops"],
            ),
        ]


class SourceRelation(TimeStampedMixin):
    """A conservative directed relationship between units in one source."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source = models.ForeignKey(
        KnowledgeSource, on_delete=models.CASCADE, related_name="source_relations"
    )
    from_unit = models.ForeignKey(
        SourceUnit, on_delete=models.CASCADE, related_name="outgoing_relations"
    )
    to_unit = models.ForeignKey(
        SourceUnit, on_delete=models.CASCADE, related_name="incoming_relations"
    )
    relation_type = models.CharField(max_length=64)
    metadata = models.JSONField(default=dict, blank=True)

    def clean(self):
        if self.from_unit_id and self.to_unit_id:
            if (
                self.from_unit.source_file.source_id
                != self.to_unit.source_file.source_id
            ):
                raise ValidationError(
                    "Source relations cannot cross knowledge sources."
                )
        if self.from_unit_id and self.source_id:
            if self.from_unit.source_file.source_id != self.source_id:
                raise ValidationError("Relation source must own both endpoints.")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "from_unit", "to_unit", "relation_type"],
                name="source_relation_unique",
            )
        ]
        indexes = [models.Index(fields=["source", "relation_type"])]


class SourceDocument(TimeStampedMixin):
    """Stable source identity and provenance for one projected Article."""

    class State(models.TextChoices):
        ACTIVE = "active", "Active"
        MISSING = "missing", "Missing"
        ARCHIVED = "archived", "Archived"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document_id = models.UUIDField(unique=True, editable=False)
    relative_path = models.CharField(max_length=1024)
    source = models.ForeignKey(
        KnowledgeSource,
        on_delete=models.CASCADE,
        related_name="documents",
    )
    article = models.OneToOneField(
        Article,
        on_delete=models.PROTECT,
        related_name="source_document",
    )
    prior_paths = models.JSONField(default=list, blank=True)
    content_hash = models.CharField(max_length=128)
    git_blob_oid = models.CharField(max_length=64)
    last_seen_commit = models.CharField(max_length=40)
    document_type = models.CharField(max_length=64, default="document")
    status = models.CharField(max_length=64, default="current")
    project = models.CharField(max_length=255, blank=True, default="")
    source_references = models.JSONField(default=list, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    state = models.CharField(
        max_length=16,
        choices=State.choices,
        default=State.ACTIVE,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "relative_path"],
                name="source_document_path_unique",
            ),
        ]


class UserChat(TimeStampedMixin):
    """
    A chat owned by a single user, associated with a specific workflow.
    This is the main model for user conversations with AI agents.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="chats",
        help_text="The user who owns this chat",
    )
    workflow = models.ForeignKey(
        Workflow,
        on_delete=models.CASCADE,
        related_name="chats",
        help_text="The workflow that processes messages in this chat",
    )
    title = models.CharField(
        max_length=255, default="New Chat", help_text="Title of the chat conversation"
    )
    is_active = models.BooleanField(
        default=True, help_text="Whether this chat is currently active"
    )
    metadata = models.JSONField(
        default=dict,
        help_text="Additional metadata for the chat (user preferences, context, etc.)",
    )
    # Workflow state persistence for pause/resume
    workflow_state = models.JSONField(
        default=dict,
        help_text="Serialized workflow state for pause/resume functionality",
    )

    class Meta:
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["user", "-updated_at"]),
            models.Index(fields=["workflow"]),
        ]

    def __str__(self):
        return f"{self.user.username}: {self.title}"

    def get_messages(self) -> list["ChatMessage"]:
        """Get all messages in this chat, ordered by creation time."""
        return list(self.messages.all().order_by("created_at"))

    def add_message(
        self,
        message_type: str,
        content: str,
        role: str = "user",
        metadata: dict | None = None,
    ) -> "ChatMessage":
        """Add a new message to this chat."""
        return self.messages.create(
            message_type=message_type,
            content=content,
            role=role,
            metadata=metadata or {},
        )

    def get_context_messages(self, limit: int = 10) -> list["ChatMessage"]:
        """Get recent messages for context, excluding system messages."""
        return list(
            self.messages.exclude(message_type=MessageType.SYSTEM_MESSAGE).order_by(
                "-created_at"
            )[:limit]
        )

    def save_workflow_state(self, state: dict[str, Any]) -> None:
        """Save workflow state for pause/resume functionality."""
        self.workflow_state = state
        self.save(update_fields=["workflow_state", "updated_at"])

    def get_workflow_state(self) -> dict[str, Any]:
        """Get saved workflow state."""
        return self.workflow_state or {}

    def update_workflow_state(self, state: dict[str, Any]) -> None:
        """Update workflow state for the chat."""
        self.workflow_state = state
        self.save(update_fields=["workflow_state", "updated_at"])


class ChatMessage(TimeStampedMixin):
    """
    A message in a user chat. Messages can be of different types and contain metadata.
    Supports OpenAI agent context serialization for workflow pause/resume.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    chat = models.ForeignKey(
        UserChat,
        on_delete=models.CASCADE,
        related_name="messages",
        help_text="The chat this message belongs to",
    )
    message_type = models.CharField(
        max_length=30,
        choices=MessageType.choices,
        help_text="Type of message (user input, assistant response, tool call, etc.)",
    )
    role = models.CharField(
        max_length=20,
        choices=MessageRole.choices,
        help_text="Role of the message sender",
    )
    content = models.TextField(help_text="The message content")
    metadata = models.JSONField(
        default=dict,
        help_text="Additional metadata (tool calls, responses, error details, etc.)",
    )
    # OpenAI agent context for workflow pause/resume
    agent_context = models.JSONField(
        default=dict,
        help_text="Serialized OpenAI agent context for workflow continuity",
    )

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["chat", "created_at"]),
            models.Index(fields=["message_type"]),
        ]

    def __str__(self):
        return f"{self.chat.title}: {self.message_type} - {self.content[:50]}..."

    def get_metadata(self, key: str, default: Any = None) -> Any:
        """Get a specific metadata value."""
        return self.metadata.get(key, default)

    def set_metadata(self, key: str, value: Any) -> None:
        """Set a metadata value."""
        self.metadata[key] = value
        self.save(update_fields=["metadata"])

    def add_tool_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        result: Any | None = None,
        requires_approval: bool = False,
    ) -> None:
        """Add tool call information to metadata."""
        tool_calls = self.metadata.get("tool_calls", [])
        tool_calls.append(
            {
                "tool_name": tool_name,
                "arguments": arguments,
                "result": result,
                "requires_approval": requires_approval,
                "timestamp": self.created_at.isoformat(),
            }
        )
        self.metadata["tool_calls"] = tool_calls
        self.save(update_fields=["metadata"])

    def save_agent_context(self, context: dict[str, Any]) -> None:
        """Save OpenAI agent context for workflow continuity."""
        self.agent_context = context
        self.save(update_fields=["agent_context"])

    def get_agent_context(self) -> dict[str, Any]:
        """Get saved agent context."""
        return self.agent_context or {}

    def is_tool_message(self) -> bool:
        """Check if this is a tool-related message."""
        return self.message_type in [
            MessageType.TOOL_REQUEST,
            MessageType.TOOL_RESPONSE,
        ]

    def is_user_message(self) -> bool:
        """Check if this is a user message."""
        return self.message_type == MessageType.USER_INPUT

    def is_assistant_message(self) -> bool:
        """Check if this is an assistant message."""
        return self.message_type == MessageType.ASSISTANT_MESSAGE


class LifecycleEventQuerySet(models.QuerySet):
    """Disallow changing existing observations through the ordinary ORM."""

    def update(self, **kwargs):
        raise TypeError("Lifecycle events are immutable")

    def bulk_update(self, objs, fields, batch_size=None):
        raise TypeError("Lifecycle events are immutable")

    def bulk_create(  # noqa: PLR0913 - matches Django's public signature
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        if update_conflicts:
            raise TypeError("Lifecycle events are immutable")
        return super().bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=update_conflicts,
            update_fields=update_fields,
            unique_fields=unique_fields,
        )


class LifecycleEvent(models.Model):
    """Content-free, append-only lifecycle observation."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    key = models.CharField(max_length=255, unique=True)
    stage = models.CharField(max_length=64)
    occurred_at = models.DateTimeField()
    observed_at = models.DateTimeField(auto_now_add=True, db_index=True)
    task_id = models.CharField(max_length=128, blank=True, default="", db_index=True)
    thread_id = models.CharField(max_length=128, blank=True, default="", db_index=True)
    turn_id = models.CharField(max_length=128, blank=True, default="", db_index=True)
    tool_id = models.CharField(max_length=128, blank=True, default="")
    worker_id = models.CharField(max_length=128, blank=True, default="", db_index=True)
    question_id = models.CharField(max_length=128, blank=True, default="")
    message_id = models.CharField(max_length=128, blank=True, default="")
    related_thread_id = models.CharField(max_length=128, blank=True, default="")
    related_task_id = models.CharField(max_length=128, blank=True, default="")
    category = models.CharField(max_length=32, default="unknown")
    actor = models.CharField(max_length=32, default="unknown")
    state = models.CharField(max_length=32, default="unknown")
    attempt = models.PositiveIntegerField(default=1)

    objects = LifecycleEventQuerySet.as_manager()

    def __str__(self):
        return f"{self.stage} ({self.id})"

    def save(
        self, force_insert=False, force_update=False, using=None, update_fields=None
    ):
        if not self._state.adding or force_update or update_fields is not None:
            raise TypeError("Lifecycle events are immutable")
        # A new instance can still have an existing explicit primary key. Django's
        # normal save may update that row, so additions must always be inserts.
        return super().save(force_insert=True, using=using)


from django_ergo.analysis.models import AnalysisDataset  # noqa: E402,F401
from django_ergo.analysis.models import AnalysisJob  # noqa: E402,F401
from django_ergo.analysis.models import AnalysisWorkspace  # noqa: E402,F401
from django_ergo.costs.models import CostObservation  # noqa: E402,F401
from django_ergo.costs.models import CostOperation  # noqa: E402,F401
from django_ergo.decisions.models import DecisionCall  # noqa: E402,F401
from django_ergo.telegram.models import TelegramMediaDelivery  # noqa: E402,F401
from django_ergo.telegram.models import TelegramNotice  # noqa: E402,F401


def __getattr__(name):
    if name in {"StructuredCall", "StructuredCallStatus"}:
        from django_ergo.conversation import models as conversation_models

        return getattr(conversation_models, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
