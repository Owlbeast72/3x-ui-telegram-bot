import re
import subprocess
import tempfile
from io import BytesIO
from typing import Dict, Optional

from PIL import Image, ImageFilter, ImageOps

_AMOUNT_RE = re.compile(r"(?:(?:итог|сумма|к оплате|оплата|total)\D{0,10})((?:\d+[\s,.]?)+)\s*(?:₽|руб|rub)?", re.IGNORECASE)
_FALLBACK_AMOUNT_RE = re.compile(r"\b(\d{1,3}(?:[\s.,]\d{3})*(?:[\.,]\d{2})|\d+[\.,]\d{2}|\d{2,6})\s*(?:₽|руб|rub)\b", re.IGNORECASE)
_DATE_RE = re.compile(r"\b(\d{2}[./-]\d{2}[./-]\d{2,4}(?:\s+\d{2}:\d{2}(?::\d{2})?)?)\b")
_RECEIPT_RE = re.compile(r"(?:чек|квитанция|операция|rrn|arn|ref|reference|id)\D{0,10}([A-Z0-9-]{6,})", re.IGNORECASE)


class ReceiptScanError(RuntimeError):
    pass


class OCRUnavailableError(ReceiptScanError):
    pass


class OCRExecutionError(ReceiptScanError):
    pass


def _normalize_amount(raw_amount: str) -> str:
    amount = raw_amount.replace(" ", "").replace(",", ".")
    if amount.count(".") > 1:
        head, tail = amount.rsplit(".", 1)
        amount = head.replace(".", "") + "." + tail
    return amount


def _extract_receipt_fields(text: str) -> Dict[str, Optional[str]]:
    amount_match = _AMOUNT_RE.search(text) or _FALLBACK_AMOUNT_RE.search(text)
    date_match = _DATE_RE.search(text)
    receipt_match = _RECEIPT_RE.search(text)

    amount_text = _normalize_amount(amount_match.group(1)) if amount_match else None
    payment_date = date_match.group(1) if date_match else None
    receipt_number = receipt_match.group(1) if receipt_match else None

    return {
        "amount_text": amount_text,
        "payment_date_text": payment_date,
        "receipt_number": receipt_number,
    }


def _run_tesseract(processed: Image.Image) -> str:
    with tempfile.NamedTemporaryFile(suffix=".png") as image_file:
        processed.save(image_file.name, format="PNG")
        try:
            result = subprocess.run(
                ["tesseract", image_file.name, "stdout", "-l", "rus+eng", "--psm", "6"],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except FileNotFoundError as exc:
            raise OCRUnavailableError("tesseract binary is not installed") from exc
        except subprocess.TimeoutExpired as exc:
            raise OCRExecutionError("tesseract timed out") from exc

    if result.returncode != 0:
        raise OCRExecutionError(result.stderr.strip() or "tesseract exited with non-zero code")
    return result.stdout


def scan_receipt_image(image_bytes: bytes, caption: str | None = None) -> Dict[str, Optional[str]]:
    image = Image.open(BytesIO(image_bytes))
    image = ImageOps.exif_transpose(image)
    grayscale = ImageOps.grayscale(image)
    processed = ImageOps.autocontrast(grayscale).filter(ImageFilter.SHARPEN)

    scanned_text = _run_tesseract(processed)
    scanned_text = ((caption or "") + "\n" + scanned_text.strip()).strip()
    extracted = _extract_receipt_fields(scanned_text)

    scanner_status = "scanned" if scanned_text.strip() else "empty"
    if not extracted["amount_text"] and not extracted["payment_date_text"] and not extracted["receipt_number"]:
        scanner_status = "needs_review"

    return {
        "scanned_text": scanned_text[:4000] or None,
        "scanner_status": scanner_status,
        **extracted,
    }
