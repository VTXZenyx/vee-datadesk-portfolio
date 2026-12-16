"""Session 23: database guards for the lifecycle and governance records (D-122 to D-127).

- An item's lifecycle (active/retired) may only change to match the newest approved retirement decision.
- Retirement requests, product issues, relations and export profiles are never deleted; their identity is fixed.
  A retirement request can only be decided once.
- Issue history and duplicate decisions are append-only.
- Export files also fix the profile version they were built with.
"""
from django.db import migrations

FORWARD = r"""
CREATE FUNCTION desk_item_lifecycle_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE latest text;
BEGIN
    IF NEW.lifecycle IS DISTINCT FROM OLD.lifecycle THEN
        SELECT action INTO latest FROM desk_retirement
            WHERE item_id = NEW.id AND status = 'approved' ORDER BY decided_at DESC, id DESC LIMIT 1;
        IF latest IS NULL OR (NEW.lifecycle = 'retired') <> (latest = 'retire') THEN
            RAISE EXCEPTION 'DataDesk lifecycle changes need an approved retirement decision';
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER desk_item_lifecycle BEFORE UPDATE ON desk_item
    FOR EACH ROW EXECUTE FUNCTION desk_item_lifecycle_guard();

CREATE FUNCTION desk_retirement_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'DataDesk retirement records are never deleted';
    END IF;
    IF OLD.status <> 'requested'
            OR ROW(NEW.id, NEW.workspace_id, NEW.item_id, NEW.action, NEW.reason, NEW.note, NEW.replacement_id,
                   NEW.effective, NEW.revision_id, NEW.requested_by_id, NEW.created)
               IS DISTINCT FROM ROW(OLD.id, OLD.workspace_id, OLD.item_id, OLD.action, OLD.reason, OLD.note,
                   OLD.replacement_id, OLD.effective, OLD.revision_id, OLD.requested_by_id, OLD.created) THEN
        RAISE EXCEPTION 'DataDesk retirement decisions are recorded once';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER desk_retirement_guard BEFORE UPDATE OR DELETE ON desk_retirement
    FOR EACH ROW EXECUTE FUNCTION desk_retirement_guard();

CREATE FUNCTION desk_issue_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'DataDesk product issues are never deleted';
    END IF;
    IF ROW(NEW.id, NEW.workspace_id, NEW.item_id, NEW.revision_id, NEW.category, NEW.source, NEW.fingerprint,
           NEW.created_by_id, NEW.created)
            IS DISTINCT FROM ROW(OLD.id, OLD.workspace_id, OLD.item_id, OLD.revision_id, OLD.category, OLD.source,
           OLD.fingerprint, OLD.created_by_id, OLD.created) THEN
        RAISE EXCEPTION 'DataDesk product issue identity is immutable';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER desk_issue_guard BEFORE UPDATE OR DELETE ON desk_productissue
    FOR EACH ROW EXECUTE FUNCTION desk_issue_guard();
CREATE TRIGGER desk_issue_event_immutable BEFORE UPDATE OR DELETE ON desk_issueevent
    FOR EACH ROW EXECUTE FUNCTION desk_reject_change();
CREATE TRIGGER desk_duplicate_decision_immutable BEFORE UPDATE OR DELETE ON desk_duplicatedecision
    FOR EACH ROW EXECUTE FUNCTION desk_reject_change();

CREATE FUNCTION desk_relation_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'DataDesk product relations are never deleted';
    END IF;
    IF ROW(NEW.id, NEW.workspace_id, NEW.item_id, NEW.other_id, NEW.kind, NEW.note, NEW.proposed_by_id, NEW.created)
            IS DISTINCT FROM ROW(OLD.id, OLD.workspace_id, OLD.item_id, OLD.other_id, OLD.kind, OLD.note,
           OLD.proposed_by_id, OLD.created)
            OR OLD.status IN ('declined', 'ended') THEN
        RAISE EXCEPTION 'DataDesk product relations change only by decision';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER desk_relation_guard BEFORE UPDATE OR DELETE ON desk_productrelation
    FOR EACH ROW EXECUTE FUNCTION desk_relation_guard();

CREATE FUNCTION desk_profile_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'DataDesk export profiles are never deleted';
    END IF;
    IF ROW(NEW.id, NEW.workspace_id, NEW.key, NEW.version, NEW.name, NEW.audience, NEW.family, NEW.columns,
           NEW.created_by_id, NEW.created)
            IS DISTINCT FROM ROW(OLD.id, OLD.workspace_id, OLD.key, OLD.version, OLD.name, OLD.audience, OLD.family,
           OLD.columns, OLD.created_by_id, OLD.created)
            OR OLD.status = 'retired' OR (OLD.status = 'active' AND NEW.status = 'draft') THEN
        RAISE EXCEPTION 'DataDesk export profile versions are immutable';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER desk_profile_guard BEFORE UPDATE OR DELETE ON desk_exportprofile
    FOR EACH ROW EXECUTE FUNCTION desk_profile_guard();

CREATE OR REPLACE FUNCTION desk_export_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'DataDesk exports are never deleted';
    END IF;
    IF ROW(NEW.id, NEW.approval_id, NEW.actor_id, NEW.audience, NEW.profile_version, NEW.mapping,
           NEW.sha256, NEW.payload, NEW.created, NEW.profile_id)
            IS DISTINCT FROM ROW(OLD.id, OLD.approval_id, OLD.actor_id, OLD.audience, OLD.profile_version,
           OLD.mapping, OLD.sha256, OLD.payload, OLD.created, OLD.profile_id)
            OR OLD.reconciled
            OR NOT NEW.reconciled THEN
        RAISE EXCEPTION 'DataDesk export files are immutable; reconciliation is recorded once';
    END IF;
    RETURN NEW;
END;
$$;
"""

REVERSE = r"""
CREATE OR REPLACE FUNCTION desk_export_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'DataDesk exports are never deleted';
    END IF;
    IF ROW(NEW.id, NEW.approval_id, NEW.actor_id, NEW.audience, NEW.profile_version, NEW.mapping,
           NEW.sha256, NEW.payload, NEW.created)
            IS DISTINCT FROM ROW(OLD.id, OLD.approval_id, OLD.actor_id, OLD.audience, OLD.profile_version,
           OLD.mapping, OLD.sha256, OLD.payload, OLD.created)
            OR OLD.reconciled
            OR NOT NEW.reconciled THEN
        RAISE EXCEPTION 'DataDesk export files are immutable; reconciliation is recorded once';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER desk_profile_guard ON desk_exportprofile;
DROP FUNCTION desk_profile_guard();
DROP TRIGGER desk_relation_guard ON desk_productrelation;
DROP FUNCTION desk_relation_guard();
DROP TRIGGER desk_duplicate_decision_immutable ON desk_duplicatedecision;
DROP TRIGGER desk_issue_event_immutable ON desk_issueevent;
DROP TRIGGER desk_issue_guard ON desk_productissue;
DROP FUNCTION desk_issue_guard();
DROP TRIGGER desk_retirement_guard ON desk_retirement;
DROP FUNCTION desk_retirement_guard();
DROP TRIGGER desk_item_lifecycle ON desk_item;
DROP FUNCTION desk_item_lifecycle_guard();
"""


class Migration(migrations.Migration):
    dependencies = [("desk", "0019_stage1_lifecycle_governance")]
    operations = [migrations.RunSQL(FORWARD, REVERSE)]
