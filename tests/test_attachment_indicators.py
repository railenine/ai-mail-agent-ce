from email.message import EmailMessage
from types import SimpleNamespace

from src.mail.archive import save_attachment_index
from src.mail.attachment_indicators import has_attachments, live_members
from src.mail.imap_sections import attachment_structure_uids


def test_live_members_keep_the_server_copy_and_drop_detached_archive_only_items():
    detached = SimpleNamespace(folder="INBOX", uid=None)
    active = SimpleNamespace(folder="Filed", uid=17)
    index = SimpleNamespace(locations={1: [detached, active], 2: [detached]})
    assert list(live_members(index, "INBOX", [1, 2])) == [active]


def test_attachment_metadata_distinguishes_inline_images_and_attached_photos(tmp_path):
    message = EmailMessage()
    message.set_content("See the attached photo.")
    message.add_attachment(b"image", maintype="image", subtype="png", filename="logo.png", disposition="inline")
    message.add_attachment(b"image", maintype="image", subtype="png", filename="logo.png", disposition="inline",
                           cid="<logo>")
    message.add_attachment(b"image", maintype="image", subtype="png", filename="photo.png", cid="<photo>")
    metadata = save_attachment_index(message, message.as_bytes(), tmp_path, 1)
    assert [m["is_attachment"] for m in metadata] == [False, False, True]
    assert not has_attachments(metadata[:2])
    assert has_attachments(metadata)
    assert not has_attachments([{"filename": "old.png", "content_type": "image/png", "download_part_id": None}])
    assert has_attachments([{"filename": "old.pdf", "content_type": "application/pdf"}])


def test_structure_batch_handles_literal_names_and_only_requested_uids():
    lines = [
        b'1 FETCH (UID 1 RFC822.SIZE 500 BODYSTRUCTURE ("IMAGE" "PNG" ("NAME" "logo.png") NIL NIL '
        b'"BASE64" 20 NIL ("INLINE" NIL)))',
        b'2 FETCH (BODYSTRUCTURE (("TEXT" "PLAIN" NIL NIL NIL "7BIT" 15 1)'
        b'("APPLICATION" "PDF" ("NAME" {8}',
        b'file.pdf',
        b') NIL NIL "BASE64" 20) "MIXED") UID 2 RFC822.SIZE 1000)',
        b'3 FETCH (UID 3 RFC822.SIZE 500 BODYSTRUCTURE ("IMAGE" "PNG" ("NAME" "logo.png") "<logo>" NIL '
        b'"BASE64" 20))',
        b'4 FETCH (UID 4 RFC822.SIZE 500 BODYSTRUCTURE NIL)',
        b'5 FETCH (UID 5 RFC822.SIZE 500 BODYSTRUCTURE ("IMAGE" "PNG" NIL "<photo>" NIL '
        b'"BASE64" 20 NIL ("ATTACHMENT" NIL)))',
    ]
    assert attachment_structure_uids(lines, {1, 2, 3, 4}) == {2}
    assert attachment_structure_uids(lines, {1, 2, 3, 4, 5}) == {2, 5}
