"""Read the text of a PDF or image with OCR.space (https://ocr.space/ocrapi)."""
from io import BytesIO

import httpx
from PIL import Image, ImageOps

from app.config import settings

FILE_TYPES = {"application/pdf": "PDF", "image/png": "PNG", "image/jpeg": "JPG", "image/gif": "GIF"}


class OCRError(Exception):
    pass


def shrink_image(data: bytes, max_bytes: int) -> bytes:
    """Re-save a photo as a smaller JPEG: OCR.space free keys reject files over about 1 MB."""
    try:
        img = ImageOps.exif_transpose(Image.open(BytesIO(data)))  # turn phone photos the right way up
    except Exception as exc:
        raise OCRError("The image could not be opened; upload a PDF, PNG or JPG") from exc
    if img.mode != "RGB":  # put transparent images on white, so dark text stays readable
        background = Image.new("RGB", img.size, "white")
        background.paste(img.convert("RGBA"), mask=img.convert("RGBA"))
        img = background
    for side in (2600, 2000, 1600, 1300, 1000):  # keep it as large as possible so handwriting stays legible
        img.thumbnail((side, side))
        out = BytesIO()
        img.save(out, "JPEG", quality=80)
        if out.tell() <= max_bytes:
            return out.getvalue()
    raise OCRError("The image is too large for OCR even after compression; upload a smaller scan")


def call_ocr_space(data: bytes, content_type: str, engine: int) -> str:
    """Send the file to OCR.space and return the text it read."""
    filetype = FILE_TYPES[content_type]   # e.g. "PDF"
    language = "auto" if engine >= 2 else "eng"
    try:
        response = httpx.post(
            settings.ocr_space_url, headers={"apikey": settings.ocr_space_api_key}, timeout=180,
            files={"file": (f"document.{filetype.lower()}", data, content_type)},
            data={"language": language, "OCREngine": str(engine), "filetype": filetype,
                  "detectOrientation": "true", "scale": "true", "isTable": "true"})
    except httpx.RequestError as exc:
        raise OCRError("Could not reach OCR.space") from exc
    if response.status_code in (401, 403):
        raise OCRError("OCR.space API key is invalid (check OCR_SPACE_API_KEY)")
    try:
        result = response.json()
    except ValueError:  # some errors (e.g. rate limit) come back as plain text
        raise OCRError(f"OCR.space error {response.status_code}: {response.text[:200]}") from None
    if not isinstance(result, dict):
        raise OCRError(f"OCR.space error: {str(result)[:200]}")
    # The text of all pages, with an empty line between pages
    page_texts = []
    for page in result.get("ParsedResults") or []:
        page_texts.append((page.get("ParsedText") or "").strip())
    text = "\n\n".join(page_texts).strip()

    # An error only matters when no text came back at all
    error = result.get("error")
    if not error and result.get("IsErroredOnProcessing"):
        error = result.get("ErrorMessage")
    if error and not text:
        if isinstance(error, list):
            message = "; ".join(str(e) for e in error)
        else:
            message = str(error)
        raise OCRError(f"OCR.space could not read the document: {message[:200]}")
    return text


def ocr(data: bytes, content_type: str) -> str:
    """Text of a PDF or image. Engine 3 reads handwriting best; if it fails, engine 2 is tried."""
    if not settings.ocr_space_api_key:
        raise OCRError("OCR is not configured: set OCR_SPACE_API_KEY in backend/.env")
    max_bytes = settings.ocr_space_max_kb * 1024
    if content_type == "application/pdf":
        if len(data) > max_bytes:
            raise OCRError(f"PDF is larger than {settings.ocr_space_max_kb} KB, the OCR.space limit for this key; "
                           "upload the pages as images or a smaller PDF")
    elif content_type not in FILE_TYPES or len(data) > max_bytes:
        # Unsupported image type (e.g. WEBP) or too big: convert to a smaller JPEG
        data = shrink_image(data, max_bytes)
        content_type = "image/jpeg"
    try:
        return call_ocr_space(data, content_type, settings.ocr_space_engine)
    except OCRError:
        if settings.ocr_space_engine == 2:
            raise
        return call_ocr_space(data, content_type, 2)
