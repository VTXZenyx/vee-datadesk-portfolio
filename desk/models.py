import uuid

from django.conf import settings
from django.db import models


class Workspace(models.Model):
    name = models.CharField(max_length=120, unique=True)
    # Owner-configured, versioned settings (see desk/policy.py): AI disclosure, product families.
    policy = models.JSONField(default=dict, blank=True)


class Membership(models.Model):
    """One employee account in one company workspace.

    `role` is the account type: owner, employee, or one of the original single-responsibility
    roles kept for compatibility (operator, reviewer, publisher, steward). `capabilities`
    lists what an owner or employee may do; the original roles have fixed capability sets
    (see desk/access.py). Independent approval is always enforced by services and the database.
    """
    ROLES = ("operator", "reviewer", "publisher", "steward", "owner", "employee")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    role = models.CharField(max_length=12, choices=[(x, x.title()) for x in ROLES])
    capabilities = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "user"], name="desk_member_unique"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    role__in=("operator", "reviewer", "publisher", "steward", "owner", "employee")
                ),
                name="desk_role_known",
            ),
        ]


class FamilyVersion(models.Model):
    """Immutable history of configured product-family definitions (Session 11)."""
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    key = models.CharField(max_length=12)
    version = models.PositiveIntegerField()
    definition = models.JSONField()
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["workspace", "key", "version"], name="desk_family_version")]


class Item(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    material_id = models.CharField(max_length=96, db_collation="C")
    family = models.CharField(max_length=12)
    number = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=12, default="draft")
    reference = models.ForeignKey(
        "Revision", null=True, on_delete=models.PROTECT, related_name="variants"
    )
    # Session 23 (DD10/BR16, D-122): active or retired (withdrawn). Changes only through an independently
    # approved Retirement record; a database trigger checks the newest approved decision matches.
    lifecycle = models.CharField(max_length=10, default="active")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "material_id"], name="desk_exact_identity"
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=("historical", "draft", "review", "returned", "approved")
                ),
                name="desk_state_known",
            ),
            models.CheckConstraint(
                condition=models.Q(number__gt=0), name="desk_head_positive"
            ),
            models.CheckConstraint(
                condition=models.Q(lifecycle__in=("active", "retired")), name="desk_lifecycle_known"
            ),
        ]


class Revision(models.Model):
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="revisions")
    number = models.PositiveIntegerField()
    schema_version = models.CharField(max_length=32, default="synthetic-v1")
    facts = models.JSONField(default=dict)
    evidence = models.JSONField(default=dict)
    issues = models.JSONField(default=list)
    nominal_mm = models.DecimalField(max_digits=9, decimal_places=3, null=True)
    verified = models.BooleanField(default=False)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["item", "number"], name="desk_exact_revision"
            ),
            models.CheckConstraint(
                condition=models.Q(number__gt=0), name="desk_revision_positive"
            ),
        ]


class Approval(models.Model):
    revision = models.OneToOneField(
        Revision, on_delete=models.PROTECT, related_name="approval"
    )
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    schema_version = models.CharField(max_length=32)
    profile_version = models.CharField(max_length=32)
    # Business-knowledge version frozen at approval, so released descriptions never change later.
    knowledge_version = models.PositiveIntegerField(default=0)
    # Configured-family definition version frozen at approval (0 for built-in families), so an
    # approved record keeps being exported and described under the rules it was approved with.
    family_version = models.PositiveIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)


class ImportBatch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    original = models.BinaryField()
    rows = models.JSONField()
    sha256 = models.CharField(max_length=64)
    mapping = models.JSONField()
    profile_version = models.CharField(max_length=32)
    status = models.CharField(max_length=12, default="staged")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "sha256", "profile_version"],
                name="desk_batch_replay",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=("staged", "confirmed")),
                name="desk_batch_state_known",
            ),
        ]


