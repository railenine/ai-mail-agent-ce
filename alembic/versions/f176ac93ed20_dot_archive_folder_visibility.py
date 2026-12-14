"""Keep the optional DOT reader view consistent with archive folder and trash state."""

from alembic import op


revision = "f176ac93ed20"
down_revision = "d8bf4792e3a1"
branch_labels = None
depends_on = None


def replace_existing_view(memberships, visible):
    if op.get_context().dialect.name != "postgresql":
        return
    # Fresh installations provision the optional view and reader role separately.
    # Both database objects receive the same marker from the DOT release manager.
    op.execute(f"""
        DO $migration$
        DECLARE
            view_marker text;
            role_marker text;
        BEGIN
            IF to_regclass('public.dot_archive_messages') IS NOT NULL THEN
                SELECT obj_description(c.oid, 'pg_class') INTO view_marker
                    FROM pg_class c WHERE c.oid = to_regclass('public.dot_archive_messages')
                    AND c.relkind = 'v';
                SELECT shobj_description(r.oid, 'pg_authid') INTO role_marker
                    FROM pg_roles r WHERE r.rolname = 'dot_archive_reader';
                IF view_marker IS NULL OR view_marker !~ '^dot-archive/[0-9a-f]{{32}}$'
                        OR role_marker IS DISTINCT FROM view_marker THEN
                    RAISE EXCEPTION 'Cannot replace unmanaged DOT archive view';
                END IF;
                CREATE OR REPLACE VIEW public.dot_archive_messages WITH (security_barrier = true) AS
                SELECT e.id, e.message_id, e.subject, e.sender, e.received_at, e.imap_identifiers,
                       e.body_text, e.body_html,
                       COALESCE((
                           SELECT json_agg(DISTINCT mb.folder ORDER BY mb.folder)
                           FROM public.{memberships} AS mb WHERE mb.email_id = e.id
                       ), '[]'::json) AS folders
                FROM public.emails AS e
                WHERE {visible};
            END IF;
        END
        $migration$;
    """)


def upgrade():
    replace_existing_view("archived_folder_memberships", "e.raw_archive_path IS NOT NULL AND e.archive_trashed_at IS NULL")


def downgrade():
    replace_existing_view("email_mailboxes", "e.raw_archive_path IS NOT NULL")
