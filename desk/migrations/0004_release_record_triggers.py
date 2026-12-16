"""Database-level protection for records that evidence a release.

Revisions and approvals were already append-only (0002). This extends the same guarantee to the
records that prove *what* was released and *how*: item identity, export files and their binding,
reconciliation receipts, confirmed import evidence and the audit trail. Triggers apply to every
SQL path available to the application role (ORM `.update()`, raw SQL, shell), not only to the
service functions. TRUNCATE and trigger administration by the table owner remain outside this
guarantee and are documented in docs/KNOWN_ISSUES.md.
"""
from django.db import migrations

FORWARD = r"""
CREATE FUNCTION desk_reject_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'DataDesk release records are append-only (%)', TG_TABLE_NAME;
END;
$$;

-- Items: only the head pointer and lifecycle state move, and the head never moves backwards.
CREATE FUNCTION desk_item_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'DataDesk items are never deleted';
    END IF;
    IF ROW(NEW.id, NEW.workspace_id, NEW.material_id, NEW.family, NEW.reference_id)
            IS DISTINCT FROM ROW(OLD.id, OLD.workspace_id, OLD.material_id, OLD.family, OLD.reference_id)
            OR NEW.number < OLD.number THEN
        RAISE EXCEPTION 'DataDesk item identity is immutable';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER desk_item_guard BEFORE UPDATE OR DELETE ON desk_item
    FOR EACH ROW EXECUTE FUNCTION desk_item_guard();

-- Exports: the file, its hash, audience, mapping and approval are fixed at creation.
-- The only permitted change is the one-way reconciliation receipt.
CREATE FUNCTION desk_export_guard() RETURNS trigger LANGUAGE plpgsql AS $$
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
CREATE TRIGGER desk_export_guard BEFORE UPDATE OR DELETE ON desk_export
    FOR EACH ROW EXECUTE FUNCTION desk_export_guard();

-- Import batches: source bytes, rows, hash and mapping are fixed; status moves staged -> confirmed once.
CREATE FUNCTION desk_batch_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'DataDesk import evidence is never deleted';
    END IF;
    IF ROW(NEW.id, NEW.workspace_id, NEW.actor_id, NEW.original, NEW.rows, NEW.sha256, NEW.mapping,
           NEW.profile_version, NEW.created)
            IS DISTINCT FROM ROW(OLD.id, OLD.workspace_id, OLD.actor_id, OLD.original, OLD.rows, OLD.sha256,
           OLD.mapping, OLD.profile_version, OLD.created)
            OR NOT (OLD.status = 'staged' AND NEW.status = 'confirmed') THEN
        RAISE EXCEPTION 'DataDesk import evidence is immutable';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER desk_batch_guard BEFORE UPDATE OR DELETE ON desk_importbatch
    FOR EACH ROW EXECUTE FUNCTION desk_batch_guard();

CREATE TRIGGER desk_audit_immutable BEFORE UPDATE OR DELETE ON desk_audit
    FOR EACH ROW EXECUTE FUNCTION desk_reject_change();

-- Separation of duties also holds for approvals inserted outside the review service.
CREATE FUNCTION desk_approval_independent() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM desk_revision WHERE id = NEW.revision_id AND actor_id = NEW.reviewer_id) THEN
        RAISE EXCEPTION 'A revision author cannot approve that revision';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER desk_approval_independent BEFORE INSERT ON desk_approval
    FOR EACH ROW EXECUTE FUNCTION desk_approval_independent();
"""

REVERSE = r"""
DROP TRIGGER desk_approval_independent ON desk_approval;
DROP FUNCTION desk_approval_independent();
DROP TRIGGER desk_audit_immutable ON desk_audit;
DROP TRIGGER desk_batch_guard ON desk_importbatch;
DROP FUNCTION desk_batch_guard();
DROP TRIGGER desk_export_guard ON desk_export;
DROP FUNCTION desk_export_guard();
DROP TRIGGER desk_item_guard ON desk_item;
DROP FUNCTION desk_item_guard();
DROP FUNCTION desk_reject_change();
"""


class Migration(migrations.Migration):
    dependencies = [("desk", "0003_audit_correction_and_states")]
    operations = [migrations.RunSQL(FORWARD, REVERSE)]