class Export(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    approval = models.ForeignKey(Approval, on_delete=models.PROTECT)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="+", on_delete=models.PROTECT
    )
    audience = models.CharField(max_length=12)
    profile_version = models.CharField(max_length=32)
    mapping = models.JSONField()
    sha256 = models.CharField(max_length=64)
    payload = models.BinaryField()
    reconciled = models.BooleanField(default=False)
    reconciled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="+", null=True, on_delete=models.PROTECT
    )
    reconciled_at = models.DateTimeField(null=True)
    knowledge_version = models.PositiveIntegerField(default=0)
    # Session 23 (DD23/BR20, D-126): the exact export profile version used; null for the fixed products-v1 contract.
    profile = models.ForeignKey("ExportProfile", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["approval", "audience", "profile_version"],
                name="desk_export_replay",
            ),
            models.CheckConstraint(
                condition=models.Q(audience__in=("customer", "internal")),
                name="desk_audience_known",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        reconciled=False,
                        reconciled_at__isnull=True,
                        reconciled_by__isnull=True,
                    )
                    | models.Q(
                        reconciled=True,
                        reconciled_at__isnull=False,
                        reconciled_by__isnull=False,
                    )
                ),
                name="desk_receipt_consistent",
            ),
        ]


AUDIT_KINDS = (
        "created", "imported", "saved", "submitted", "approved", "returned",
        "exported", "downloaded", "reconciled",
        # Session 23: lifecycle, historical issues, duplicate decisions and relationships.
        "retirement_requested", "retired", "reinstated", "retirement_declined", "retirement_cancelled",
        "issue_recorded", "issue_updated", "duplicate_decided", "relation_proposed", "relation_confirmed",
        "relation_ended",
)


class Audit(models.Model):
    KINDS = AUDIT_KINDS
    item = models.ForeignKey(Item, related_name="events", on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    kind = models.CharField(max_length=24)
    # Only a returned revision can have a reviewer note. Reviewer and steward only; never projected.
    note = models.CharField(max_length=500, blank=True)
    # A fixed, operator-visible instruction chosen from services.CORRECTIONS. Never free text.
    correction = models.CharField(max_length=120, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=AUDIT_KINDS),
                name="desk_audit_kind_known",
            ),
            models.CheckConstraint(
                condition=models.Q(kind="returned") | models.Q(note="", correction=""),
                name="desk_audit_note_only_on_return",
            ),
        ]


class SignInThrottle(models.Model):
    """Failed sign-in counters keyed by a keyed hash, never by the typed username or password."""
    key = models.CharField(max_length=64, unique=True)
    failures = models.PositiveIntegerField(default=0)
    window_start = models.DateTimeField()
    locked_until = models.DateTimeField(null=True)


