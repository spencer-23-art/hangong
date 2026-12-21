import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape as xml_escape

from PIL import Image as PILImage
from PIL import ImageOps
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as pdf_canvas
from reportlab.platypus import (
    Image as RLImage,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from app.exam_bank import exam_detail_from_row

PASSING_SCORE = 90

_PRIMARY_THEME = colors.HexColor("#1e3a8a")
_LIGHT_BG = colors.HexColor("#eef2ff")
_LIGHT_ALT = colors.HexColor("#f8fafc")
_BORDER_GRAY = colors.HexColor("#cbd5e1")
_TEXT_DARK = colors.HexColor("#1e293b")
_TEXT_MUTED = colors.HexColor("#64748b")
_PASS_GREEN = colors.HexColor("#15803d")
_FAIL_RED = colors.HexColor("#dc2626")
_WARN_AMBER = colors.HexColor("#b45309")

_REGISTERED_FONT_NAME = None


def _beijing_now_str() -> str:
    return (datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)).strftime("%Y-%m-%d %H:%M")


def _register_chinese_font() -> str:
    """Register a usable Chinese font once and map bold family to prevent missing-glyph boxes."""
    global _REGISTERED_FONT_NAME
    if _REGISTERED_FONT_NAME:
        return _REGISTERED_FONT_NAME

    candidates = [
        ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
        ("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc", 0),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", 0),
        ("C:/Windows/Fonts/msyh.ttc", 0),
        ("C:/Windows/Fonts/simsun.ttc", 0),
        ("C:/Windows/Fonts/simhei.ttf", None),
    ]

    for font_path, subfont_idx in candidates:
        if not os.path.isfile(font_path):
            continue
        try:
            font_name = "ArchiveCN"
            if subfont_idx is not None:
                pdfmetrics.registerFont(TTFont(font_name, font_path, subfontIndex=subfont_idx))
            else:
                pdfmetrics.registerFont(TTFont(font_name, font_path))
            bold_name = font_name
            if font_path.endswith("msyh.ttc") and os.path.isfile("C:/Windows/Fonts/msyhbd.ttc"):
                try:
                    pdfmetrics.registerFont(TTFont("ArchiveCNBold", "C:/Windows/Fonts/msyhbd.ttc", subfontIndex=0))
                    bold_name = "ArchiveCNBold"
                except Exception:
                    bold_name = font_name
            elif font_path.endswith("simsun.ttc") and os.path.isfile("C:/Windows/Fonts/simhei.ttf"):
                try:
                    pdfmetrics.registerFont(TTFont("ArchiveCNBold", "C:/Windows/Fonts/simhei.ttf"))
                    bold_name = "ArchiveCNBold"
                except Exception:
                    bold_name = font_name
            pdfmetrics.registerFontFamily(
                font_name,
                normal=font_name,
                bold=bold_name,
                italic=font_name,
                boldItalic=bold_name,
            )
            _REGISTERED_FONT_NAME = font_name
            return font_name
        except Exception:
            continue

    fallback = "STSong-Light"
    pdfmetrics.registerFont(UnicodeCIDFont(fallback))
    pdfmetrics.registerFontFamily(
        fallback,
        normal=fallback,
        bold=fallback,
        italic=fallback,
        boldItalic=fallback,
    )
    _REGISTERED_FONT_NAME = fallback
    return fallback


def _existing_path(raw_path: str | None) -> str | None:
    if not raw_path:
        return None
    normalized = str(raw_path).replace("\\", "/").strip()
    if normalized.startswith("/"):
        normalized = normalized.lstrip("/")
    if not normalized:
        return None
    return normalized if os.path.isfile(normalized) else None


def _parse_json_dict(raw) -> dict:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _parse_json_list(raw) -> list:
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()[:19].replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _parse_duration_seconds(duration: str | None) -> int:
    if not duration:
        return 0
    text = str(duration)
    hours = re.search(r"(\d+)\s*(?:小时|时)", text)
    minutes = re.search(r"(\d+)\s*分", text)
    seconds = re.search(r"(\d+)\s*秒", text)
    total = 0
    if hours:
        total += int(hours.group(1)) * 3600
    if minutes:
        total += int(minutes.group(1)) * 60
    if seconds:
        total += int(seconds.group(1))
    return total


def _format_exam_time_range(exam_row: dict | None) -> str:
    if not exam_row:
        return "—"
    end_dt = _parse_dt(exam_row.get("created_at"))
    start_dt = _parse_dt(exam_row.get("started_at"))
    if start_dt and end_dt:
        return f"{start_dt.strftime('%H:%M')} — {end_dt.strftime('%H:%M')}"
    if end_dt:
        secs = _parse_duration_seconds(exam_row.get("duration"))
        start_dt = end_dt - timedelta(seconds=secs)
        return f"{start_dt.strftime('%H:%M')} — {end_dt.strftime('%H:%M')}"
    return str(exam_row.get("created_at") or "—")[:16]


def _row_to_dict(row) -> dict:
    return dict(row) if row is not None else {}


