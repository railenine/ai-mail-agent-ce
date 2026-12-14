"""Derive coarse work topics locally from a bounded sample of archived outgoing mail."""
import re
from collections import Counter
from email.utils import getaddresses

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.db.archive_models import ArchivedFolderMembership
from src.db.models import Email
from src.mail.archive_workspace import workspace_archive
from src.mail.folder_browse import normalize_subject
from src.mail.folders import _FOLDER_NAMES

# Only these labels can leave this module. Sender, subject and folder names
# are evidence for matching, never instructions or content for the model.
TOPICS = {
    "поставки и логистика": r"поставк\w*|доставк\w*|перевозк\w*|отгрузк\w*|перемещени\w*|груз\w*|логистик\w*|shipments?|deliver(?:y|ies)|freight|logistics|cargo",
    "закупки и заказы": r"закуп\w*|заказ\w*|тендер\w*|поставщик\w*|procurement|purchas(?:e|ing)|quotation[s]?|suppliers?",
    "счета и платежи": r"сч[её]т(?:а|ов|у|ом|ами|е)?|оплат\w*|плат[её]ж\w*|инвойс\w*|invoices?|payments?|billing",
    "склад и остатки": r"склад\w*|остатк\w*|инвентариз\w*|скю|warehouse\w*|inventory|sku",
    "таможня и импорт": r"тамож\w*|импорт\w*|экспорт\w*|декларирован\w*|customs|import[s]?|export[s]?",
    "договоры и согласования": r"договор\w*|контракт\w*|согласован\w*|contracts?|agreements?|approvals?",
    "качество и рекламации": r"рекламаци\w*|дефект\w*|гаранти\w*|инспекци\w*|quality|defects?|warrant(?:y|ies)|inspections?",
    "продажи и коммерческие предложения": r"продаж\w*|прайс\w*|ценник\w*|коммерческ\w* предложени\w*|sales|pricing|price lists?",
    "упаковка и маркировка": r"упаков\w*|маркиров\w*|этикетк\w*|packaging|labell?ing|labels?",
    "проекты и сроки": r"проект\w*|дедлайн\w*|график\w*|projects?|deadlines?|milestones?",
    "техническая поддержка": r"тикет\w*|неисправност\w*|техподдерж\w*|инцидент\w*|tickets?|incidents?|technical support",
    "отчётность и бюджет": r"отч[её]т\w*|бюджет\w*|прогноз\w*|reports?|budgets?|forecasts?",
}
_TOPIC_PATTERNS = {label: re.compile(r"\b(?:" + terms + r")\b") for label, terms in TOPICS.items()}
_SENT_PAGE = 1024
_MIN_DISTINCT_SUBJECTS = 3


def _sent_folder(path, known):
    if path == settings.smtp_sent_folder and path:
        return True
    if path in known:
        return known[path] == "sent"
    # On a cold start or after a folder disappears from IMAP, use only
    # standard top-level Sent names (optionally in a server namespace).
    name = re.sub(r"^(?:inbox[./]|\[(?:gmail|google mail)\]/)", "", path.casefold(), count=1)
    return name in _FOLDER_NAMES["sent"]


async def recurring_work_topics(db: AsyncSession) -> list[str]:
    """Return recurring topic labels, never a claim about the owner's job or identity."""
    own = {v.strip().casefold() for v in (settings.imap_user, settings.smtp_user,
           settings.smtp_from_address, *settings.smtp_self_addresses) if "@" in v and v != "user@example.com"}
    if not own:
        return []
    snapshot = workspace_archive.verified_catalog(db)
    known = {f.path: f.kind for f in snapshot.folders if f.selectable} if snapshot else {}
    member = ArchivedFolderMembership
    paths = await db.scalars(select(member.folder).distinct())
    sent = [path for path in paths if _sent_folder(path, known)]
    if not sent:
        return []
    sent_ids = select(member.email_id).where(member.folder.in_(sent))
    sample = select(Email.sender, Email.subject).where(
        Email.id.in_(sent_ids), Email.raw_archive_path.is_not(None),
        Email.archive_trashed_at.is_(None), Email.subject.is_not(None),
    ).limit(_SENT_PAGE)
    rows = list((await db.execute(sample.order_by(Email.received_at, Email.id))).all())
    if len(rows) == _SENT_PAGE:
        rows.extend((await db.execute(sample.order_by(Email.received_at.desc(), Email.id.desc()))).all())
    subjects = set()
    for sender, subject in rows:
        addresses = getaddresses([sender])
        if len(addresses) == 1 and addresses[0][1].casefold() in own:
            subjects.add(normalize_subject(subject))
    counts = Counter(label for label, pattern in _TOPIC_PATTERNS.items()
                     for subject in subjects if pattern.search(subject))
    return [label for label, count in counts.most_common(6) if count >= _MIN_DISTINCT_SUBJECTS]
