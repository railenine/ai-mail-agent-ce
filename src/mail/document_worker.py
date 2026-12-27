"""Short-lived, bounded parser. Only a format selector and stdin cross the process boundary."""
import base64
import io
import json
from pathlib import Path
import sys
import warnings


def picture(extension, data):
    from PIL import Image, ImageOps

    formats = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
    Image.MAX_IMAGE_PIXELS = 16_000_000
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data), formats=[formats[extension]]) as image:
            if image.width * image.height > Image.MAX_IMAGE_PIXELS or getattr(image, "is_animated", False):
                raise ValueError
            image.thumbnail((1800, 1800))
            frame = ImageOps.exif_transpose(image).convert("RGBA")
            # Do not forward metadata, transparent pixels, embedded profiles or original bytes.
            clean = Image.new("RGB", frame.size, "white")
            clean.paste(frame, mask=frame.getchannel("A"))
            output = io.BytesIO()
            clean.save(output, "JPEG", quality=89)
            return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def main():
    if sys.platform == "linux":
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (384 << 20, 384 << 20))
        resource.setrlimit(resource.RLIMIT_CPU, (8, 9))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from src.mail.document_text import extract, MAX_BYTES, MAX_TEXT

    extension = sys.argv[1]
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    if not data or len(data) > MAX_BYTES:
        raise ValueError
    if extension in (".png", ".jpg", ".jpeg", ".webp"):
        result = dict(text="", partial=False, image=picture(extension, data))
    else:
        locations = []
        text, partial = extract("document" + extension, data, locations=locations)
        if not text.strip() or len(text) > MAX_TEXT:
            raise ValueError
        result = dict(text=text, partial=partial, image=None, locations=locations)
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)