class Conversation(models.Model):
    """An employee's assistant session, optionally bound to one draft item."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    item = models.ForeignKey(Item, null=True, on_delete=models.PROTECT, related_name="conversations")
    provider = models.CharField(max_length=24)
    tool_calls = models.PositiveIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    # Session 17 (D-69): message text removed under the retention policy; structure and proposals kept.
    redacted_at = models.DateTimeField(null=True, blank=True)


class Message(models.Model):
    AUTHORS = ("employee", "assistant")
    conversation = models.ForeignKey(Conversation, on_delete=models.PROTECT, related_name="messages")
    author = models.CharField(max_length=12)
    text = models.CharField(max_length=2000)
    submission = models.UUIDField(null=True, blank=True)
    # Assistant messages: structured result (intent, products shown, comparison, chosen reference,
    # planned product, wording source). It is the conversation state for the next turn.
    data = models.JSONField(default=dict, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=models.Q(author__in=("employee", "assistant")), name="desk_message_author_known"),
            models.UniqueConstraint(fields=("conversation", "submission", "author"),
                                    condition=models.Q(submission__isnull=False), name="desk_message_submission")]


class Proposal(models.Model):
    """A typed candidate change. It only becomes a fact through the ordinary domain services."""
    KINDS = ("create", "field")
    ORIGINS = ("supplied", "reused", "imported")
    STATES = ("pending", "accepted", "rejected", "stale", "invalid")
    conversation = models.ForeignKey(Conversation, on_delete=models.PROTECT, related_name="proposals")
    kind = models.CharField(max_length=8)
    field = models.CharField(max_length=24, blank=True)
    value = models.CharField(max_length=500, blank=True)
    family = models.CharField(max_length=12, blank=True)
    reference = models.ForeignKey(Revision, null=True, on_delete=models.PROTECT, related_name="+")
    draft_proposal = models.ForeignKey("self", null=True, on_delete=models.PROTECT, related_name="+")
    base_number = models.PositiveIntegerField(null=True)
    origin = models.CharField(max_length=12)
    source = models.JSONField(default=dict)
    status = models.CharField(max_length=10, default="pending")
    problem = models.CharField(max_length=200, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, related_name="+", on_delete=models.PROTECT)
    decided_at = models.DateTimeField(null=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(kind__in=("create", "field")), name="desk_proposal_kind_known"),
            models.CheckConstraint(condition=models.Q(origin__in=("supplied", "reused", "imported")),
                                   name="desk_proposal_origin_known"),
            models.CheckConstraint(
                condition=models.Q(status__in=("pending", "accepted", "rejected", "stale", "invalid")),
                name="desk_proposal_state_known"),
        ]


class AIProviderBudget(models.Model):
    """Singleton row used to serialize provider budget and turn admission."""
    blocked = models.BooleanField(default=False)


class AIProviderTurn(models.Model):
    message = models.OneToOneField(Message, on_delete=models.PROTECT)
    expires_at = models.DateTimeField(db_index=True)
    finished_at = models.DateTimeField(null=True)


class AIProviderAttempt(models.Model):
    """Amounts use integral millionths of NZD."""
    turn = models.ForeignKey(AIProviderTurn, on_delete=models.PROTECT)
    request_id = models.UUIDField(unique=True)
    pricing_version = models.CharField(max_length=40)
    reserved = models.PositiveBigIntegerField()
    settled = models.PositiveBigIntegerField(null=True)
    input_limit = models.PositiveIntegerField()
    output_limit = models.PositiveIntegerField()
    input_tokens = models.PositiveIntegerField(null=True)
    output_tokens = models.PositiveIntegerField(null=True)
    cached_input_tokens = models.PositiveIntegerField(default=0)
    reasoning_tokens = models.PositiveIntegerField(default=0)
    state = models.CharField(max_length=12, default="reserved")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=(
                models.Q(state__in=("reserved", "uncertain"), settled__isnull=True,
                         input_tokens__isnull=True, output_tokens__isnull=True)
                | models.Q(state="settled", settled__isnull=False, input_tokens__isnull=False,
                           output_tokens__isnull=False, settled__lte=models.F("reserved"),
                           input_tokens__lte=models.F("input_limit"), output_tokens__lte=models.F("output_limit"))
                # D-62: refused before processing (HTTP 400/401/403/404): recorded, never billed.
                | models.Q(state="rejected", settled=0, input_tokens=0, output_tokens=0)
            ),
            name="desk_ai_attempt_accounting",
        )]


class KnowledgeItem(models.Model):
    """One proposed or approved piece of workspace business knowledge. Never a technical rule.

    kinds: alias (a word employees use -> exact grade/classification values, for search),
    term (preferred classification wording and its variants), code (product-code pattern for a
    family), description (customer short/long description template).
    Lifecycle: proposed -> active | rejected; active -> retired. A correction is a new version
    that supersedes the old one. Activation needs someone other than the proposer.
    """
    KINDS = ("alias", "term", "code", "description", "relation")
    STATES = ("proposed", "active", "rejected", "retired")
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    kind = models.CharField(max_length=12)
    key = models.CharField(max_length=96)
    family = models.CharField(max_length=12, blank=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=10, default="proposed")
    version = models.PositiveIntegerField(default=1)
    supersedes = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    origin = models.CharField(max_length=24)          # analysis | correction | search | employee
    evidence = models.JSONField(default=list)         # [{"item", "material_id", "revision", "value"}]
    support = models.PositiveIntegerField(default=0)
    exceptions = models.JSONField(default=list)
    proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    decided_at = models.DateTimeField(null=True)
    retired_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, related_name="+")
    retired_at = models.DateTimeField(null=True)
    reason = models.CharField(max_length=300, blank=True)
    uses = models.PositiveIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(kind__in=("alias", "term", "code", "description", "relation")),
                                   name="desk_knowledge_kind_known"),
            models.CheckConstraint(condition=models.Q(status__in=("proposed", "active", "rejected", "retired")),
                                   name="desk_knowledge_state_known"),
            models.CheckConstraint(condition=models.Q(decided_by__isnull=True) | ~models.Q(decided_by=models.F("proposed_by")),
                                   name="desk_knowledge_independent"),
        ]


class KnowledgeVersion(models.Model):
    """Immutable snapshot of the active knowledge after each change. Approvals and exports cite it."""
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    snapshot = models.JSONField(default=list)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    change = models.CharField(max_length=200)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["workspace", "number"], name="desk_knowledge_version_unique")]


class SourceDocument(models.Model):
    """A supplier list or specification table imported as untrusted data, with row provenance.

    Parsed locally (CSV or XLSX); never sent to an AI service. Price and cost columns are dropped
    before storage. Values become *suggestions* only, and stay unverified until an employee checks
    them. The stored rows are immutable once confirmed.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    sheet = models.CharField(max_length=60, blank=True)
    sha256 = models.CharField(max_length=64)
    mapping = models.JSONField(default=dict)        # column header -> field, or a reason it was ignored
    rows = models.JSONField(default=list)           # [{"row": n, "values": {...}, "text": "...", "issues": [...]}]
    status = models.CharField(max_length=12, default="staged")
    created = models.DateTimeField(auto_now_add=True)
    # Session 17 (D-70): a newer confirmed document can supersede this one. Rows stay stored and
    # immutable, so approved records that cited them remain reproducible; new work uses current rows.
    superseded_by = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="replaces")
    superseded_at = models.DateTimeField(null=True, blank=True)
    superseded_actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                         related_name="+")
    note = models.CharField(max_length=200, blank=True)

    @property
    def current(self):
        return self.status == "confirmed" and self.superseded_by_id is None

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(superseded_by__isnull=True) | ~models.Q(superseded_by=models.F("id")),
                                   name="desk_source_not_self_superseded"),
            models.UniqueConstraint(fields=["workspace", "sha256"], name="desk_source_replay"),
            models.CheckConstraint(condition=models.Q(status__in=("staged", "confirmed")), name="desk_source_state_known"),
        ]