def _public_upload_url(fs_path: str | None) -> str:
    if not fs_path:
        return ""
    norm = str(fs_path).replace("\\", "/").strip()
    if not norm:
        return ""
    return norm if norm.startswith("/") else f"/{norm}"


def _build_welding_exam_summary(cursor, record: dict) -> dict:
    record_id = int(record["id"])
    cursor.execute(
        "SELECT * FROM welding_skill_exams WHERE record_id = ? ORDER BY id DESC",
        (record_id,),
    )
    rows = [_row_to_dict(r) for r in cursor.fetchall()]
    attempt_count = len(rows)
    latest = rows[0] if rows else None

    cert_fs = _existing_path(record.get("certificate_path"))
    if not latest:
        return {
            "has_exam": False,
            "attempt_count": 0,
            "result": "",
            "result_text": "未考核",
            "ndt_required": False,
            "ndt_status": "",
            "ndt_status_text": "—",
            "ndt_attempt_count": 0,
            "overall_status": "未考核",
            "is_terminated": False,
            "defect_issues": "",
            "cancel_reason": "",
            "created_at": "",
            "photo_urls": [],
            "photo_fs_paths": [],
            "ndt_photo_urls": [],
            "ndt_photo_fs_paths": [],
            "certificate_url": _public_upload_url(cert_fs),
            "certificate_fs_path": cert_fs,
            "certificate_issuer": record.get("certificate_issuer") or "",
            "certificate_issued_at": record.get("certificate_issued_at") or "",
        }

    result = str(latest.get("result") or "").strip().lower()
    ndt_required = bool(int(latest.get("ndt_required") or 0))
    ndt_status = str(latest.get("ndt_status") or "").strip().lower()
    is_terminated = bool(int(latest.get("is_terminated") or 0))

    if result == "qualified":
        result_text = "外观合格"
    elif result == "unqualified":
        result_text = "外观不合格"
    else:
        result_text = "待录入"

    if ndt_status == "qualified":
        ndt_status_text = "探伤合格"
    elif ndt_status == "unqualified":
        ndt_status_text = "探伤不合格"
    elif ndt_required:
        ndt_status_text = "待探伤"
    else:
        ndt_status_text = "无需探伤"

    if result == "unqualified":
        overall_status = "不合格（已终止）" if is_terminated else "外观不合格（待补考）"
    elif result == "qualified" and ndt_status == "unqualified":
        overall_status = "探伤不合格（已终止）" if is_terminated else "探伤不合格（待补考）"
    elif result == "qualified" and ndt_status == "qualified":
        overall_status = "外观合格 · 探伤合格"
    elif result == "qualified" and ndt_required:
        overall_status = "外观合格（待探伤）"
    elif result == "qualified":
        overall_status = "外观合格"
    else:
        overall_status = "待考核"

    photo_fs = []
    for p in _parse_json_list(latest.get("photo_paths")):
        ex = _existing_path(p)
        if ex:
            photo_fs.append(ex)
    ndt_photo_fs = []
    for p in _parse_json_list(latest.get("ndt_photo_paths")):
        ex = _existing_path(p)
        if ex:
            ndt_photo_fs.append(ex)

    return {
        "has_exam": True,
        "attempt_count": attempt_count,
        "result": result,
        "result_text": result_text,
        "ndt_required": ndt_required,
        "ndt_status": ndt_status,
        "ndt_status_text": ndt_status_text,
        "ndt_attempt_count": int(latest.get("ndt_attempt_count") or 0),
        "overall_status": overall_status,
        "is_terminated": is_terminated,
        "defect_issues": (latest.get("defect_issues") or "").strip(),
        "cancel_reason": (latest.get("cancel_reason") or "").strip(),
        "created_at": str(latest.get("created_at") or "")[:16],
        "photo_urls": [_public_upload_url(p) for p in photo_fs],
        "photo_fs_paths": photo_fs,
        "ndt_photo_urls": [_public_upload_url(p) for p in ndt_photo_fs],
        "ndt_photo_fs_paths": ndt_photo_fs,
        "certificate_url": _public_upload_url(cert_fs),
        "certificate_fs_path": cert_fs,
        "certificate_issuer": record.get("certificate_issuer") or "",
        "certificate_issued_at": record.get("certificate_issued_at") or "",
    }


