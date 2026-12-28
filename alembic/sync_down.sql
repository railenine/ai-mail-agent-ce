DROP TRIGGER archive_sync_structure ON public.emails;
-- statement
DROP TRIGGER archive_sync_mark ON public.emails;
-- statement
DROP TRIGGER archive_sync_moved ON public.email_mailboxes;
-- statement
DROP TRIGGER archive_sync_structure ON public.email_mailboxes;
-- statement
DROP TRIGGER archive_sync_mark ON public.email_mailboxes;
-- statement
DROP TRIGGER archive_sync_moved ON public.archived_folder_memberships;
-- statement
DROP TRIGGER archive_sync_structure ON public.archived_folder_memberships;
-- statement
DROP TRIGGER archive_sync_mark ON public.archived_folder_memberships;
-- statement
DROP TRIGGER archive_sync_structure ON public.email_reader_headers;
-- statement
DROP TRIGGER archive_sync_structure ON public.folder_thread_settings;
-- statement
DROP TRIGGER archive_sync_structure ON public.compose_drafts;
-- statement
DROP FUNCTION public.archive_sync_mark();
-- statement
DROP TABLE public.archive_sync_log;
-- statement
DROP TABLE public.archive_sync_dirty;
-- statement
DROP TABLE public.archive_sync_state;