class RetentionRun(models.Model):
    """Append-only record of each applied retention run (Session 17, D-69): the policy used and
    what was removed, by category. Counts only; never the removed content."""
    created = models.DateTimeField(auto_now_add=True)
    operator = models.CharField(max_length=60)
    applied = models.BooleanField(default=True)
    policy = models.JSONField(default=dict)
    counts = models.JSONField(default=dict)


# ------------------------------------------------------------------------------------------------------------
# Session 23: Stage 1 lifecycle and governance records. Fictional-data policy, provisional until a business
# confirms its own (docs/DECISIONS.md D-122 to D-127).

class Retirement(models.Model):
    """A request to withdraw (retire) an approved product, or to reinstate a withdrawn one (DD10/BR16, D-122).

    Requested by an editor, decided by someone else with approval permission. Nothing is deleted: identity,
    revisions, approvals, exports and audit stay. The item's lifecycle changes only on an approved decision, and a
    database trigger checks that it always matches the newest approved decision."""
    ACTIONS = ("retire", "reinstate")
    REASONS = {"discontinued": "Discontinued", "superseded": "Replaced by another product",
               "duplicate": "Duplicate record", "data_error": "Record created in error",
               "supplier_withdrawn": "Supplier no longer supplies it", "other": "Other (see note)"}
    STATES = ("requested", "approved", "declined", "cancelled")
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="retirements")
    action = models.CharField(max_length=10)
    reason = models.CharField(max_length=20)
    note = models.CharField(max_length=300, blank=True)
    replacement = models.ForeignKey(Item, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    effective = models.DateField()
    revision = models.ForeignKey(Revision, null=True, on_delete=models.PROTECT, related_name="+")
    status = models.CharField(max_length=10, default="requested")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                   related_name="+")
    decision_note = models.CharField(max_length=300, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(action__in=("retire", "reinstate")), name="desk_retire_action"),
            models.CheckConstraint(condition=models.Q(status__in=("requested", "approved", "declined", "cancelled")),
                                   name="desk_retire_state"),
            models.CheckConstraint(condition=models.Q(reason__in=("discontinued", "superseded", "duplicate",
                                                                  "data_error", "supplier_withdrawn", "other")),
                                   name="desk_retire_reason"),
            models.CheckConstraint(condition=models.Q(decided_by__isnull=True) | ~models.Q(decided_by=models.F("requested_by"))
                                   | models.Q(status="cancelled"), name="desk_retire_independent"),
            models.CheckConstraint(condition=models.Q(replacement__isnull=True) | ~models.Q(replacement=models.F("item")),
                                   name="desk_retire_not_self"),
            models.CheckConstraint(condition=models.Q(status="requested", decided_at__isnull=True)
                                   | (~models.Q(status="requested") & models.Q(decided_at__isnull=False)),
                                   name="desk_retire_decided"),
            models.UniqueConstraint(fields=["item"], condition=models.Q(status="requested"), name="desk_retire_one_open"),
        ]


