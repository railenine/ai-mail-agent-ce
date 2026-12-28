"""Main API router with all endpoints."""

from fastapi import APIRouter
from src.api import archive_sync, capabilities, devices, unread_from, community_updates, task_assistant
from src.api import file_library, file_explanation, mail_contacts, mail_projects, project_questions
from src.api import mail_context, mail_today, draft_review, mail_feedback
from src.api import archive_trash, filing_filters, folder_threading, mail_marks, mail_search, message_trash, physical_folders
from src.api import compose_attachments, compose_rewrite, compose_signature, recipient_suggestions, related_threads
from src.api import followup, flag_tasks, thread_files, mail_selection, personal, folder_read, mail_chat_jobs, mail_settings, smart_filing

from src.api import agent_folders, archive_assist, archive_move, compose, emails, tasks, threads, workspace, workspace_pdf, workspace_read

api_router = APIRouter(prefix="/api")

api_router.include_router(emails.router, prefix="/emails", tags=["emails"])
api_router.include_router(tasks.router, prefix="/tasks", tags=["tasks"])
api_router.include_router(threads.router, prefix="/threads", tags=["threads"])
api_router.include_router(capabilities.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(devices.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(archive_sync.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(compose.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(mail_settings.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(community_updates.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(compose_attachments.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(compose_rewrite.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(compose_signature.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(recipient_suggestions.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(workspace.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(folder_read.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(archive_trash.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(physical_folders.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(folder_threading.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(related_threads.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(filing_filters.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(smart_filing.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(archive_assist.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(mail_chat_jobs.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(mail_context.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(mail_today.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(draft_review.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(file_library.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(file_explanation.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(mail_contacts.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(mail_projects.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(project_questions.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(mail_feedback.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(archive_move.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(workspace_read.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(message_trash.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(mail_selection.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(unread_from.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(thread_files.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(followup.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(flag_tasks.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(task_assistant.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(personal.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(mail_marks.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(mail_search.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(workspace_pdf.router, prefix="/workspace", tags=["workspace"])
api_router.include_router(agent_folders.router, prefix="/workspace", tags=["workspace"])
