LOCK TABLE public.scheduled_deliveries, public.scheduled_delivery_attempts IN SHARE ROW EXCLUSIVE MODE;

ALTER TABLE public.user_reminders ADD COLUMN IF NOT EXISTS delivery_attempted boolean NOT NULL DEFAULT false;

UPDATE public.user_reminders r SET delivery_attempted = true
WHERE NOT r.delivery_attempted AND EXISTS (
    SELECT 1 FROM public.scheduled_deliveries d
    WHERE d.kind = 'reminder' AND d.source_id = r.id AND d.user_id = r.user_id
      AND (d.state IN ('sent', 'unknown_delivery') OR EXISTS (
          SELECT 1 FROM public.scheduled_delivery_attempts a WHERE a.delivery_id = d.delivery_id)));

CREATE OR REPLACE FUNCTION public.reminder_attempt_admission()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE source record;
BEGIN
    SELECT d.source_id, d.user_id INTO source FROM public.scheduled_deliveries d
    WHERE d.delivery_id = NEW.delivery_id AND d.kind = 'reminder';
    IF NOT FOUND THEN RETURN NEW; END IF;
    IF TG_WHEN = 'BEFORE' THEN
        PERFORM r.id FROM public.user_reminders r
        WHERE r.id = source.source_id AND r.user_id = source.user_id AND NOT r.is_delivered FOR NO KEY UPDATE;
        IF NOT FOUND THEN RETURN NULL; END IF;
    ELSE
        UPDATE public.user_reminders SET delivery_attempted = true
        WHERE id = source.source_id AND user_id = source.user_id AND NOT delivery_attempted;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS reminder_fence_attempt ON public.scheduled_delivery_attempts;
CREATE TRIGGER reminder_fence_attempt BEFORE INSERT ON public.scheduled_delivery_attempts
    FOR EACH ROW EXECUTE FUNCTION public.reminder_attempt_admission();
DROP TRIGGER IF EXISTS reminder_mark_attempt ON public.scheduled_delivery_attempts;
CREATE TRIGGER reminder_mark_attempt AFTER INSERT ON public.scheduled_delivery_attempts
    FOR EACH ROW EXECUTE FUNCTION public.reminder_attempt_admission();

CREATE OR REPLACE FUNCTION public.reminder_mark_possible_delivery()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
BEGIN
    UPDATE public.user_reminders SET delivery_attempted = true
    WHERE id = NEW.source_id AND user_id = NEW.user_id AND NOT delivery_attempted;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS reminder_mark_possible_delivery ON public.scheduled_deliveries;
CREATE TRIGGER reminder_mark_possible_delivery AFTER INSERT OR UPDATE OF state ON public.scheduled_deliveries
    FOR EACH ROW WHEN (NEW.kind = 'reminder' AND NEW.state IN ('sent', 'unknown_delivery'))
    EXECUTE FUNCTION public.reminder_mark_possible_delivery();