class ProductIssue(models.Model):
    """A recorded product-data issue on a historical or imported record (DD22/BR19, D-123).

    Lifecycle: open -> under_review -> resolution_proposed -> resolved | accepted (an authorised, documented
    exception) | closed (not an issue); a closed or resolved issue can be reopened with a reason. Closing an issue
    never makes a record valid: technical validation of the revision stays authoritative. Approved revisions are
    never edited to hide an issue."""
    CATEGORIES = {"missing_value": "Missing required value", "inconsistent_value": "Inconsistent value",
                  "unit_suspect": "Unit or decimal looks wrong", "description": "Description problem",
                  "identifier": "Identifier problem", "duplicate_suspect": "Possible duplicate",
                  "supplier_conflict": "Disagrees with supplier document", "classification": "Classification problem",
                  "other": "Other"}
    SEVERITIES = {"blocking": "Blocks approval", "observation": "Observation (does not block)"}
    SOURCES = {"validation": "Technical validation", "import": "Workbook import", "employee": "Employee",
               "review": "Reviewer", "scan": "Historical data scan", "assistant": "Assistant (employee confirmed)"}
    STATES = ("open", "under_review", "resolution_proposed", "resolved", "accepted", "closed")
    OPEN_STATES = ("open", "under_review", "resolution_proposed")
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="data_issues")
    revision = models.ForeignKey(Revision, null=True, on_delete=models.PROTECT, related_name="+")
    category = models.CharField(max_length=20)
    severity = models.CharField(max_length=12)
    source = models.CharField(max_length=12)
    field = models.CharField(max_length=24, blank=True)
    description = models.CharField(max_length=300)
    evidence = models.JSONField(default=dict, blank=True)
    fingerprint = models.CharField(max_length=64)
    status = models.CharField(max_length=20, default="open")
    assignee = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                 related_name="+")
    resolution = models.CharField(max_length=300, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(category__in=("missing_value", "inconsistent_value", "unit_suspect",
                                                                    "description", "identifier", "duplicate_suspect",
                                                                    "supplier_conflict", "classification", "other")),
                                   name="desk_issue_category"),
            models.CheckConstraint(condition=models.Q(severity__in=("blocking", "observation")), name="desk_issue_severity"),
            models.CheckConstraint(condition=models.Q(source__in=("validation", "import", "employee", "review", "scan",
                                                                  "assistant")), name="desk_issue_source"),
            models.CheckConstraint(condition=models.Q(status__in=("open", "under_review", "resolution_proposed", "resolved",
                                                                  "accepted", "closed")), name="desk_issue_state"),
            # One open issue per finding: the same detection never creates a second open copy.
            models.UniqueConstraint(fields=["item", "fingerprint"],
                                    condition=models.Q(status__in=("open", "under_review", "resolution_proposed")),
                                    name="desk_issue_one_open"),
        ]
        indexes = [models.Index(fields=["workspace", "status"], name="desk_issue_ws_status")]


