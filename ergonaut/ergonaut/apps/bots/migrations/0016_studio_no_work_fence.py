"""Closure records, successor links, and database guards for closed Studio bridge jobs.

The guards hold for every writer, including processes still running older code. Reversal is
refused once any closure exists.
"""

import uuid

import django.db.models.deletion
from django.db import migrations, models

FORWARD = """
CREATE FUNCTION studio_closure_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP <> 'INSERT' THEN
    RAISE EXCEPTION 'Studio closure records are immutable' USING ERRCODE = 'check_violation';
  END IF;
  IF NOT EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgejob
                 WHERE id = NEW.job_id AND status = 'closed_no_work')
     OR EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeartifact WHERE job_id = NEW.job_id) THEN
    RAISE EXCEPTION 'Studio job is not in a closable state' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER studio_closure_guard BEFORE INSERT OR UPDATE OR DELETE
ON ergonaut_bots_studiobridgeclosure FOR EACH ROW EXECUTE FUNCTION studio_closure_guard();

CREATE FUNCTION studio_job_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  -- OLD and NEW are only touched where the operation defines them.
  IF TG_OP = 'INSERT' THEN
    IF NEW.successor_of_id IS NOT NULL AND NOT EXISTS
      (SELECT 1 FROM ergonaut_bots_studiobridgeclosure WHERE job_id = NEW.successor_of_id) THEN
      RAISE EXCEPTION 'Studio successor needs a closed predecessor' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
  END IF;
  IF EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeclosure WHERE job_id = OLD.id) THEN
    RAISE EXCEPTION 'Studio job is permanently closed' USING ERRCODE = 'check_violation';
  END IF;
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  IF NEW.successor_of_id IS DISTINCT FROM OLD.successor_of_id THEN
    RAISE EXCEPTION 'Studio successor links are immutable' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER studio_job_guard BEFORE INSERT OR UPDATE OR DELETE
ON ergonaut_bots_studiobridgejob FOR EACH ROW EXECUTE FUNCTION studio_job_guard();

CREATE FUNCTION studio_intent_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP <> 'INSERT' THEN
    IF EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeclosure WHERE job_id = OLD.job_id) THEN
      RAISE EXCEPTION 'Studio intent is permanently closed' USING ERRCODE = 'check_violation';
    END IF;
  END IF;
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  -- A stale snapshot could miss a closure committed while this writer waited.
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'Studio intent fencing requires read committed isolation';
  END IF;
  PERFORM 1 FROM ergonaut_bots_studiobridgequeuebinding
    WHERE original_intent_id = NEW.intent_id ORDER BY queue_intent_id FOR UPDATE;
  IF EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeintent i
             JOIN ergonaut_bots_studiobridgeclosure c ON c.job_id = i.job_id
             WHERE i.intent_id = NEW.intent_id) THEN
    RAISE EXCEPTION 'Studio intent is permanently closed' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER studio_intent_guard BEFORE INSERT OR UPDATE OR DELETE
ON ergonaut_bots_studiobridgeintent FOR EACH ROW EXECUTE FUNCTION studio_intent_guard();

CREATE FUNCTION studio_binding_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeintent i
             JOIN ergonaut_bots_studiobridgeclosure c ON c.job_id = i.job_id
             WHERE i.intent_id = OLD.original_intent_id) THEN
    RAISE EXCEPTION 'Studio queue binding is permanently closed' USING ERRCODE = 'check_violation';
  END IF;
  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER studio_binding_guard BEFORE UPDATE OR DELETE
ON ergonaut_bots_studiobridgequeuebinding FOR EACH ROW EXECUTE FUNCTION studio_binding_guard();

CREATE FUNCTION studio_artifact_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  -- A stale snapshot could miss a closure committed while this writer waited.
  IF current_setting('transaction_isolation') <> 'read committed' THEN
    RAISE EXCEPTION 'Studio artifact fencing requires read committed isolation';
  END IF;
  -- Serialize with closure on the parent job, which closure holds FOR UPDATE from before it
  -- counts artifacts until it commits. The foreign key is deferred, so it locks only at commit.
  -- FOR SHARE (not FOR KEY SHARE) also conflicts with the status update closure must make.
  PERFORM 1 FROM ergonaut_bots_studiobridgejob WHERE id = NEW.job_id FOR SHARE;
  IF EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeclosure WHERE job_id = NEW.job_id) THEN
    RAISE EXCEPTION 'Studio job is permanently closed' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER studio_artifact_guard BEFORE INSERT OR UPDATE
ON ergonaut_bots_studiobridgeartifact FOR EACH ROW EXECUTE FUNCTION studio_artifact_guard();
"""

REVERSE = """
LOCK TABLE ergonaut_bots_studiobridgeclosure IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM ergonaut_bots_studiobridgeclosure) THEN
    RAISE EXCEPTION 'cannot remove an applied Studio closure fence';
  END IF;
END $$;
DROP TRIGGER studio_artifact_guard ON ergonaut_bots_studiobridgeartifact;
DROP FUNCTION studio_artifact_guard();
DROP TRIGGER studio_binding_guard ON ergonaut_bots_studiobridgequeuebinding;
DROP FUNCTION studio_binding_guard();
DROP TRIGGER studio_intent_guard ON ergonaut_bots_studiobridgeintent;
DROP FUNCTION studio_intent_guard();
DROP TRIGGER studio_job_guard ON ergonaut_bots_studiobridgejob;
DROP FUNCTION studio_job_guard();
DROP TRIGGER studio_closure_guard ON ergonaut_bots_studiobridgeclosure;
DROP FUNCTION studio_closure_guard();
"""


class Migration(migrations.Migration):
    dependencies = [("ergonaut_bots", "0015_studio_bridge_intent_spec")]
    operations = [
        migrations.AlterField(
            model_name="studiobridgejob",
            name="status",
            field=models.CharField(
                choices=[
                    ("enqueued", "Enqueued"),
                    ("authorized_free", "Authorized Free"),
                    ("in_progress", "In Progress"),
                    ("completed", "Completed"),
                    ("partial", "Partial"),
                    ("failed", "Failed"),
                    ("paused", "Paused"),
                    ("revoked", "Revoked"),
                    ("uncertain", "Uncertain"),
                    ("admitted", "Admitted"),
                    ("awaiting_approval", "Awaiting Approval"),
                    ("refused", "Refused"),
                    ("closed_no_work", "Closed with no queue work recorded"),
                ],
                db_index=True,
                default="enqueued",
                max_length=32,
            ),
        ),
        migrations.AddField(
            model_name="studiobridgejob",
            name="successor_of",
            field=models.OneToOneField(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="successor",
                to="ergonaut_bots.studiobridgejob",
            ),
        ),
        migrations.CreateModel(
            name="StudioBridgeClosure",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("criterion", models.CharField(max_length=80)),
                ("evidence", models.JSONField()),
                ("evidence_sha256", models.CharField(max_length=64)),
                ("authorization_ref", models.CharField(max_length=255)),
                ("operator", models.CharField(max_length=255)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "job",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="closure",
                        to="ergonaut_bots.studiobridgejob",
                    ),
                ),
            ],
        ),
        migrations.RunSQL(FORWARD, REVERSE),
    ]
