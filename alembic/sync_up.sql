CREATE TABLE public.archive_sync_state (
    slot integer PRIMARY KEY CHECK (slot = 1),
    instance varchar(32) NOT NULL,
    version bigint NOT NULL, floor bigint NOT NULL, rules bigint NOT NULL,
    pruned_at bigint NOT NULL
);
-- statement
CREATE TABLE public.archive_sync_dirty (
    email_id integer PRIMARY KEY, structural boolean NOT NULL
);
-- statement
CREATE TABLE public.archive_sync_log (
    email_id integer NOT NULL, since bigint NOT NULL, until_rev bigint,
    structure_rev bigint NOT NULL, recorded_at bigint NOT NULL, payload text,
    PRIMARY KEY (since, email_id)
);
-- statement
CREATE UNIQUE INDEX archive_sync_open ON public.archive_sync_log (email_id) WHERE until_rev IS NULL;
-- statement
CREATE INDEX archive_sync_expiry ON public.archive_sync_log (recorded_at, since);
-- statement
CREATE FUNCTION public.archive_sync_mark() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog AS $fn$
DECLARE old_key integer; new_key integer; structural_change boolean := TG_ARGV[0] = 'structure';
BEGIN
    IF TG_TABLE_NAME = 'emails' THEN
        IF NOT structural_change AND OLD.is_read IS NOT DISTINCT FROM NEW.is_read
            AND OLD.is_favorite IS NOT DISTINCT FROM NEW.is_favorite
            AND OLD.is_important IS NOT DISTINCT FROM NEW.is_important
            AND OLD.follow_up IS NOT DISTINCT FROM NEW.follow_up
            AND OLD.flag_version IS NOT DISTINCT FROM NEW.flag_version THEN
            RETURN NULL;
        END IF;
        IF TG_OP <> 'DELETE' THEN new_key := NEW.id; END IF;
        IF TG_OP <> 'INSERT' THEN old_key := OLD.id; END IF;
    ELSIF TG_TABLE_NAME = 'folder_thread_settings' THEN
        new_key := 0;
    ELSIF TG_TABLE_NAME = 'compose_drafts' THEN
        IF TG_OP <> 'DELETE' AND NEW.status = 'sent' THEN new_key := NEW.source_archive_id; END IF;
        IF TG_OP <> 'INSERT' AND OLD.status = 'sent' THEN old_key := OLD.source_archive_id; END IF;
    ELSE
        IF TG_OP <> 'DELETE' THEN new_key := NEW.email_id; END IF;
        IF TG_OP <> 'INSERT' THEN old_key := OLD.email_id; END IF;
    END IF;
    INSERT INTO public.archive_sync_dirty AS d (email_id, structural)
        SELECT DISTINCT k, structural_change FROM unnest(ARRAY[old_key, new_key]) AS ids(k)
        WHERE k IS NOT NULL ORDER BY k
        ON CONFLICT (email_id) DO UPDATE SET structural = d.structural OR excluded.structural;
    RETURN NULL;
END $fn$;
-- statement
CREATE TRIGGER archive_sync_structure AFTER INSERT OR DELETE OR UPDATE OF message_id, thread_id, subject, sender, recipients, body_text, body_html, received_at, attachments_metadata, archive_trashed_at, imap_identifiers, raw_archive_path ON public.emails
FOR EACH ROW EXECUTE FUNCTION public.archive_sync_mark('structure');
-- statement
CREATE TRIGGER archive_sync_mark AFTER UPDATE ON public.emails
FOR EACH ROW EXECUTE FUNCTION public.archive_sync_mark('mark');
-- statement
CREATE TRIGGER archive_sync_structure AFTER INSERT OR DELETE ON public.email_mailboxes
FOR EACH ROW EXECUTE FUNCTION public.archive_sync_mark('structure');
-- statement
CREATE TRIGGER archive_sync_moved AFTER UPDATE OF email_id, folder, uid, uid_validity ON public.email_mailboxes
FOR EACH ROW WHEN (OLD.email_id IS DISTINCT FROM NEW.email_id OR OLD.folder IS DISTINCT FROM NEW.folder OR OLD.uid IS DISTINCT FROM NEW.uid OR OLD.uid_validity IS DISTINCT FROM NEW.uid_validity)
EXECUTE FUNCTION public.archive_sync_mark('structure');
-- statement
CREATE TRIGGER archive_sync_mark AFTER UPDATE OF is_read ON public.email_mailboxes
FOR EACH ROW WHEN (OLD.is_read IS DISTINCT FROM NEW.is_read) EXECUTE FUNCTION public.archive_sync_mark('mark');
-- statement
CREATE TRIGGER archive_sync_structure AFTER INSERT OR DELETE ON public.archived_folder_memberships
FOR EACH ROW EXECUTE FUNCTION public.archive_sync_mark('structure');
-- statement
CREATE TRIGGER archive_sync_moved AFTER UPDATE OF email_id, folder ON public.archived_folder_memberships
FOR EACH ROW WHEN (OLD.email_id IS DISTINCT FROM NEW.email_id OR OLD.folder IS DISTINCT FROM NEW.folder)
EXECUTE FUNCTION public.archive_sync_mark('structure');
-- statement
CREATE TRIGGER archive_sync_mark AFTER UPDATE OF is_read, last_live_epoch ON public.archived_folder_memberships
FOR EACH ROW WHEN (OLD.is_read IS DISTINCT FROM NEW.is_read OR OLD.last_live_epoch IS DISTINCT FROM NEW.last_live_epoch) EXECUTE FUNCTION public.archive_sync_mark('mark');
-- statement
CREATE TRIGGER archive_sync_structure AFTER INSERT OR DELETE OR UPDATE OF email_id, subject, original_sha256, to_addresses, cc_addresses ON public.email_reader_headers
FOR EACH ROW EXECUTE FUNCTION public.archive_sync_mark('structure');
-- statement
CREATE TRIGGER archive_sync_structure AFTER INSERT OR DELETE OR UPDATE OF scope_key, path, mode, rules, revision ON public.folder_thread_settings
FOR EACH ROW EXECUTE FUNCTION public.archive_sync_mark('structure');
-- statement
CREATE TRIGGER archive_sync_structure AFTER INSERT OR DELETE OR UPDATE OF source_archive_id, message_id, sent_folder, status ON public.compose_drafts
FOR EACH ROW EXECUTE FUNCTION public.archive_sync_mark('structure');
-- statement
INSERT INTO public.archive_sync_state VALUES (1, replace(gen_random_uuid()::text, '-', ''), 0, 0, 0, 0);
-- statement
INSERT INTO public.archive_sync_dirty SELECT id, true FROM public.emails;