def build_employee_archive_data(
    cursor, record_id: int, exam_record_id: int | None = None, upload_dir: str = "uploads"
) -> dict | None:
    """Assemble welder basic info, theoretical exam, signature, practical/NDT status, and answers."""
    cursor.execute(
        """
        SELECT r.*, COALESCE(NULLIF(r.company, ''), u.company, '') AS training_company,
               u.real_name AS recorder_name
        FROM records r
        LEFT JOIN users u ON r.user_id = u.id
        WHERE r.id = ?
        """,
        (record_id,),
    )
    record_row = cursor.fetchone()
    if not record_row:
        return None
    record = _row_to_dict(record_row)

    id_card = str(record.get("id_card") or "").strip()
    id_last6 = id_card[-6:] if len(id_card) >= 6 else ""
    name = str(record.get("name") or "").strip()
    company = str(record.get("training_company") or "").strip()

    matched_exams = []
    if name:
        cursor.execute(
            """
            SELECT * FROM exam_records e
            WHERE e.name = ?
              AND (
                (NULLIF(TRIM(e.id_last6), '') IS NOT NULL AND NULLIF(TRIM(e.id_last6), '') = ?)
                OR (NULLIF(TRIM(e.id_last6), '') IS NULL AND e.company = ?)
              )
            ORDER BY e.created_at DESC, e.id DESC
            """,
            (name, id_last6, company),
        )
        matched_exams = [_row_to_dict(row) for row in cursor.fetchall()]

    selected_exam = None
    if exam_record_id is not None:
        for item in matched_exams:
            if int(item["id"]) == int(exam_record_id):
                selected_exam = item
                break
    if selected_exam is None and matched_exams:
        signed_passed = [
            e for e in matched_exams
            if int(e.get("score") or 0) >= PASSING_SCORE and str(e.get("signature_path") or "").strip()
        ]
        passed_only = [e for e in matched_exams if int(e.get("score") or 0) >= PASSING_SCORE]
        if signed_passed:
            selected_exam = signed_passed[0]
        elif passed_only:
            selected_exam = passed_only[0]
        else:
            selected_exam = matched_exams[0]

    details = []
    if selected_exam:
        cursor.execute(
            "SELECT * FROM exam_details WHERE exam_record_id = ? ORDER BY id ASC",
            (selected_exam["id"],),
        )
        details = [exam_detail_from_row(d) for d in cursor.fetchall()]

    site_photos = _parse_json_dict(record.get("site_photo_paths"))
    welder_cert_fs = []
    for p in (site_photos.get("1") or [])[:2]:
        ex = _existing_path(p)
        if ex:
            welder_cert_fs.append(ex)
    special_cert_fs = []
    for p in (site_photos.get("2") or [])[:2]:
        ex = _existing_path(p)
        if ex:
            special_cert_fs.append(ex)

    photo_fs = _existing_path(record.get("photo_path"))
    idcard_fs = _existing_path(os.path.join(upload_dir, "idcards", f"{id_card}.png")) if id_card else None
    signature_fs = _existing_path(selected_exam.get("signature_path")) if selected_exam else None

    welding_exam = _build_welding_exam_summary(cursor, record)
    archive_no = f"HG-{int(record['id']):05d}"

    if not selected_exam:
        archive_status = "未完成"
        conclusion = "结论：尚未参加焊工理论在线考核。"
        exam_info = None
    else:
        score = int(selected_exam.get("score") or 0)
        is_passed = score >= PASSING_SCORE
        is_signed = bool(str(selected_exam.get("signature_path") or "").strip()) and signature_fs is not None
        exam_status = "合格" if is_passed else "不合格"
        sign_status = "已签字" if is_signed else "未签字"
        if is_passed and is_signed:
            archive_status = "已完成"
            conclusion = "结论：本次理论考试已合格并经本人签字确认，理论考核已完成。"
        elif is_passed:
            archive_status = "待签字"
            conclusion = "结论：本次理论考试已合格，尚未完成本人签字确认。"
        else:
            archive_status = "未完成"
            conclusion = f"结论：最近一次理论考试未合格（及格线 {PASSING_SCORE} 分），尚未完成。"

        exam_info = {
            "id": selected_exam["id"],
            "exam_type": selected_exam.get("exam_type") or "—",
            "score": score,
            "answered_count": int(selected_exam.get("answered_count") or 0),
            "correct_count": int(selected_exam.get("correct_count") or 0),
            "total_count": len(details) if details else int(selected_exam.get("answered_count") or 0),
            "duration": selected_exam.get("duration") or "—",
            "started_at": selected_exam.get("started_at") or "",
            "created_at": selected_exam.get("created_at") or "",
            "time_range": _format_exam_time_range(selected_exam),
            "exam_status": exam_status,
            "is_passed": is_passed,
            "sign_status": sign_status,
            "is_signed": is_signed,
            "signed_at": selected_exam.get("signed_at") or "",
            "signature_url": _public_upload_url(signature_fs) if is_signed else "",
            "archive_status": archive_status,
            "details": details,
        }

    exam_history = []
    for e in matched_exams:
        e_score = int(e.get("score") or 0)
        e_signed = bool(str(e.get("signature_path") or "").strip()) and _existing_path(e.get("signature_path")) is not None
        exam_history.append(
            {
                "id": e["id"],
                "exam_type": e.get("exam_type") or "",
                "score": e_score,
                "duration": e.get("duration") or "",
                "created_at": e.get("created_at") or "",
                "signed_at": e.get("signed_at") or "",
                "is_passed": e_score >= PASSING_SCORE,
                "is_signed": e_signed,
            }
        )

    return {
        "archive_no": archive_no,
        "record_id": int(record["id"]),
        "basic": {
            "name": name or "—",
            "gender": record.get("gender") or "—",
            "age": str(record.get("age")) if record.get("age") is not None else "—",
            "nation": record.get("nation") or "—",
            "id_card": id_card or "—",
            "company": company or "—",
            "team": record.get("team") or "—",
            "education": record.get("education") or "—",
            "job": record.get("job") or "—",
            "region_auth": record.get("region_auth") or "—",
            "phone": record.get("phone") or "—",
            "address": record.get("address") or "—",
            "exam_project": record.get("exam_project") or "—",
            "certificate_work_item": record.get("certificate_work_item") or "—",
            "certificate_expiry": record.get("certificate_expiry") or "—",
            "welder_code": record.get("welder_code") or "—",
            "exit_date": (record.get("exit_date") or "").strip() or "—",
            "created_at": str(record.get("created_at") or "—")[:16],
            "recorder_name": record.get("recorder_name") or "系统管理员",
            "remark": (record.get("remark") or "").strip() or "—",
        },
        "media": {
            "photo_url": _public_upload_url(photo_fs),
            "idcard_url": _public_upload_url(idcard_fs),
            "welder_cert_urls": [_public_upload_url(p) for p in welder_cert_fs],
            "special_cert_urls": [_public_upload_url(p) for p in special_cert_fs],
            "photo_fs_path": photo_fs,
            "idcard_fs_path": idcard_fs,
            "welder_cert_fs_paths": welder_cert_fs,
            "special_cert_fs_paths": special_cert_fs,
            "signature_fs_path": signature_fs,
        },
        "exam": exam_info,
        "exam_history": exam_history,
        "exam_attempt_count": len(matched_exams),
        "welding_exam": welding_exam,
        "archive_status": archive_status,
        "conclusion": conclusion,
        "generated_at": _beijing_now_str(),
    }