class IssueEvent(models.Model):
    """Append-only status history of a product issue (database trigger)."""
    issue = models.ForeignKey(ProductIssue, on_delete=models.PROTECT, related_name="events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    from_status = models.CharField(max_length=20, blank=True)
    to_status = models.CharField(max_length=20)
    note = models.CharField(max_length=300, blank=True)
    created = models.DateTimeField(auto_now_add=True)


class DuplicateDecision(models.Model):
    """A recorded decision about a suspected duplicate pair (BR04, D-124). Append-only.

    The decision is bound to the two compared revisions and a fingerprint of the compared values: a later warning
    for the same pair is only suppressed while those values are unchanged. Nothing is merged or deleted."""
    DECISIONS = {"duplicate": "Confirmed duplicate", "distinct": "Legitimately distinct product",
                 "variant": "Related variant", "unresolved": "Unresolved - needs more information"}
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="duplicate_decisions")
    other = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="+")
    item_revision = models.PositiveIntegerField()
    other_revision = models.PositiveIntegerField()
    matched = models.JSONField(default=list)          # field names whose values matched
    differing = models.JSONField(default=list)        # field names that differ
    fingerprint = models.CharField(max_length=64)
    decision = models.CharField(max_length=12)
    justification = models.CharField(max_length=300)
    policy = models.CharField(max_length=40, default="duplicates-v1")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(decision__in=("duplicate", "distinct", "variant", "unresolved")),
                                   name="desk_duplicate_decision"),
            models.CheckConstraint(condition=~models.Q(item=models.F("other")), name="desk_duplicate_pair"),
        ]


class ProductRelation(models.Model):
    """A governed catalogue relationship between two distinct products (BR03, D-125).

    Proposed by an editor, confirmed by someone else with approval permission, ended (never deleted) the same
    way. A relationship is catalogue navigation and reuse guidance only, never proof of interchangeability."""
    KINDS = {"variant_of": "Variant of", "replaces": "Replaces", "related": "Related product"}
    STATES = ("proposed", "active", "declined", "ended")
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="relations")
    other = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="inverse_relations")
    kind = models.CharField(max_length=12)
    note = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=10, default="proposed")
    proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                   related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    ended_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                 related_name="+")
    ended_at = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(kind__in=("variant_of", "replaces", "related")), name="desk_relation_kind"),
            models.CheckConstraint(condition=models.Q(status__in=("proposed", "active", "declined", "ended")),
                                   name="desk_relation_state"),
            models.CheckConstraint(condition=~models.Q(item=models.F("other")), name="desk_relation_pair"),
            models.CheckConstraint(condition=models.Q(decided_by__isnull=True) | ~models.Q(decided_by=models.F("proposed_by")),
                                   name="desk_relation_independent"),
            models.UniqueConstraint(fields=["item", "other", "kind"], condition=models.Q(status__in=("proposed", "active")),
                                    name="desk_relation_one_live"),
        ]


class ExportProfile(models.Model):
    """A versioned, governed customer or internal workbook layout (DD23/BR20, D-126).

    A profile only selects and orders fields the audience may already receive (the audience projection is the
    ceiling; restricted fields can never be added). Draft -> active (approved by someone other than the author)
    -> retired; a change is a new version. Exports record the exact profile version, so historical files stay
    reproducible. Profiles shipped with the fictional data are fictional examples, not customer requirements."""
    STATES = ("draft", "active", "retired")
    workspace = models.ForeignKey(Workspace, on_delete=models.PROTECT)
    key = models.CharField(max_length=24)
    version = models.PositiveIntegerField()
    name = models.CharField(max_length=80)
    audience = models.CharField(max_length=12)
    family = models.CharField(max_length=12)
    columns = models.JSONField(default=list)     # [{"field": "...", "heading": "..."}] in order
    status = models.CharField(max_length=10, default="draft")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    activated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                     related_name="+")
    activated_at = models.DateTimeField(null=True, blank=True)
    retired_at = models.DateTimeField(null=True, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    @property
    def label(self):
        return f"profile:{self.key}:v{self.version}"

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(status__in=("draft", "active", "retired")), name="desk_profile_state"),
            models.CheckConstraint(condition=models.Q(audience__in=("customer", "internal")), name="desk_profile_audience"),
            models.CheckConstraint(condition=models.Q(activated_by__isnull=True) | ~models.Q(activated_by=models.F("created_by")),
                                   name="desk_profile_independent"),
            models.UniqueConstraint(fields=["workspace", "key", "version"], name="desk_profile_version"),
            models.UniqueConstraint(fields=["workspace", "key"], condition=models.Q(status="active"),
                                    name="desk_profile_one_active"),
        ]