def archive_to_public_dict(archive: dict) -> dict:
    """Return a JSON-safe copy of the archive dict without server filesystem paths."""
    result = dict(archive)
    media = dict(result.get("media") or {})
    for k in ("photo_fs_path", "idcard_fs_path", "welder_cert_fs_paths", "special_cert_fs_paths", "signature_fs_path"):
        media.pop(k, None)
    result["media"] = media

    welding_exam = dict(result.get("welding_exam") or {})
    for k in ("photo_fs_paths", "ndt_photo_fs_paths", "certificate_fs_path"):
        welding_exam.pop(k, None)
    result["welding_exam"] = welding_exam
    return result


class _NumberedCanvas(pdf_canvas.Canvas):
    """Canvas drawing consistent header (page 2+) and '第 X 页 / 共 Y 页' footer."""

    def __init__(self, *args, archive_no: str = "", font_name: str = "ArchiveCN", **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []
        self._archive_no = archive_no
        self._font_name = font_name

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_chrome(total_pages)
            super().showPage()
        super().save()

    def _draw_chrome(self, total_pages: int):
        page_num = self._pageNumber
        width, height = A4
        margin_x = 15 * mm

        self.saveState()
        self.setFont(self._font_name, 8.5)
        self.setFillColor(_TEXT_MUTED)
        self.setStrokeColor(_BORDER_GRAY)
        self.setLineWidth(0.5)

        if page_num > 1:
            header_y = height - 11.5 * mm
            self.drawString(margin_x, header_y + 1.5 * mm, "焊工考核电子档案")
            self.drawRightString(width - margin_x, header_y + 1.5 * mm, self._archive_no)
            self.line(margin_x, header_y, width - margin_x, header_y)

        footer_y = 12 * mm
        self.line(margin_x, footer_y + 3.5 * mm, width - margin_x, footer_y + 3.5 * mm)
        self.drawString(margin_x, footer_y, "焊工考核管理系统 · 焊工考核电子档案")
        self.drawRightString(width - margin_x, footer_y, f"第 {page_num} 页 / 共 {total_pages} 页")
        self.restoreState()


def _load_rl_image(
    fs_path: str | None,
    max_w: float,
    max_h: float,
    flatten_white: bool = True,
    as_png: bool = False,
):
    """Load an image into a proportional ReportLab Image, embedding baseline RGB JPEGs directly."""
    if not fs_path or not os.path.isfile(fs_path):
        return None
    try:
        with PILImage.open(fs_path) as im:
            orig_w, orig_h = im.size
            if orig_w <= 0 or orig_h <= 0:
                return None

            orientation = im.getexif().get(274, 1)
            is_progressive = bool(im.info.get("progressive"))
            if (
                not as_png
                and im.format == "JPEG"
                and im.mode == "RGB"
                and orientation in (None, 1)
                and not is_progressive
            ):
                ratio = min(max_w / float(orig_w), max_h / float(orig_h))
                draw_w = max(1.0, orig_w * ratio)
                draw_h = max(1.0, orig_h * ratio)
                with open(fs_path, "rb") as f:
                    buf = io.BytesIO(f.read())
                return RLImage(buf, width=draw_w, height=draw_h)

            im = ImageOps.exif_transpose(im)
            if flatten_white and im.mode in ("RGBA", "LA", "P"):
                rgba = im.convert("RGBA")
                bg = PILImage.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")
            orig_w, orig_h = im.size
            if orig_w <= 0 or orig_h <= 0:
                return None
            ratio = min(max_w / float(orig_w), max_h / float(orig_h))
            draw_w = max(1.0, orig_w * ratio)
            draw_h = max(1.0, orig_h * ratio)
            buf = io.BytesIO()
            if as_png:
                im.save(buf, format="PNG", optimize=True)
            else:
                im.save(buf, format="JPEG", quality=85, optimize=True)
            buf.seek(0)
        return RLImage(buf, width=draw_w, height=draw_h)
    except Exception:
        return None


def _p(text: str, style: ParagraphStyle) -> Paragraph:
    safe = xml_escape(str(text if text is not None else "—")).replace("\n", "<br/>")
    return Paragraph(safe, style)


def render_employee_archive_pdf(archive: dict) -> bytes:
    """Render an A4 Chinese PDF welder archive (theory + signature + practical/NDT + Q&A)."""
    font_name = _register_chinese_font()
    buffer = io.BytesIO()

    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=16 * mm,
        bottomMargin=18 * mm,
        title=f"焊工考核电子档案 - {archive['basic']['name']}",
        author="焊工考核管理系统",
    )

    s_title = ParagraphStyle(
        "ArchiveTitle",
        fontName=font_name,
        fontSize=15.5,
        leading=20,
        alignment=TA_CENTER,
        textColor=_PRIMARY_THEME,
    )
    s_meta = ParagraphStyle(
        "ArchiveMeta",
        fontName=font_name,
        fontSize=8.5,
        leading=12,
        textColor=_TEXT_MUTED,
    )
    s_meta_right = ParagraphStyle("ArchiveMetaR", parent=s_meta, alignment=TA_RIGHT)
    s_section = ParagraphStyle(
        "ArchiveSection",
        fontName=font_name,
        fontSize=10.2,
        leading=13.5,
        textColor=_PRIMARY_THEME,
        spaceBefore=3.5,
        spaceAfter=3,
    )
    s_label = ParagraphStyle(
        "CellLabel",
        fontName=font_name,
        fontSize=8.2,
        leading=11,
        textColor=_PRIMARY_THEME,
    )
    s_val = ParagraphStyle(
        "CellVal",
        fontName=font_name,
        fontSize=8.2,
        leading=11,
        textColor=_TEXT_DARK,
    )
    s_th = ParagraphStyle(
        "TableHead",
        fontName=font_name,
        fontSize=8.1,
        leading=10.5,
        alignment=TA_CENTER,
        textColor=_PRIMARY_THEME,
    )
    s_td_c = ParagraphStyle(
        "TableCellCenter",
        fontName=font_name,
        fontSize=8.1,
        leading=10.8,
        alignment=TA_CENTER,
        textColor=_TEXT_DARK,
    )
    s_td_l = ParagraphStyle(
        "TableCellLeft",
        fontName=font_name,
        fontSize=8.1,
        leading=11.2,
        alignment=TA_LEFT,
        textColor=_TEXT_DARK,
    )
    s_opt = ParagraphStyle(
        "OptionSubline",
        fontName=font_name,
        fontSize=7.6,
        leading=10,
        alignment=TA_LEFT,
        textColor=_TEXT_MUTED,
    )
    s_caption = ParagraphStyle(
        "ImgCaption",
        fontName=font_name,
        fontSize=7.6,
        leading=10,
        alignment=TA_CENTER,
        textColor=_TEXT_MUTED,
    )
    s_note = ParagraphStyle(
        "FooterNote",
        fontName=font_name,
        fontSize=7.6,
        leading=10.5,
        textColor=_TEXT_MUTED,
    )

    basic = archive["basic"]
    exam = archive.get("exam")
    welding = archive.get("welding_exam") or {}
    media = archive.get("media") or {}
    content_w = 180 * mm

    story = []

    # 1. Header title + meta bar
    story.append(_p("焊工考核电子档案", s_title))
    story.append(Spacer(1, 1.5 * mm))
    meta_tbl = Table(
        [[_p(f"培训单位：{basic['company']}", s_meta), _p(f"档案编号：{archive['archive_no']}", s_meta_right)]],
        colWidths=[125 * mm, 55 * mm],
    )
    meta_tbl.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LINEBELOW", (0, 0), (-1, -1), 0.75, _PRIMARY_THEME),
            ]
        )
    )
    story.append(meta_tbl)
    story.append(Spacer(1, 2 * mm))

    # 2. Section I: Basic Info + 4-type photo strip
    story.append(_p("一、基本信息与证件影像", s_section))
    info_rows = [
        [_p("姓名", s_label), _p(basic["name"], s_val), _p("性别 / 年龄", s_label), _p(f"{basic['gender']} · {basic['age']}", s_val)],
        [_p("身份证号", s_label), _p(basic["id_card"], s_val), _p("民族", s_label), _p(basic["nation"], s_val)],
        [_p("培训单位", s_label), _p(basic["company"], s_val), _p("班组", s_label), _p(basic["team"], s_val)],
        [_p("岗位/工种", s_label), _p(basic["job"], s_val), _p("区域权限", s_label), _p(basic["region_auth"], s_val)],
        [_p("考试项目", s_label), _p(basic["exam_project"], s_val), _p("证件作业项", s_label), _p(basic["certificate_work_item"], s_val)],
        [_p("焊工代号", s_label), _p(basic["welder_code"], s_val), _p("证件有效期", s_label), _p(basic["certificate_expiry"], s_val)],
        [_p("联系电话", s_label), _p(basic["phone"], s_val), _p("录入 / 退场", s_label), _p(f"{basic['created_at']} / {basic['exit_date']}", s_val)],
        [_p("文化程度", s_label), _p(basic["education"], s_val), _p("录入人", s_label), _p(basic["recorder_name"], s_val)],
        [_p("常住地址", s_label), _p(basic["address"], s_val), "", ""],
        [_p("备注", s_label), _p(basic["remark"], s_val), "", ""],
    ]
    info_tbl = Table(info_rows, colWidths=[26 * mm, 64 * mm, 26 * mm, 64 * mm])
    info_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, _BORDER_GRAY),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 4.5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4.5),
                ("TOPPADDING", (0, 0), (-1, -1), 2.8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2.8),
                ("BACKGROUND", (0, 0), (0, -1), _LIGHT_BG),
                ("BACKGROUND", (2, 0), (2, -1), _LIGHT_BG),
                ("SPAN", (1, 8), (3, 8)),
                ("SPAN", (1, 9), (3, 9)),
            ]
        )
    )
    story.append(info_tbl)
    story.append(Spacer(1, 2.2 * mm))

    photo_img = _load_rl_image(media.get("photo_fs_path"), 32 * mm, 30 * mm)
    idcard_img = _load_rl_image(media.get("idcard_fs_path"), 46 * mm, 30 * mm)
    welder_certs = media.get("welder_cert_fs_paths") or []
    special_certs = media.get("special_cert_fs_paths") or []

    def _cert_cell(paths: list, empty_text: str):
        if not paths:
            return _p(empty_text, s_caption)
        imgs = []
        max_w = 21 * mm if len(paths) > 1 else 42 * mm
        for p in paths[:2]:
            im = _load_rl_image(p, max_w, 29 * mm)
            if im:
                imgs.append(im)
        if not imgs:
            return _p(empty_text, s_caption)
        if len(imgs) == 1:
            return imgs[0]
        sub = Table([[imgs[0], imgs[1]]], colWidths=[22.5 * mm, 22.5 * mm])
        sub.setStyle(
            TableStyle(
                [
                    ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 1),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 1),
                    ("TOPPADDING", (0, 0), (-1, -1), 0),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
                ]
            )
        )
        return sub

    media_tbl = Table(
        [
            [
                photo_img if photo_img else _p("暂无大头照", s_caption),
                idcard_img if idcard_img else _p("暂无身份证影像", s_caption),
                _cert_cell(welder_certs, "暂无焊工证"),
                _cert_cell(special_certs, "暂无特种作业证"),
            ],
            [
                _p("人员大头照", s_caption),
                _p("身份证影像", s_caption),
                _p("焊工证", s_caption),
                _p("特种作业人员证", s_caption),
            ],
        ],
        colWidths=[36 * mm, 50 * mm, 47 * mm, 47 * mm],
        rowHeights=[32 * mm, 5.5 * mm],
    )
    media_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, _BORDER_GRAY),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, 0), "MIDDLE"),
                ("BACKGROUND", (0, 0), (-1, 0), _LIGHT_ALT),
                ("BACKGROUND", (0, 1), (-1, 1), _LIGHT_BG),
                ("TOPPADDING", (0, 0), (-1, -1), 1.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
                ("LEFTPADDING", (0, 0), (-1, -1), 1.5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 1.5),
            ]
        )
    )
    story.append(media_tbl)
    story.append(Spacer(1, 2 * mm))

    # 3. Section II: Theoretical Exam Completion
    story.append(_p("二、理论考试完成情况", s_section))
    exam_headers = [
        _p("考试科目", s_th),
        _p("考试成绩", s_th),
        _p("考核状态", s_th),
        _p("本人签字", s_th),
        _p("签字时间", s_th),
        _p("档案状态", s_th),
    ]
    if exam:
        score_color = _PASS_GREEN if exam["is_passed"] else _FAIL_RED
        s_status_p = ParagraphStyle("StatusVal", parent=s_td_c, textColor=score_color)
        sign_color = _PASS_GREEN if exam["is_signed"] else _WARN_AMBER
        s_sign_p = ParagraphStyle("SignVal", parent=s_td_c, textColor=sign_color)
        arch_color = _PASS_GREEN if archive["archive_status"] == "已完成" else _WARN_AMBER
        s_arch_p = ParagraphStyle("ArchVal", parent=s_td_c, textColor=arch_color)
        exam_row = [
            _p(f"{exam['exam_type']}理论考核", s_td_c),
            _p(f"{exam['score']} 分", s_td_c),
            _p(exam["exam_status"], s_status_p),
            _p(exam["sign_status"], s_sign_p),
            _p(str(exam["signed_at"] or "—")[:16], s_td_c),
            _p(archive["archive_status"], s_arch_p),
        ]
    else:
        exam_row = [
            _p("在线理论考核", s_td_c),
            _p("—", s_td_c),
            _p("未考核", s_td_c),
            _p("未签字", s_td_c),
            _p("—", s_td_c),
            _p("未完成", s_td_c),
        ]

    exam_summary_tbl = Table(
        [exam_headers, exam_row],
        colWidths=[46 * mm, 22 * mm, 22 * mm, 22 * mm, 40 * mm, 28 * mm],
    )
    exam_summary_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, _BORDER_GRAY),
                ("BACKGROUND", (0, 0), (-1, 0), _LIGHT_BG),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 3.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(exam_summary_tbl)
    story.append(Spacer(1, 1.8 * mm))

    bar_color = _PRIMARY_THEME if archive["archive_status"] == "已完成" else _WARN_AMBER
    s_conclusion = ParagraphStyle("Conclusion", parent=s_val, textColor=bar_color)
    conclusion_tbl = Table([[_p(archive["conclusion"], s_conclusion)]], colWidths=[content_w])
    conclusion_tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), _LIGHT_BG),
                ("LINEBEFORE", (0, 0), (0, -1), 3, bar_color),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 3.8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3.8),
            ]
        )
    )
    story.append(conclusion_tbl)
    story.append(Spacer(1, 2 * mm))

    # 4. Section III: Personal Signature Confirmation
    story.append(_p("三、本人签字确认", s_section))
    sig_img = _load_rl_image(media.get("signature_fs_path"), 54 * mm, 19 * mm, as_png=True)
    if sig_img and exam and exam["is_signed"]:
        sig_label = f"{exam['exam_type']}理论考核"
        sig_time = f"签字时间：{str(exam['signed_at'] or '—')[:16]}"
        sig_content = sig_img
    else:
        sig_label = f"{exam['exam_type']}理论考核" if exam else "焊工理论考核"
        sig_time = "签字状态：尚未签字"
        sig_content = _p("暂无手写签名", s_caption)

    sig_tbl = Table(
        [
            [sig_content],
            [_p(sig_label, s_caption)],
            [_p(sig_time, s_note)],
        ],
        colWidths=[76 * mm],
        rowHeights=[21 * mm, 5 * mm, 5 * mm],
        hAlign="LEFT",
    )
    sig_tbl.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.5, _BORDER_GRAY),
                ("BACKGROUND", (0, 0), (0, 0), colors.white),
                ("BACKGROUND", (0, 1), (0, 2), _LIGHT_ALT),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 1.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
            ]
        )
    )
    story.append(sig_tbl)
    story.append(Spacer(1, 2 * mm))

    # 5. Section IV: Welding Practical & NDT Assessment Summary
    story.append(_p("四、实操与探伤考核情况", s_section))
    overall_txt = welding.get("overall_status") or "未考核"
    if "不合格" in overall_txt:
        w_color = _FAIL_RED
    elif "合格" in overall_txt:
        w_color = _PASS_GREEN
    else:
        w_color = _WARN_AMBER
    s_w_overall = ParagraphStyle("WeldingOverall", parent=s_td_c, textColor=w_color)

    w_rows = [
        [
            _p("外观检测结果", s_th),
            _p("探伤检测结果", s_th),
            _p("综合结论", s_th),
            _p("考核次数", s_th),
            _p("最近考核时间", s_th),
        ],
        [
            _p(welding.get("result_text") or "未考核", s_td_c),
            _p(welding.get("ndt_status_text") or "—", s_td_c),
            _p(overall_txt, s_w_overall),
            _p(f"{welding.get('attempt_count', 0)} 次", s_td_c),
            _p(welding.get("created_at") or "—", s_td_c),
        ],
    ]
    w_tbl = Table(w_rows, colWidths=[30 * mm, 30 * mm, 52 * mm, 24 * mm, 44 * mm])
    w_tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.5, _BORDER_GRAY),
                ("BACKGROUND", (0, 0), (-1, 0), _LIGHT_BG),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    story.append(w_tbl)

    extra_lines = []
    if welding.get("defect_issues"):
        extra_lines.append(f"外观缺陷说明：{welding['defect_issues']}")
    if welding.get("cancel_reason"):
        extra_lines.append(f"放弃补考理由：{welding['cancel_reason']}")
    if welding.get("certificate_issued_at"):
        issuer = welding.get("certificate_issuer") or "—"
        extra_lines.append(f"发证信息：{welding['certificate_issued_at']}（发证人：{issuer}）")
    if extra_lines:
        story.append(Spacer(1, 1 * mm))
        story.append(_p("；".join(extra_lines), s_note))

    thumb_specs = []
    for p in (welding.get("photo_fs_paths") or [])[:2]:
        thumb_specs.append((p, "实操过程照"))
    for p in (welding.get("ndt_photo_fs_paths") or [])[:2]:
        thumb_specs.append((p, "探伤结果照"))
    if welding.get("certificate_fs_path"):
        thumb_specs.append((welding["certificate_fs_path"], "合格证"))
    if thumb_specs:
        img_cells = []
        cap_cells = []
        col_w = content_w / max(len(thumb_specs), 1)
        max_img_w = min(col_w - 4 * mm, 34 * mm)
        for p, cap in thumb_specs:
            im = _load_rl_image(p, max_img_w, 22 * mm)
            if im:
                img_cells.append(im)
                cap_cells.append(_p(cap, s_caption))
        if img_cells:
            story.append(Spacer(1, 1.5 * mm))
            t_widths = [content_w / len(img_cells)] * len(img_cells)
            thumb_tbl = Table([img_cells, cap_cells], colWidths=t_widths, rowHeights=[24 * mm, 5 * mm])
            thumb_tbl.setStyle(
                TableStyle(
                    [
                        ("GRID", (0, 0), (-1, -1), 0.5, _BORDER_GRAY),
                        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                        ("VALIGN", (0, 0), (-1, 0), "MIDDLE"),
                        ("BACKGROUND", (0, 0), (-1, 0), _LIGHT_ALT),
                        ("BACKGROUND", (0, 1), (-1, 1), _LIGHT_BG),
                        ("TOPPADDING", (0, 0), (-1, -1), 1.5),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
                    ]
                )
            )
            story.append(thumb_tbl)

    # 6. Page 2+: Section V Theoretical Exam Answer Records
    story.append(PageBreak())
    story.append(_p("五、理论考核答题记录", s_section))

    details = exam.get("details", []) if exam else []
    if exam and details:
        detail_rows = [
            [
                _p("序号", s_th),
                _p("题型", s_th),
                _p("题目及选项", s_th),
                _p("作答", s_th),
                _p("正确答案", s_th),
                _p("结果", s_th),
            ],
            [
                _p(
                    f"{exam['exam_type']}理论考核   共 {len(details)} 题 ｜ 考试成绩 {exam['score']} 分（{exam['exam_status']}）",
                    s_label,
                ),
                "",
                "",
                "",
                "",
                "",
            ],
        ]
        for idx, item in enumerate(details, start=1):
            q_text = str(item.get("question") or "").strip()
            u_ans = str(item.get("user_answer") or "").strip() or "未答"
            c_ans = str(item.get("correct_answer") or "").strip() or "—"
            is_corr = int(item.get("is_correct") or 0) == 1
            res_style = ParagraphStyle(
                f"Res_{idx}",
                parent=s_td_c,
                textColor=_PASS_GREEN if is_corr else _FAIL_RED,
            )
            question_type = item.get("question_type") or "判断题"
            options = item.get("options") or {}
            q_cell = [_p(q_text, s_td_l)]
            if question_type == "判断题":
                q_cell.append(_p("A. 对     B. 错", s_opt))
            else:
                for key, value in options.items():
                    q_cell.append(_p(f"{key}. {value}", s_opt))
            detail_rows.append(
                [
                    _p(str(idx), s_td_c),
                    _p(question_type.removesuffix("题"), s_td_c),
                    q_cell,
                    _p(u_ans, s_td_c),
                    _p(c_ans, s_td_c),
                    _p("正确" if is_corr else "错误", res_style),
                ]
            )

        detail_tbl = Table(
            detail_rows,
            colWidths=[10 * mm, 13 * mm, 113 * mm, 14 * mm, 16 * mm, 14 * mm],
            repeatRows=1,
        )
        detail_tbl.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.5, _BORDER_GRAY),
                    ("BACKGROUND", (0, 0), (-1, 0), _LIGHT_BG),
                    ("BACKGROUND", (0, 1), (-1, 1), _LIGHT_ALT),
                    ("SPAN", (0, 1), (5, 1)),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                    ("TOPPADDING", (0, 0), (-1, -1), 3.5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
                ]
            )
        )
        story.append(detail_tbl)
    elif exam:
        story.append(_p(f"该人员已完成 {exam['exam_type']} 理论考核（成绩 {exam['score']} 分），暂无逐题作答明细记录。", s_val))
    else:
        story.append(_p("该人员尚未参加焊工理论在线考核，暂无答题记录。", s_val))

    story.append(Spacer(1, 3 * mm))
    extra_note = ""
    if archive["exam_attempt_count"] > 1:
        extra_note = f" 本档案展示所选单次理论考核记录（该人员累计参考 {archive['exam_attempt_count']} 次）。"
    story.append(_p(f"生成时间：{archive['generated_at']}。{extra_note}", s_note))

    doc.build(
        story,
        canvasmaker=lambda *args, **kwargs: _NumberedCanvas(
            *args, archive_no=archive["archive_no"], font_name=font_name, **kwargs
        ),
    )
    return buffer.getvalue()
