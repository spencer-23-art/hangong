import os
import sys
import logging
from logging.handlers import RotatingFileHandler

# 自动双向重定向 stdout 和 stderr 到 app_stdout.log 中，保留控制台输出的同时记录到文件
# 日志按 10MB 轮转、最多保留 5 个历史文件，避免长期运行无限增长（N6）
class DualLogger:
    def __init__(self, filepath):
        self.terminal = sys.stdout
        self.handler = RotatingFileHandler(
            filepath, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        self.handler.setFormatter(logging.Formatter("%(message)s"))
    def write(self, message):
        self.terminal.write(message)
        self.handler.stream.write(message)
    def flush(self):
        self.terminal.flush()
        self.handler.flush()

sys.stdout = DualLogger("app_stdout.log")
sys.stderr = DualLogger("app_stdout.log")

import os
import io
import re
import json
import base64
import sqlite3
import shutil
import hmac
import hashlib
import secrets
import uuid
import time
import zipfile
import urllib.parse
import subprocess
import tempfile
from typing import Optional
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from collections import defaultdict
from threading import Lock
from fastapi import FastAPI, HTTPException, UploadFile, File, Form, Header, Depends, Response, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool
import numpy as np
import openpyxl
import csv
from PIL import Image, ImageDraw, ImageFont, ImageOps
from docx import Document
from docx.shared import Cm
from docx.oxml.ns import qn
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader

# 引入 OCR 核心
try:
    from ocr_handler import ocr_idcard_process, generate_record_card
    OCR_AVAILABLE = True
except Exception as e:
    OCR_AVAILABLE = False
    OCR_ERROR_MSG = str(e)
    print(f"[Warning] Failed to import ocr_handler, OCR features will be disabled: {e}")
    
    def ocr_idcard_process(*args, **kwargs):
        raise HTTPException(status_code=500, detail="OCR 引擎不可用，请联系管理员检查服务器依赖")

    def generate_record_card(*args, **kwargs):
        raise HTTPException(status_code=500, detail="登记卡生成功能不可用，请联系管理员")
        


# D6: 统一从 app.config 引用路径常量，避免多处重复定义
from app.config import DB_PATH, UPLOAD_DIR, TEMP_IDS_DIR, REDIS_URL, CARDS_DIR, SIGNATURES_DIR
from app.exam_bank import exam_detail_from_row, normalize_exam_answer, read_exam_questions
from app.archive_pdf import (
    build_employee_archive_data,
    archive_to_public_dict,
    render_employee_archive_pdf,
)

TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), 'templates')
INFO_CARD_TEMPLATE = os.path.join(TEMPLATE_DIR, 'information_card.docx')
CERTIFICATE_TEMPLATE = os.path.join(TEMPLATE_DIR, 'qualification_certificate.docx')
# Every photo is compressed in the browser before upload.  The server enforces
# the same 300KB ceiling so direct requests cannot introduce large originals.
MAX_UPLOAD_PHOTO_BYTES = 300 * 1024

def _download_filename(name, suffix):
    return f"{(name or '人员').strip()}{suffix}"

def _latest_welding_exam(cursor, record_id):
    cursor.execute('''
        SELECT w.*, (SELECT COUNT(*) FROM welding_skill_exams x WHERE x.record_id = w.record_id) AS attempt_number
        FROM welding_skill_exams w WHERE w.record_id = ? ORDER BY w.id DESC LIMIT 1
    ''', (record_id,))
    return cursor.fetchone()

def _safe_photo_paths(value):
    try:
        return [p for p in json.loads(value or '[]') if isinstance(p, str) and os.path.exists(p)]
    except Exception:
        return []


async def _read_compressed_photo(upload, label):
    content = await upload.read(MAX_UPLOAD_PHOTO_BYTES + 1)
    if not content:
        raise HTTPException(status_code=400, detail=f"{label}不能为空")
    if len(content) > MAX_UPLOAD_PHOTO_BYTES:
        raise HTTPException(status_code=400, detail=f"{label}请先压缩至 300KB 以内")
    return content

def _row_value(row, key, default=''):
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if value is None else value

def _iter_template_paragraphs(document):
    for paragraph in document.paragraphs:
        yield paragraph
    seen_cells = set()
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                cell_key = id(cell._tc)
                if cell_key in seen_cells:
                    continue
                seen_cells.add(cell_key)
                for paragraph in cell.paragraphs:
                    yield paragraph

def _set_template_value_font(run):
    """Force a CJK-capable font for text inserted into the user-provided Word templates."""
    run.font.name = 'Noto Sans CJK SC'
    fonts = run._element.get_or_add_rPr().get_or_add_rFonts()
    for font_kind in ('ascii', 'hAnsi', 'eastAsia', 'cs'):
        fonts.set(qn(f'w:{font_kind}'), 'Noto Sans CJK SC')

def _replace_text_placeholder(paragraph, placeholder, value):
    if placeholder not in paragraph.text:
        return False
    replacement = str(value or '')
    for run in paragraph.runs:
        if placeholder in run.text:
            run.text = run.text.replace(placeholder, replacement)
            _set_template_value_font(run)
            return True
    # A Word placeholder can be split into several runs; consolidate it in the first run.
    full_text = paragraph.text.replace(placeholder, replacement)
    if paragraph.runs:
        paragraph.runs[0].text = full_text
        _set_template_value_font(paragraph.runs[0])
        for run in paragraph.runs[1:]:
            run.text = ''
    else:
        run = paragraph.add_run(full_text)
        _set_template_value_font(run)
    return True

def _replace_image_placeholder(paragraph, placeholder, image_paths, max_height_cm):
    if placeholder not in paragraph.text:
        return False

    if isinstance(image_paths, str):
        image_paths = [image_paths]
    valid_paths = [path for path in (image_paths or []) if path and os.path.exists(path)]
    if not valid_paths:
        return _replace_text_placeholder(paragraph, placeholder, '')
    if paragraph.text.strip() == placeholder:
        for run in paragraph.runs:
            run.text = ''

        # Keep every source photo as its own inline picture.  This preserves the
        # template table and avoids the artificial white background introduced by
        # the former contact-sheet image.
        cell = getattr(paragraph, '_parent', None)
        cell_width_cm = getattr(getattr(cell, 'width', None), 'cm', 0) or 0
        # A single portrait is fitted against both dimensions of its own slot:
        # whichever edge is reached first determines the final size.  Multi-photo
        # rows retain a margin so they cannot wrap and stretch the template.
        if len(valid_paths) == 1:
            usable_width_cm = max(0.6, cell_width_cm)
        else:
            usable_width_cm = max(0.6, (cell_width_cm - 0.18) * 0.70)
        max_width_cm = max(0.45, usable_width_cm / len(valid_paths))

        for image_path in valid_paths:
            try:
                with Image.open(image_path) as source:
                    image = ImageOps.exif_transpose(source)
                    image_width, image_height = image.size
            except Exception:
                continue
            if image_width <= 0 or image_height <= 0:
                continue

            aspect_ratio = image_width / image_height
            width_cm = min(max_width_cm, max_height_cm * aspect_ratio)
            height_cm = width_cm / aspect_ratio
            # The cell's available width is the hard limit.  Height is capped by
            # its reserved template row so adding photos never stretches the table.
            if height_cm > max_height_cm:
                height_cm = max_height_cm
                width_cm = height_cm * aspect_ratio
            paragraph.add_run().add_picture(image_path, width=Cm(width_cm), height=Cm(height_cm))
        return True
    return _replace_text_placeholder(paragraph, placeholder, '')

def _convert_docx_to_pdf(source_docx, output_dir):
    profile_dir = os.path.join(output_dir, 'libreoffice-profile')
    os.makedirs(profile_dir, exist_ok=True)
    # Preserve the 300KB source photos embedded in the DOCX.  LibreOffice's
    # default PDF export may downsample/re-encode them a second time.
    pdf_export = 'pdf:writer_pdf_Export:{"ReduceImageResolution":{"type":"boolean","value":"false"},"UseLosslessCompression":{"type":"boolean","value":"true"},"Quality":{"type":"long","value":"100"}}'
    subprocess.run([
        'soffice', '--headless', f'-env:UserInstallation=file://{profile_dir}',
        '--convert-to', pdf_export, '--outdir', output_dir, source_docx
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=90)
    output_pdf = os.path.join(output_dir, f"{os.path.splitext(os.path.basename(source_docx))[0]}.pdf")
    if not os.path.exists(output_pdf) or os.path.getsize(output_pdf) == 0:
        raise RuntimeError('模板转换 PDF 失败')
    return output_pdf

def _fill_template(template_path, output_docx, text_values, image_values, trim_trailing_blank_page=False):
    if not os.path.exists(template_path):
        raise FileNotFoundError(f'未找到模板：{os.path.basename(template_path)}')
    document = Document(template_path)
    paragraphs = list(_iter_template_paragraphs(document))
    found = set()
    for placeholder, value in text_values.items():
        for paragraph in paragraphs:
            if _replace_text_placeholder(paragraph, placeholder, value):
                found.add(placeholder)
    for placeholder, (image_paths, max_height_cm) in image_values.items():
        for paragraph in paragraphs:
            if _replace_image_placeholder(paragraph, placeholder, image_paths, max_height_cm):
                found.add(placeholder)
    required = set(text_values) | set(image_values)
    missing = required - found
    if missing:
        raise ValueError(f"模板缺少占位符：{', '.join(sorted(missing))}")
    if trim_trailing_blank_page:
        # The information-card template ends with an empty body paragraph. LibreOffice
        # renders it as a blank second page, so remove it from the generated copy only.
        body = document._element.body
        for element in reversed(list(body)):
            if element.tag == qn('w:sectPr'):
                continue
            if element.tag == qn('w:p') and not ''.join(element.itertext()).strip():
                body.remove(element)
                continue
            break
    document.save(output_docx)

def _exam_conclusion(exam):
    if not exam:
        return ''
    if _row_value(exam, 'result') != 'qualified':
        return '不合格'
    ndt_status = _row_value(exam, 'ndt_status')
    if ndt_status == 'qualified':
        return '外观合格、探伤合格'
    if ndt_status == 'unqualified':
        return '外观合格、探伤不合格'
    if ndt_status == 'not_required':
        return '外观合格'
    return '外观合格，待探伤'

def _information_card_values(record, exam, work_dir):
    groups = _parse_site_photo_paths(_row_value(record, 'site_photo_paths', ''))
    exam_photos = _safe_photo_paths(_row_value(exam, 'photo_paths', '')) if exam else []
    ndt_photos = _safe_photo_paths(_row_value(exam, 'ndt_photo_paths', '')) if exam else []
    ndt_status = _row_value(exam, 'ndt_status') if exam else ''
    result = _row_value(exam, 'result') if exam else ''
    exam_time = (_row_value(exam, 'created_at') if exam else _row_value(record, 'created_at')) or ''
    certificate_path = _row_value(record, 'certificate_path')
    text_values = {
        '<xm>': _row_value(record, 'name'),
        '<hgh>': _row_value(record, 'welder_code'),
        '<xmmc>': _row_value(record, 'region_auth'),
        '<dw>': _row_value(record, 'company'),
        '<qy>': _row_value(record, 'region_auth'),
        '<sfz>': _row_value(record, 'id_card'),
        '<sj>': str(exam_time)[:10],
        '<ksxm>': _row_value(record, 'exam_project'),
        '<zjzyx>': _row_value(record, 'certificate_work_item'),
        '<hgl>': '合格' if result == 'qualified' else ('不合格' if result == 'unqualified' else ''),
        '<qx>': _row_value(exam, 'defect_issues') if exam else '',
        '<bk>': '是' if exam and (int(_row_value(exam, 'attempt_number', 0)) > 1 or int(_row_value(exam, 'ndt_attempt_count', 0)) > 1) else '否',
        '<ts>': '是' if exam and bool(_row_value(exam, 'ndt_required')) else '否',
        '<jg>': ('合格' if ndt_status == 'qualified' else ('不合格' if ndt_status == 'unqualified' else '')) if result == 'qualified' else '',
        '<jl>': _exam_conclusion(exam),
    }
    image_values = {
        # Heights correspond to the template's reserved table rows.  The insert
        # helper obtains each cell width from the template and keeps every photo
        # within that cell instead of changing the table geometry.
        '<dtz>': ([_row_value(record, 'photo_path')], 5.0),
        '<hgz>': (groups.get('1', []), 2.7),
        '<tzryzyz>': (groups.get('2', []), 2.7),
        '<hjks>': (exam_photos, 2.9),
        '<tszp>': (ndt_photos, 2.5),
        # Keep the issued certificate inside the bottom <hgk> cell of the one-page information card.
        # The template reserves a 2,204-twip (about 3.9 cm) row for <hgk>.
        # Keeping the image below that height prevents Word from moving the whole
        # row to a second page while retaining the supplied template's layout.
        '<hgk>': ([certificate_path] if certificate_path and os.path.exists(certificate_path) else [], 3.5),
    }
    return text_values, image_values

def generate_information_card_pdf(record, exam):
    """Fill only the supplied information-card placeholders, then preserve its layout as PDF."""
    work_dir = tempfile.mkdtemp(prefix='info_card_', dir=CARDS_DIR)
    output_path = os.path.join(CARDS_DIR, f"info_{record['id']}_{uuid.uuid4().hex}.pdf")
    try:
        docx_path = os.path.join(work_dir, 'information_card.docx')
        text_values, image_values = _information_card_values(record, exam, work_dir)
        _fill_template(INFO_CARD_TEMPLATE, docx_path, text_values, image_values, trim_trailing_blank_page=True)
        shutil.copyfile(_convert_docx_to_pdf(docx_path, work_dir), output_path)
        return output_path
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

def generate_qualification_certificate(record, exam, issuer_name, issued_at):
    """Fill the supplied certificate placeholders and render the unchanged template as JPG."""
    work_dir = tempfile.mkdtemp(prefix='qualification_certificate_', dir=CARDS_DIR)
    output_path = os.path.join(CARDS_DIR, f"certificate_{record['id']}_{uuid.uuid4().hex}.jpg")
    try:
        docx_path = os.path.join(work_dir, 'qualification_certificate.docx')
        _fill_template(CERTIFICATE_TEMPLATE, docx_path, {
            '<xm>': _row_value(record, 'name'),
            '<hgh>': _row_value(record, 'welder_code'),
            '<dw>': _row_value(record, 'company'),
            '<xmmc>': _row_value(record, 'region_auth'),
            '<ksxm>': _row_value(record, 'exam_project'),
            '<zjzyx>': _row_value(record, 'certificate_work_item'),
            '<pzr>': issuer_name,
            '<time>': issued_at,
        }, {
            '<dtz>': ([_row_value(record, 'photo_path')], 5.0),
        })
        pdf_path = _convert_docx_to_pdf(docx_path, work_dir)
        image_base = os.path.join(work_dir, 'qualification_certificate')
        subprocess.run(['pdftoppm', '-f', '1', '-l', '1', '-r', '150', '-jpeg', '-singlefile', pdf_path, image_base], check=True, timeout=60)
        rendered_jpg = f'{image_base}.jpg'
        with Image.open(rendered_jpg) as image:
            rendered = image.convert('RGB')
            # The template contains a card-sized table on a Word page. Trim only its blank page margin;
            # the table itself, including all fonts, borders and inserted fields, remains unchanged.
            non_white = Image.new('L', rendered.size)
            non_white.putdata([255 if min(pixel) < 245 else 0 for pixel in rendered.getdata()])
            bounds = non_white.getbbox()
            if bounds:
                padding = 6
                left, top, right, bottom = bounds
                rendered = rendered.crop((max(0, left - padding), max(0, top - padding), min(rendered.width, right + padding), min(rendered.height, bottom + padding)))
            rendered.resize((506, 319), Image.Resampling.LANCZOS).save(output_path, 'JPEG', quality=95, dpi=(150, 150))
        return output_path
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

# 默认考试科目（供首次初始化及回退使用）。R3：原本在 5 处重复，现统一为常量。
DEFAULT_EXAM_SUBJECTS = [
    {"name": "焊工", "file": "焊工题库(1).xlsx"},
    {"name": "探伤", "file": "探伤.xlsx"},
    {"name": "普工", "file": "普工试题(1).xlsx"},
    {"name": "高处作业", "file": "高处作业(1).xlsx"},
    {"name": "吊装作业", "file": "吊装作业.xlsx"},
    {"name": "电工", "file": "电工题库.xlsx"},
    {"name": "叉车", "file": "叉车工.xlsx"}
]

# 考试及格线：达到该分数后，该人员的同一科目不再允许重新答题。
EXAM_PASSING_SCORE = 90
EXAM_MAX_ATTEMPTS = 2
EXAM_SIGNATURE_REQUIRED_SINCE = os.getenv("HANGONG_EXAM_SIGNATURE_REQUIRED_SINCE", "2026-12-20 00:00:00").strip()

def get_exam_file_map() -> dict:
    """读取 configs 中的考试科目配置，返回 {科目名: 文件名} 映射；缺失或损坏时回退默认。"""
    val = get_config('exam_subjects', '')
    if val:
        try:
            subjects = json.loads(val)
            return {s['name']: s['file'] for s in subjects}
        except Exception:
            pass
    return {s['name']: s['file'] for s in DEFAULT_EXAM_SUBJECTS}

def get_exam_subjects_list() -> list:
    """读取 configs 中的考试科目完整列表；缺失或损坏时回退默认。"""
    val = get_config('exam_subjects', '')
    if val:
        try:
            subjects = json.loads(val)
            if isinstance(subjects, list):
                return subjects
        except Exception:
            pass
    return [dict(s) for s in DEFAULT_EXAM_SUBJECTS]

def save_exam_subjects_list(subjects: list):
    """把考试科目列表写回 configs。"""
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO configs (key, value) VALUES ('exam_subjects', ?)", (json.dumps(subjects, ensure_ascii=False),))
        conn.commit()

# 按文件缓存完整题库，出题与后端判分共用同一份解析结果。
EXAM_QUESTIONS_CACHE = {}

def get_exam_bank_questions(file_name: str) -> list:
    file_path = os.path.join('shiti', file_name)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="题库文件不存在")

    mtime = os.stat(file_path).st_mtime_ns
    if file_name in EXAM_QUESTIONS_CACHE:
        cache_data = EXAM_QUESTIONS_CACHE[file_name]
        if cache_data.get('mtime') == mtime:
            return cache_data['questions']

    try:
        questions = read_exam_questions(file_path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    EXAM_QUESTIONS_CACHE[file_name] = {
        'mtime': mtime,
        'questions': questions
    }
    return questions

# S4: Token 签名密钥优先从环境变量读取，避免硬编码进源码造成泄露后可伪造任意 Token。
# 未设置环境变量时使用一个进程级随机值（重启后所有已签发 Token 失效），保证默认安全。
SECRET_KEY = os.environ.get("HANGONG_SECRET_KEY", os.environ.get("PEIXUN_SECRET_KEY", "")).encode("utf-8")
if not SECRET_KEY:
    SECRET_KEY = os.urandom(32)
    print("[Warning] 未设置环境变量 PEIXUN_SECRET_KEY，已使用随机密钥（重启后所有登录将失效）。")

def encrypt_pwd(raw_pwd: str) -> str:
    salt = secrets.token_hex(16)
    hashed = hashlib.scrypt(raw_pwd.encode('utf-8'), salt=bytes.fromhex(salt), n=32768, r=8, p=3, maxmem=64 * 1024 * 1024).hex()
    return f"scrypt${salt}${hashed}"

def verify_pwd(raw_pwd: str, stored_pwd_str: str) -> bool:
    if stored_pwd_str.startswith('scrypt$'):
        try:
            _, salt, hashed = stored_pwd_str.split('$')
            computed = hashlib.scrypt(raw_pwd.encode('utf-8'), salt=bytes.fromhex(salt), n=32768, r=8, p=3, maxmem=64 * 1024 * 1024).hex()
            return hmac.compare_digest(computed, hashed)
        except (ValueError, TypeError):
            return False
    try:
        salt, hashed = stored_pwd_str.split("$")
        check_hashed = hashlib.sha256((raw_pwd + salt).encode('utf-8')).hexdigest()
        return hmac.compare_digest(check_hashed, hashed)
    except ValueError:
        # L8: 历史明文密码兼容分支。注册接口已统一使用 encrypt_pwd 加盐哈希，
        # 此分支仅兼容迁移前的明文记录——登录成功后 login 接口会自动升级为哈希。
        # 待确认数据库无明文密码后可移除此分支。
        return hmac.compare_digest(raw_pwd, stored_pwd_str)

def generate_token(user_id: int, role: str, username: str, expire_seconds: int) -> str:
    """签发 HMAC 签名 token。

    token 结构: user_id:role:username:issued_at:expire_at:signature
    issued_at / expire_at 均为 unix 秒级时间戳。expire_at 纳入签名，
    使单条 token 的有效期不可被篡改。
    """
    issued_at = int(time.time())
    expire_at = issued_at + int(expire_seconds)
    payload = f"{user_id}:{role}:{username}:{issued_at}:{expire_at}"
    signature = hmac.new(SECRET_KEY, payload.encode('utf-8'), hashlib.sha256).hexdigest()
    return f"{payload}:{signature}"

def verify_token(token: str) -> dict:
    try:
        parts = token.split(":")
        if len(parts) != 6:
            return None
        user_id, role, username, issued_at, expire_at, signature = parts
        payload = f"{user_id}:{role}:{username}:{issued_at}:{expire_at}"
        expected_signature = hmac.new(SECRET_KEY, payload.encode('utf-8'), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_signature, signature):
            return None
        # 以 token 自带的过期时间为准（登录时按 remember 勾选决定）
        if int(time.time()) > int(expire_at):
            return None
        return {
            "id": int(user_id),
            "role": role,
            "username": username
        }
    except Exception:
        return None


def generate_exam_sign_token(exam_record_id: int, name: str, id_last6: str, expire_seconds: int = 86400) -> str:
    """签发考试合格后签字专用短期 HMAC token。"""
    issued_at = int(time.time())
    expire_at = issued_at + int(expire_seconds)
    encoded_name = urllib.parse.quote((name or '').strip(), safe='')
    payload = f"examsign:{int(exam_record_id)}:{encoded_name}:{(id_last6 or '').strip()}:{expire_at}"
    signature = hmac.new(SECRET_KEY, payload.encode('utf-8'), hashlib.sha256).hexdigest()
    return f"{payload}:{signature}"


def verify_exam_sign_token(token: str, exam_record_id: int) -> dict:
    """校验考试签字 token 签名、过期时间与目标考卷 ID。"""
    try:
        parts = (token or '').split(":")
        if len(parts) != 6 or parts[0] != "examsign":
            return None
        _, rec_id, enc_name, id_last6, expire_at, signature = parts
        payload = f"examsign:{rec_id}:{enc_name}:{id_last6}:{expire_at}"
        expected_signature = hmac.new(SECRET_KEY, payload.encode('utf-8'), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_signature, signature):
            return None
        if int(time.time()) > int(expire_at):
            return None
        if int(rec_id) != int(exam_record_id):
            return None
        return {
            "exam_record_id": int(rec_id),
            "name": urllib.parse.unquote(enc_name),
            "id_last6": id_last6,
        }
    except Exception:
        return None


def _resolve_user_from_token_or_header(token: Optional[str] = None, authorization: Optional[str] = None, require_admin: bool = False):
    """兼容 URL ?token= 与 Authorization 请求头解析当前登录用户。"""
    auth_token = token or authorization
    if not auth_token:
        raise HTTPException(status_code=401, detail="请重新登录")
    token_info = verify_token(auth_token)
    if not token_info:
        raise HTTPException(status_code=401, detail="请重新登录")

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM users WHERE id = ? AND username = ?",
            (token_info.get("id"), token_info.get("username")),
        )
        user = cursor.fetchone()
    if not user:
        raise HTTPException(status_code=401, detail="请重新登录")
    if user['status'] != 'approved':
        raise HTTPException(status_code=403, detail="账号尚未被审批通过，请耐心等待")
    if require_admin and user['role'] != 'admin':
        raise HTTPException(status_code=403, detail="无管理员权限")
    return user

def get_config(key: str, default: str) -> str:
    try:
        with get_db() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM configs WHERE key = ?", (key,))
            row = cursor.fetchone()
            return row[0] if row else default
    except Exception:
        return default

def beijing_now() -> datetime:
    """统一返回北京时间 (UTC+8) 当前时间，不受服务器本地时区影响（L4）。"""
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)

def is_exam_open() -> bool:
    # 强制以北京时间 (UTC+8) 校验，不受服务器本地时区设置影响
    now_dt = beijing_now()
    now_time = now_dt.time()
    
    start_str = get_config('exam_start_time', '08:00:00')
    end_str = get_config('exam_end_time', '12:00:00')
    
    try:
        start_time = datetime.strptime(start_str, "%H:%M:%S").time()
        end_time = datetime.strptime(end_str, "%H:%M:%S").time()
    except Exception:
        start_time = datetime.strptime("08:00:00", "%H:%M:%S").time()
        end_time = datetime.strptime("12:00:00", "%H:%M:%S").time()
        
    return start_time <= now_time <= end_time

# R5: 统一的数据库连接上下文管理器，自动关闭连接。
@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()

# S5: 标准 18 位身份证号校验（地址码 6 位 + 8 位生日合法 + 3 位顺序码 + 1 位 ISO 7064 Mod 11 校验码）。
# 替换原先错误且无依据的“第 11 位必须为 0 或 1”判断（该位是出生日首位，合法范围 0-3）。
_ID_CARD_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CARD_CHECK = ('1', '0', 'X', '9', '8', '7', '6', '5', '4', '3', '2')

def validate_id_card(id_card: str) -> bool:
    """校验身份证号合法性，合法返回 True。"""
    if not id_card or len(id_card) != 18:
        return False
    if not id_card[:17].isdigit():
        return False
    # 校验生日合法性（支持 1800-2099 年）
    try:
        birthday = datetime.strptime(id_card[6:14], "%Y%m%d")
        if birthday.year < 1800 or birthday.year > 2099:
            return False
    except ValueError:
        return False
    total = sum(int(id_card[i]) * _ID_CARD_WEIGHTS[i] for i in range(17))
    return _ID_CARD_CHECK[total % 11] == id_card[17].upper()

# S2: 校验前端回传的身份证裁剪图路径确实位于 uploads/temp_ids 目录内，
# 防止攻击者传任意服务器路径（如 peixun.db / 登记卡.docx）被复制并经 /uploads 公开下载。
def safe_temp_id_path(path: str, user=None) -> bool:
    if not path:
        return False
    base = os.path.realpath(TEMP_IDS_DIR)
    real = os.path.realpath(path)
    # 必须在 temp_ids 目录之下，且文件真实存在
    if not (real.startswith(base + os.sep) and os.path.isfile(real)):
        return False
    if user is None or user['role'] == 'admin':
        return True
    relative = os.path.relpath(real, os.getcwd()).replace(os.sep, '/')
    with get_db() as conn:
        return conn.execute('SELECT 1 FROM ocr_upload_owners WHERE path = ? AND user_id = ?', (relative, user['id'])).fetchone() is not None


def _parse_cleanup_dates(start_date: str, end_date: str):
    """Validate an inclusive Beijing-date range used by the admin cleanup tool."""
    try:
        start = datetime.strptime((start_date or '').strip(), "%Y-%m-%d").date()
        end = datetime.strptime((end_date or '').strip(), "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="请选择正确的开始和结束日期")
    if start > end:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
    return start.isoformat(), end.isoformat()


def _require_primary_admin(admin):
    """Destructive management actions are limited to the primary administrator."""
    if admin['username'] != 'admin':
        raise HTTPException(status_code=403, detail="仅超级管理员可以执行删除操作")


def _managed_upload_path(path: str):
    """Return an existing upload file only when it is safely inside uploads/."""
    if not path:
        return None
    upload_root = os.path.realpath(UPLOAD_DIR)
    candidate = os.path.realpath(str(path))
    try:
        if os.path.commonpath([upload_root, candidate]) != upload_root:
            return None
    except ValueError:
        return None
    return candidate if os.path.isfile(candidate) else None


def _remove_managed_upload(path: str):
    """Safely delete a managed file inside uploads/ if it exists."""
    managed = _managed_upload_path(path)
    if managed:
        try:
            os.remove(managed)
        except Exception:
            pass


def _is_qualified_exam_row(ex) -> bool:
    """判定单条考试记录是否满足合格条件：签字上线前合格即可，上线后必须合格且含有效签名。"""
    if not ex or int(ex['score'] or 0) < EXAM_PASSING_SCORE:
        return False
    sig_path = (ex['signature_path'] or '').strip() if 'signature_path' in ex.keys() else ''
    if _managed_upload_path(sig_path):
        return True
    created = str(ex['created_at'] or '').strip().replace('T', ' ')[:19]
    return bool(created) and created < EXAM_SIGNATURE_REQUIRED_SINCE


def _enrich_records_exam_metadata(cursor, records: list):
    """批量补全焊工记录的理论考试及签字状态，避免 N+1 查询。"""
    if not records:
        return
    record_names = sorted({str(r.get('name') or '').strip() for r in records if str(r.get('name') or '').strip()})
    exams_by_name = defaultdict(list)
    if record_names:
        name_placeholders = ','.join('?' for _ in record_names)
        cursor.execute(
            f"""
            SELECT id, name, company, id_last6, exam_type, score, signature_path, signed_at, created_at
            FROM exam_records
            WHERE name IN ({name_placeholders})
            ORDER BY created_at DESC, id DESC
            """,
            record_names,
        )
        for ex in cursor.fetchall():
            exams_by_name[str(ex['name'] or '').strip()].append(ex)

    for rec in records:
        id_card_val = str(rec.get('id_card') or '').strip()
        id_last6 = id_card_val[-6:] if len(id_card_val) >= 6 else ''
        rec_name = str(rec.get('name') or '').strip()
        rec_company = str(rec.get('company') or '').strip()
        matched_exams = []
        for ex in exams_by_name.get(rec_name, []):
            ex_last6 = str(ex['id_last6'] or '').strip()
            if (ex_last6 and ex_last6 == id_last6) or (not ex_last6 and str(ex['company'] or '').strip() == rec_company):
                matched_exams.append(ex)

        qualified_exams = [ex for ex in matched_exams if _is_qualified_exam_row(ex)]
        signed_passed = [
            ex for ex in matched_exams
            if int(ex['score'] or 0) >= EXAM_PASSING_SCORE and bool(_managed_upload_path(ex['signature_path']))
        ]
        passed_only = [ex for ex in matched_exams if int(ex['score'] or 0) >= EXAM_PASSING_SCORE]
        selected_exam = (
            signed_passed[0]
            if signed_passed
            else (qualified_exams[0] if qualified_exams else (passed_only[0] if passed_only else (matched_exams[0] if matched_exams else None)))
        )

        rec['is_exam_passed'] = 1 if passed_only else 0
        rec['is_exam_signed'] = 1 if signed_passed else 0
        rec['is_exam_qualified'] = 1 if qualified_exams else 0
        rec['latest_exam_id'] = int(selected_exam['id']) if selected_exam else None
        rec['latest_exam_score'] = int(selected_exam['score']) if selected_exam and selected_exam['score'] is not None else None
        rec['latest_exam_type'] = (selected_exam['exam_type'] or '') if selected_exam else ''
        rec['latest_exam_signed_at'] = ((signed_passed[0]['signed_at'] if signed_passed else (selected_exam['signed_at'] if selected_exam else '')) or '')


def _parse_site_photo_paths(value):
    """Return the two persisted site-photo groups, tolerating legacy empty values."""
    groups = {"1": [], "2": []}
    if not value:
        return groups
    try:
        decoded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return groups
    if not isinstance(decoded, dict):
        return groups
    for group in groups:
        paths = decoded.get(group, [])
        if isinstance(paths, list):
            groups[group] = [path for path in paths if isinstance(path, str)]
    return groups


def _remove_site_photo_paths(value, requested_value):
    """Remove only paths that already belong to this record and return the removed paths."""
    groups = _parse_site_photo_paths(value)
    try:
        requested = json.loads(requested_value or '[]')
    except (TypeError, json.JSONDecodeError):
        requested = []
    requested = set(requested) if isinstance(requested, list) else set()
    removed = []
    for group, paths in groups.items():
        kept = []
        for path in paths:
            if path in requested:
                removed.append(path)
            else:
                kept.append(path)
        groups[group] = kept
    return json.dumps(groups, ensure_ascii=False), removed


async def _prepare_site_photos(photo_groups):
    """Validate uploads before mutating a record or replacing its main photo."""
    allowed_extensions = {'.jpg', '.jpeg', '.png'}
    prepared_groups = [[], []]

    for group_index, uploads in enumerate(photo_groups, start=1):
        for upload in uploads or []:
            if not upload or not upload.filename:
                continue
            if upload.content_type and not upload.content_type.startswith('image/'):
                raise HTTPException(status_code=400, detail="现场照片必须为图片文件")
            content = await _read_compressed_photo(upload, "现场照片")
            extension = os.path.splitext(upload.filename)[1].lower()
            if extension not in allowed_extensions:
                extension = '.jpg'
            prepared_groups[group_index - 1].append((extension, content))
    return prepared_groups


def _append_site_photos(record_id, prepared_groups, existing_value=None):
    """Persist already-validated site photos and return their JSON path mapping."""
    groups = _parse_site_photo_paths(existing_value)
    target_dir = os.path.join(UPLOAD_DIR, "site_photos", str(record_id))
    new_paths = []

    try:
        for group_index, photos in enumerate(prepared_groups, start=1):
            for extension, content in photos:
                os.makedirs(target_dir, exist_ok=True)
                path = os.path.join(target_dir, f"{group_index}_{uuid.uuid4().hex}{extension}").replace('\\', '/')
                with open(path, 'wb') as file:
                    file.write(content)
                new_paths.append(path)
                groups[str(group_index)].append(path)
    except Exception:
        for path in new_paths:
            try:
                os.remove(path)
            except OSError:
                pass
        raise
    return json.dumps(groups, ensure_ascii=False)


def _build_storage_cleanup_plan(cursor, start_date: str, end_date: str):
    """Collect only files owned by selected training records, without deleting yet."""
    date_filter = "substr(created_at, 1, 10) >= ? AND substr(created_at, 1, 10) <= ?"
    cursor.execute(
        f"SELECT id, id_card, photo_path, word_path, site_photo_paths FROM records WHERE {date_filter}",
        (start_date, end_date)
    )
    records = cursor.fetchall()
    cursor.execute(
        f"""
        SELECT id, photo_path, id_card_img_path FROM record_updates
        WHERE record_id IN (SELECT id FROM records WHERE {date_filter})
        """,
        (start_date, end_date)
    )
    updates = cursor.fetchall()

    file_candidates = []
    for record in records:
        file_candidates.extend([
            (record['photo_path'], 'photo'),
            (record['word_path'], 'card')
        ])
        file_candidates.extend((path, 'site_photo') for paths in _parse_site_photo_paths(record['site_photo_paths']).values() for path in paths)
    for update in updates:
        file_candidates.extend([
            (update['photo_path'], 'update_attachment'),
            (update['id_card_img_path'], 'update_attachment')
        ])

    # An ID card image is named by ID number and can be shared by multiple
    # training entries. Remove it only when no record outside this range uses it.
    id_cards = sorted({str(record['id_card']).strip() for record in records if record['id_card']})
    remaining_id_cards = set()
    if id_cards:
        placeholders = ','.join('?' for _ in id_cards)
        cursor.execute(
            f"""
            SELECT DISTINCT id_card FROM records
            WHERE id_card IN ({placeholders})
              AND NOT ({date_filter})
            """,
            tuple(id_cards) + (start_date, end_date)
        )
        remaining_id_cards = {str(row['id_card']).strip() for row in cursor.fetchall()}
    for id_card in id_cards:
        if id_card not in remaining_id_cards and validate_id_card(id_card):
            file_candidates.append((os.path.join(UPLOAD_DIR, 'idcards', f"{id_card}.png"), 'id_card'))

    files = {}
    for path, kind in file_candidates:
        managed_path = _managed_upload_path(path)
        if not managed_path:
            continue
        if managed_path not in files:
            try:
                files[managed_path] = {
                    'kind': kind,
                    'size': os.path.getsize(managed_path)
                }
            except OSError:
                pass

    kind_counts = defaultdict(int)
    for info in files.values():
        kind_counts[info['kind']] += 1
    return {
        'records': records,
        'updates': updates,
        'files': files,
        'file_counts': dict(kind_counts),
        'estimated_bytes': sum(info['size'] for info in files.values())
    }

# R4: 过滤字符串中不能用于文件名的字符（跨平台），用于导出文件命名。
_FILENAME_INVALID_CHARS = r'\/:*?"<>|'

def safe_filename_part(s: str) -> str:
    if not s:
        return ""
    return "".join(c for c in str(s) if c not in _FILENAME_INVALID_CHARS)

# 门禁/恢复导入表 CSV 的说明注释（无法读取 06.03.csv 模板时回退使用）。
_GATE_CSV_DEFAULT_COMMENTS = [
    "・ *号为必填项；,,,,,,,,,\n",
    "・ 填写数字编码代替属性值；,,,,,,,,,\n",
    "・ 使用EXCEL编辑导入文件时，请将单元格的格式修改为文本格式，避免数字文本自动转换为科学计数文本；,,,,,,,,,\n",
    ",,,,,,,,,\n",
    "1、姓名*：1～32个字符；不能包含 ' / \\: * ? \" < > | 这些特殊字符；,,,,,,,,,\n",
    "2、性别*：1（男）、2（女）、0（未知）；,,,,,,,,,\n",
    "3、组织路径*：填写从选择导入的组织名称开始，至目标组织的完整名称路径；,,,,,,,,,\n",
    "4、证件类型*：111（身份证）、414（护照）、113（户口簿）、335（驾驶证）、131（工作证）、133（学生证）、114（军官证）、990（其他）；,,,,,,,,,\n",
    "5、证件号码*：1~20个字符；只允许输入数字和字母；,,,,,,,,,\n",
    "6、工号：1~32个字符；只允许输入数字、字母和汉字；,,,,,,,,,\n",
    "7、手机号码：1-20位数字；,,,,,,,,,\n",
    "8、拼音：人员姓名拼音；,,,,,,,,,\n",
    "9、所属区域：0 ～128个字符；不能包含 ' / \\ : * ? \" < > | 这些特殊字符；,,,,,,,,,\n",
    "10、卡号：8~20个字符；只允许输入数字和大写字母。,,,,,,,,,\n"
]

def _load_gate_csv_comments() -> list:
    """优先读取 06.03.csv 模板首部说明注释，失败则使用默认注释。"""
    template_path = '06.03.csv'
    if os.path.exists(template_path):
        try:
            with open(template_path, 'r', encoding='gbk') as f:
                lines = f.readlines()
                for idx, line in enumerate(lines):
                    if '*姓名' in line:
                        return lines[:idx]
        except Exception:
            pass
    return list(_GATE_CSV_DEFAULT_COMMENTS)

def build_gate_csv(records) -> bytes:
    """根据 records（sqlite Row 列表，需含 name/gender/company/region_auth/id_card/phone）
    生成 GBK 编码的门禁导入表 CSV 字节，供下载接口复用。"""
    csv_output = io.StringIO()
    csv_output.write("".join(_load_gate_csv_comments()))
    writer = csv.writer(csv_output)
    writer.writerow(['*姓名', '*性别', '*组织路径', '*证件类型', '*证件号码', '工号', '手机号码', '拼音', '所属区域', '卡号'])
    for r in records:
        gender_code = '0'
        if r['gender'] == '男':
            gender_code = '1'
        elif r['gender'] == '女':
            gender_code = '2'
        company = r['company'] if r['company'] else ""
        region = r['region_auth'] if r['region_auth'] else ""
        org_path = f"{company}/{region}" if region else company
        writer.writerow([r['name'], gender_code, org_path, '111', r['id_card'], '', r['phone'], '', region, ''])
    csv_data = csv_output.getvalue().encode('gbk', errors='ignore')
    csv_output.close()
    return csv_data

def pack_photos_zip(records) -> bytes:
    """根据 records（需含 photo_path/name/id_card）生成照片压缩包字节，自动处理文件名净化与重名。"""
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
        added_filenames = set()
        for r in records:
            photo_path = r['photo_path']
            if not photo_path or not os.path.exists(photo_path):
                continue
            file_ext = os.path.splitext(photo_path)[1] or '.jpg'
            base_filename = f"{safe_filename_part(r['name'])}_{safe_filename_part(r['id_card'])}"
            filename = f"{base_filename}{file_ext}"
            counter = 1
            while filename in added_filenames:
                filename = f"{base_filename}_{counter}{file_ext}"
                counter += 1
            added_filenames.add(filename)
            zip_file.write(photo_path, arcname=filename)
    return zip_buffer.getvalue()

def _csv_download_response(content: bytes, filename: str):
    """生成带 UTF-8 文件名的 CSV 下载响应。"""
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename*=utf-8''{urllib.parse.quote(filename)}"}
    )

def _zip_download_response(content: bytes, filename: str):
    """生成带 UTF-8 文件名的 ZIP 下载响应。"""
    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=utf-8''{urllib.parse.quote(filename)}"}
    )

def parse_id_list(ids: str) -> list:
    """把 "1,2,3" 解析为 [1,2,3]，校验非空。"""
    if not ids:
        raise HTTPException(status_code=400, detail="请选择需要下载的记录")
    id_list = [int(x) for x in ids.split(',') if x.strip()]
    if not id_list:
        raise HTTPException(status_code=400, detail="没有勾选任何有效的人员记录")
    return id_list

def fetch_records_by_ids(cursor, id_list: list, gate_only: bool):
    """按 id 列表查询 records（含 company），gate_only=True 时仅查门禁恢复待处理记录。
    返回 (records, placeholders)。"""
    placeholders = ','.join(['?'] * len(id_list))
    where = f"r.id IN ({placeholders})"
    if gate_only:
        where += " AND r.gate_restore_status = 'pending'"
    cursor.execute(f'''
    SELECT r.*
    FROM records r
    WHERE {where}
    ORDER BY r.is_gate_downloaded ASC, r.created_at DESC
    ''', id_list)
    return cursor.fetchall(), placeholders


def get_latest_training_record(cursor, name: str, id_last6: str):
    """Return the newest training record for a verified person.

    ``records.company`` is captured at training time.  The fallback keeps
    records created before this field was introduced usable after migration.
    """
    cursor.execute('''
        SELECT r.*, COALESCE(NULLIF(r.company, ''), u.company, '') AS training_company
        FROM records r
        LEFT JOIN users u ON r.user_id = u.id
        WHERE r.name = ? AND SUBSTR(r.id_card, -6) = ?
        ORDER BY r.created_at DESC, r.id DESC
        LIMIT 1
    ''', (name, id_last6))
    return cursor.fetchone()


def get_exam_attempts(cursor, name: str, id_last6: str, exam_type: str):
    """返回考生同一科目的历次考试，跨日期、跨单位累计。

    新记录保存身份证后六位；历史记录没有该字段时，回查保留的培训记录，
    这样人员换公司后也不会绕过考试次数限制。
    """
    cursor.execute('''
        SELECT e.*
        FROM exam_records e
        WHERE e.name = ?
          AND e.exam_type = ?
          AND (
              e.id_last6 = ?
              OR (
                  (e.id_last6 IS NULL OR TRIM(e.id_last6) = '')
                  AND EXISTS (
                      SELECT 1
                      FROM records r
                      LEFT JOIN users u ON r.user_id = u.id
                      WHERE r.name = e.name
                        AND SUBSTR(r.id_card, -6) = ?
                        AND COALESCE(NULLIF(r.company, ''), u.company, '') = e.company
                  )
              )
          )
        ORDER BY CASE WHEN NULLIF(TRIM(e.signature_path), '') IS NOT NULL THEN 0 ELSE 1 END, e.created_at DESC, e.id DESC
    ''', (name, exam_type, id_last6, id_last6))
    return cursor.fetchall()

# 初始化数据库
def init_db():
    if not os.path.exists(UPLOAD_DIR):
        os.makedirs(UPLOAD_DIR)
        
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # 开启 WAL 模式以提升并发读写性能
    cursor.execute("PRAGMA journal_mode=WAL;")
    
    # 用户表
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL, -- 登录手机号/用户名
        password TEXT NOT NULL,
        real_name TEXT NOT NULL,
        company TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', -- pending, approved, rejected
        role TEXT NOT NULL DEFAULT 'user' -- user, admin
    )
    ''')
    
    # 录入信息表
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        photo_path TEXT,
        name TEXT,
        nation TEXT,
        id_card TEXT,
        phone TEXT,
        address TEXT,
        job TEXT,
        education TEXT,
        region_auth TEXT,
        gender TEXT,
        age INTEGER,
        company TEXT DEFAULT '',
        remark TEXT DEFAULT '',
        exam_project TEXT DEFAULT '',
        certificate_work_item TEXT DEFAULT '',
        certificate_expiry TEXT DEFAULT '',
        welder_code TEXT DEFAULT '',
        team TEXT DEFAULT '',
        exit_date TEXT DEFAULT '',
        certificate_path TEXT DEFAULT '',
        certificate_issuer TEXT DEFAULT '',
        certificate_issued_at TEXT DEFAULT '',
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(user_id) REFERENCES users(id)
    )
    ''')
    
    cursor.execute('CREATE TABLE IF NOT EXISTS ocr_upload_owners (path TEXT PRIMARY KEY, user_id INTEGER NOT NULL)')
    cursor.execute('CREATE TABLE IF NOT EXISTS ocr_task_owners (task_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL)')

    # 新数据库只能通过环境变量设置初始管理员密码，禁止内置默认密码。
    cursor.execute("SELECT * FROM users WHERE username = 'admin'")
    if not cursor.fetchone():
        initial_password = os.environ.get('HANGONG_INITIAL_ADMIN_PASSWORD', '')
        if len(initial_password) < 12 or initial_password in ('admin123', 'admin1234'):
            conn.close()
            raise RuntimeError('首次初始化需要设置至少12位的 HANGONG_INITIAL_ADMIN_PASSWORD')
        cursor.execute(
            "INSERT INTO users (username, password, real_name, company, status, role) VALUES (?, ?, ?, ?, ?, ?)",
            ('admin', encrypt_pwd(initial_password), '系统管理员', '管理部', 'approved', 'admin')
        )
        
    # 检测并为 records 表添加 is_gate_downloaded 列自愈逻辑
    try:
        cursor.execute("ALTER TABLE records ADD COLUMN is_gate_downloaded INTEGER DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # 检测并为 records 表添加 gate_restore_status 列自愈逻辑
    try:
        cursor.execute("ALTER TABLE records ADD COLUMN gate_restore_status TEXT DEFAULT NULL")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # 检测并为 records 表添加 is_restore_downloaded 列自愈逻辑
    try:
        cursor.execute("ALTER TABLE records ADD COLUMN is_restore_downloaded INTEGER DEFAULT 0")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # 检测并为 records 表添加 word_path 列自愈逻辑
    try:
        cursor.execute("ALTER TABLE records ADD COLUMN word_path TEXT DEFAULT NULL")
        conn.commit()
    except sqlite3.OperationalError:
        pass

    # Preserve the company that applied to each training entry.  It must not
    # change when the recorder later moves to another company.
    try:
        cursor.execute("ALTER TABLE records ADD COLUMN company TEXT DEFAULT ''")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE records ADD COLUMN remark TEXT DEFAULT ''")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE records ADD COLUMN site_photo_paths TEXT DEFAULT ''")
        conn.commit()
    except sqlite3.OperationalError:
        pass
    for column in ('exam_project', 'certificate_work_item', 'certificate_expiry', 'welder_code', 'team', 'exit_date', 'certificate_path', 'certificate_issuer', 'certificate_issued_at'):
        try:
            cursor.execute(f"ALTER TABLE records ADD COLUMN {column} TEXT DEFAULT ''")
            conn.commit()
        except sqlite3.OperationalError:
            pass
    cursor.execute('''
        UPDATE records
        SET company = COALESCE(
            NULLIF(company, ''),
            (SELECT users.company FROM users WHERE users.id = records.user_id),
            ''
        )
        WHERE company IS NULL OR TRIM(company) = ''
    ''')
    
    # 答题记录表
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS exam_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        company TEXT NOT NULL,
        id_last6 TEXT DEFAULT '',
        exam_type TEXT NOT NULL,
        score INTEGER NOT NULL,
        answered_count INTEGER NOT NULL,
        correct_count INTEGER NOT NULL,
        duration TEXT NOT NULL,
        started_at DATETIME DEFAULT NULL,
        signature_path TEXT DEFAULT NULL,
        signed_at DATETIME DEFAULT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )
    ''')
    try:
        cursor.execute("ALTER TABLE exam_records ADD COLUMN id_last6 TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE exam_records ADD COLUMN started_at DATETIME DEFAULT NULL")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE exam_records ADD COLUMN signature_path TEXT DEFAULT NULL")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE exam_records ADD COLUMN signed_at DATETIME DEFAULT NULL")
    except sqlite3.OperationalError:
        pass
    
    # 答题详情表
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS exam_details (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        exam_record_id INTEGER NOT NULL,
        question TEXT NOT NULL,
        question_type TEXT DEFAULT '判断题',
        options_json TEXT DEFAULT '{}',
        user_answer TEXT NOT NULL,
        correct_answer TEXT NOT NULL,
        is_correct INTEGER NOT NULL DEFAULT 0,
        FOREIGN KEY(exam_record_id) REFERENCES exam_records(id)
    )
    ''')
    for column, definition in (
        ("question_type", "TEXT DEFAULT '判断题'"),
        ("options_json", "TEXT DEFAULT '{}'"),
    ):
        try:
            cursor.execute(f"ALTER TABLE exam_details ADD COLUMN {column} {definition}")
        except sqlite3.OperationalError:
            pass
    # 系统配置表
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS configs (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    ''')
    cursor.execute("INSERT OR IGNORE INTO configs (key, value) VALUES ('exam_start_time', '08:00:00')")
    cursor.execute("INSERT OR IGNORE INTO configs (key, value) VALUES ('exam_end_time', '12:00:00')")
    cursor.execute("INSERT OR IGNORE INTO configs (key, value) VALUES ('regions', '三元肥,尿素塔')")
        
    # 答题审批表
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS exam_approvals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        id_last6 TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        company TEXT DEFAULT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_exam_approvals_status ON exam_approvals (status)")

    # 建立索引以优化检索和排序性能
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_records_name ON records (name)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_records_created_at ON records (created_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_records_company ON records (company)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_records_id_card_created_at ON records (id_card, created_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_exam_records_created_at ON exam_records (created_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_exam_records_name ON exam_records (name)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_exam_records_company ON exam_records (company)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_exam_records_identity ON exam_records (name, id_last6, exam_type, score)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_company ON users (company)")

    # 焊接技能实操考试记录：一场考试可留存多张过程照片。
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS welding_skill_exams (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        record_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        result TEXT NOT NULL,
        defect_issues TEXT DEFAULT '',
        photo_paths TEXT NOT NULL DEFAULT '[]',
        ndt_required INTEGER NOT NULL DEFAULT 0,
        ndt_status TEXT NOT NULL DEFAULT '',
        ndt_photo_paths TEXT NOT NULL DEFAULT '[]',
        ndt_attempt_count INTEGER NOT NULL DEFAULT 0,
        is_terminated INTEGER NOT NULL DEFAULT 0,
        cancel_reason TEXT NOT NULL DEFAULT '',
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(record_id) REFERENCES records(id),
        FOREIGN KEY(user_id) REFERENCES users(id)
    )
    ''')
    for column, definition in (
        ('ndt_required', 'INTEGER NOT NULL DEFAULT 0'),
        ('ndt_status', "TEXT NOT NULL DEFAULT ''"),
        ('ndt_photo_paths', "TEXT NOT NULL DEFAULT '[]'"),
        ('ndt_attempt_count', 'INTEGER NOT NULL DEFAULT 0'),
        ('is_terminated', 'INTEGER NOT NULL DEFAULT 0'),
        ('cancel_reason', "TEXT NOT NULL DEFAULT ''"),
    ):
        try:
            cursor.execute(f"ALTER TABLE welding_skill_exams ADD COLUMN {column} {definition}")
        except sqlite3.OperationalError:
            pass
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_welding_skill_exams_record ON welding_skill_exams (record_id, created_at)")
    # 自愈历史考核数据：
    # 1) 考核次数已达 2 次且不合格的记录标记为已终止
    # 2) 旧版探伤不合格（ndt_attempt_count = 0）或 2026-11-06 改版前的不合格记录标记为已终止
    cursor.execute('''
        UPDATE welding_skill_exams
        SET is_terminated = 1
        WHERE is_terminated = 0
          AND (result = 'unqualified' OR ndt_status = 'unqualified')
          AND (
              (SELECT COUNT(*) FROM welding_skill_exams w2 WHERE w2.record_id = welding_skill_exams.record_id) >= 2
              OR (ndt_status = 'unqualified' AND COALESCE(ndt_attempt_count, 0) = 0)
              OR created_at < '2026-11-06 00:00:00'
          )
    ''')
    conn.commit()
    
    # 自愈逻辑：给 users 增加 is_deleted 和 created_at 字段。
    # SQLite 不支持通过 ALTER TABLE 为已有表新增 CURRENT_TIMESTAMP 默认值，
    # 因而 created_at 必须作为普通字段补充；新注册接口会显式写入北京时间。
    try:
        cursor.execute("ALTER TABLE users ADD COLUMN is_deleted INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE users ADD COLUMN created_at DATETIME")
    except sqlite3.OperationalError:
        pass

    # 人员信息修改申请表
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS record_updates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        record_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        nation TEXT NOT NULL,
        id_card TEXT NOT NULL,
        phone TEXT NOT NULL,
        address TEXT NOT NULL,
        job TEXT NOT NULL,
        education TEXT NOT NULL,
        region_auth TEXT,
        remark TEXT DEFAULT '',
        exam_project TEXT DEFAULT '',
        certificate_work_item TEXT DEFAULT '',
        certificate_expiry TEXT DEFAULT '',
        welder_code TEXT DEFAULT '',
        team TEXT DEFAULT '',
        photo_path TEXT,
        id_card_img_path TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(record_id) REFERENCES records(id),
        FOREIGN KEY(user_id) REFERENCES users(id)
    )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_record_updates_status ON record_updates (status)")
    try:
        cursor.execute("ALTER TABLE record_updates ADD COLUMN remark TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    for column in ('exam_project', 'certificate_work_item', 'certificate_expiry', 'welder_code', 'team'):
        try:
            cursor.execute(f"ALTER TABLE record_updates ADD COLUMN {column} TEXT DEFAULT ''")
        except sqlite3.OperationalError:
            pass
    
    # 历史数据时区迁移自愈逻辑（将原本依赖 SQLite DEFAULT CURRENT_TIMESTAMP 存入的 UTC 时间迁移至北京时间 +8 小时，仅迁移一次）
    cursor.execute("SELECT value FROM configs WHERE key = 'timezone_fixed'")
    row = cursor.fetchone()
    if not row or row[0] != 'true':
        try:
            cursor.execute("UPDATE records SET created_at = datetime(created_at, '+8 hours') WHERE created_at IS NOT NULL")
            cursor.execute("UPDATE exam_records SET created_at = datetime(created_at, '+8 hours') WHERE created_at IS NOT NULL")
            cursor.execute("INSERT OR REPLACE INTO configs (key, value) VALUES ('timezone_fixed', 'true')")
            print("Successfully migrated historical records timezone from UTC to UTC+8")
        except Exception as e:
            print(f"Failed to migrate timezone: {e}")
            
    conn.commit()
    conn.close()

init_db()
# 预先加载并常驻 OCR 模型，防止首笔请求慢
if OCR_AVAILABLE:
    try:
        from ocr_handler import init_ppocrv6
        init_ppocrv6()
    except Exception as e:
        print(f"[Warning] Startup preloading OCR model failed: {e}")
    


app = FastAPI(title="培训信息录入系统")
# Uvicorn 原始访问日志包含完整 URL，历史客户端可能仍在查询参数中传 token。
# 保留下方已脱敏的应用日志，禁止原始访问日志泄漏会话凭据。
logging.getLogger('uvicorn.access').disabled = True

# S2: CORS 来源限制，默认通配符兼容现有部署，生产环境通过环境变量 PEIXUN_CORS_ORIGINS 配置白名单
_allowed_origins = os.environ.get("PEIXUN_CORS_ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in _allowed_origins],
    allow_credentials=False,  # 系统通过 Header 传 Token，无需 cookie 凭证
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["*"],
)

@app.middleware("http")
async def log_requests(request, call_next):
    start_time = time.time()
    response = await call_next(request)
    duration = time.time() - start_time
    # S4: 脱敏 query_params 中的 token/authorization，避免凭证泄露到日志文件
    safe_qp = ""
    if request.query_params:
        safe_items = []
        for k, v in request.query_params.multi_items():
            if k.lower() in ("token", "authorization"):
                safe_items.append(f"{k}=***")
            else:
                safe_items.append(f"{k}={v}")
        safe_qp = "&".join(safe_items)
    print(f"DEBUG_REQ: {request.method} {request.url.path} {safe_qp} - Status: {response.status_code} - Duration: {duration:.2f}s")
    sys.stdout.flush()
    return response

def _can_read_upload(user, path):
    """按历史列表的单位共享规则限定上传文件，未归属的文件不得被普通用户读取。"""
    if user['role'] == 'admin':
        return True
    parts = path.split('/')
    company = (user['company'] or '').strip()
    scope = "COALESCE(NULLIF(TRIM(r.company), ''), u.company, '') = ?" if company else 'r.user_id = ?'
    principal = company or user['id']
    with get_db() as conn:
        cursor = conn.cursor()
        base = 'SELECT r.id FROM records r LEFT JOIN users u ON r.user_id=u.id WHERE ' + scope + ' AND '
        if len(parts) == 3 and parts[1] == 'idcards' and parts[2].endswith('.png'):
            return cursor.execute(base + 'r.id_card = ?', (principal, parts[2][:-4])).fetchone() is not None
        if len(parts) >= 4 and parts[1] in ('site_photos', 'welding_skill_exams') and parts[2].isdigit():
            return cursor.execute(base + 'r.id = ?', (principal, int(parts[2]))).fetchone() is not None
        if len(parts) == 2:
            return cursor.execute(base + "(REPLACE(r.photo_path, CHAR(92), '/') = ? OR EXISTS (SELECT 1 FROM record_updates ru WHERE ru.record_id = r.id AND REPLACE(ru.photo_path, CHAR(92), '/') = ?))", (principal, path, path)).fetchone() is not None
        if len(parts) == 3 and parts[1] == 'temp_ids':
            return cursor.execute('SELECT 1 FROM ocr_upload_owners WHERE path = ? AND user_id = ?', (path, user['id'])).fetchone() is not None
        if len(parts) == 3 and parts[1] == 'cards':
            return cursor.execute(base + "(REPLACE(r.word_path, CHAR(92), '/') = ? OR REPLACE(r.certificate_path, CHAR(92), '/') = ?)", (principal, path, path)).fetchone() is not None
        return False


# 所有上传资源都必须检查真实账号与单位权限，而非只验证 token 签名。
@app.middleware("http")
async def protect_uploads(request, call_next):
    path = request.url.path
    if path == '/uploads' or path.startswith('/uploads/'):
        headers = {'Cache-Control': 'private, no-store', 'Cross-Origin-Resource-Policy': 'same-origin', 'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff'}
        token = request.headers.get('authorization') or request.query_params.get('token')
        try:
            user = await run_in_threadpool(_resolve_user_from_token_or_header, token)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={'detail': '未授权访问该资源'}, headers=headers)
        relative_path = path.lstrip('/')
        if any(p in ('', '.', '..') for p in relative_path.split('/')) or '\\' in relative_path or not await run_in_threadpool(_can_read_upload, user, relative_path):
            return JSONResponse(status_code=403, content={'detail': '无权访问该资源'}, headers=headers)
        response = await call_next(request)
        response.headers.update(headers)
        return response
    response = await call_next(request)
    response.headers.setdefault('Referrer-Policy', 'no-referrer')
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    return response

# 身份证解析逻辑
def parse_id_card(id_card_num):
    if not id_card_num or len(id_card_num) != 18:
        return "未知", 0
    try:
        birth_year_str = id_card_num[6:10]
        birth_year = int(birth_year_str)
        # 获取当前年份
        current_year = datetime.now().year
        age = current_year - birth_year
        
        gender_digit = int(id_card_num[16])
        gender = "男" if gender_digit % 2 != 0 else "女"
        return gender, age
    except Exception:
        return "未知", 0

# 鉴权依赖
def get_current_user(authorization: str = Header(None)):
    if not authorization:
        raise HTTPException(status_code=401, detail="请重新登录")

    token_info = verify_token(authorization)
    if not token_info:
        raise HTTPException(status_code=401, detail="请重新登录")
    
    try:
        user_id = token_info["id"]
        username = token_info["username"]
        
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE id = ? AND username = ?", (user_id, username))
        user = cursor.fetchone()
        conn.close()
        
        if not user:
            raise HTTPException(status_code=401, detail="请重新登录")

        if user['status'] != 'approved':
            raise HTTPException(status_code=403, detail="账号尚未被审批通过，请耐心等待")

        return user
    except HTTPException:
        raise  # L1: 保留上面主动抛出的具体错误信息（如"账号尚未审批"），不被通用异常吞掉
    except Exception:
        raise HTTPException(status_code=401, detail="请重新登录")

def get_admin_user(current_user = Depends(get_current_user)):
    if current_user['role'] != 'admin':
        raise HTTPException(status_code=403, detail="无管理员权限")
    return current_user

# ---------------- API 接口 ----------------

@app.post("/api/save_ppt")
def save_ppt(html_content: str = Form(...), admin = Depends(get_admin_user)):
    # S1: 该接口可直接覆盖 static/ppt.html 内容，必须限定管理员，避免匿名篡改/XSS。
    try:
        static_dir = os.path.abspath("static")
        ppt_path = os.path.abspath(os.path.join(static_dir, "ppt.html"))
        with open(ppt_path, "w", encoding="utf-8") as f:
            f.write(html_content)
        return {"code": 200, "message": "保存成功！"}
    except Exception as e:
        print(f"[Error] save_ppt 失败: {e}")
        raise HTTPException(status_code=500, detail="保存失败")

@app.post("/api/register")
def register(username: str = Form(...), password: str = Form(...), real_name: str = Form(...), company: str = Form(...)):
    if not real_name.strip():
        raise HTTPException(status_code=400, detail="真实姓名不能为空")
    if not username.strip():
        raise HTTPException(status_code=400, detail="联系电话/用户名不能为空")
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    try:
        try:
            now_str = beijing_now().strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute(
                "INSERT INTO users (username, password, real_name, company, status, role, created_at) VALUES (?, ?, ?, ?, 'pending', 'user', ?)",
                (username.strip(), encrypt_pwd(password.strip()), real_name.strip(), company.strip(), now_str)
            )
        except sqlite3.OperationalError as e:
            if "no column named created_at" in str(e):
                cursor.execute(
                    "INSERT INTO users (username, password, real_name, company, status, role) VALUES (?, ?, ?, ?, 'pending', 'user')",
                    (username.strip(), encrypt_pwd(password.strip()), real_name.strip(), company.strip())
                )
            else:
                raise e
        conn.commit()
        return {"code": 200, "message": "注册成功，请等待管理员审批！"}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="该账号（电话）已存在，请直接登录")
    finally:
        conn.close()

_login_attempts = {}
_login_attempts_lock = Lock()


def _limit_login(client_ip, username):
    now = time.monotonic()
    key = (client_ip, username)
    with _login_attempts_lock:
        if len(_login_attempts) >= 2048:
            for old_key, attempts in list(_login_attempts.items()):
                if not attempts or now - attempts[-1] >= 900:
                    _login_attempts.pop(old_key, None)
            if len(_login_attempts) >= 4096 and key not in _login_attempts:
                raise HTTPException(status_code=429, detail='登录请求过多，请稍后再试')
        attempts = [t for t in _login_attempts.get(key, []) if now - t < 900]
        if len(attempts) >= 10:
            raise HTTPException(status_code=429, detail='登录尝试过多，请15分钟后重试')
        _login_attempts[key] = attempts + [now]


@app.post("/api/login")
def login(request: Request, username: str = Form(...), password: str = Form(...), remember: str = Form("false")):
    client_ip = request.client.host if request.client else "unknown"
    ua = request.headers.get("user-agent", "unknown")
    
    # 清理输入的前后空格，防止用户复制时带入不可见字符，与注册行为保持一致
    username_clean = username.strip()
    password_clean = password.strip()
    _limit_login(client_ip, username_clean)
    
    # S7: 日志不再记录用户名明文，仅记录 IP 便于排查
    print(f"[Login] 尝试登录 (IP={client_ip})")
    sys.stdout.flush()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM users WHERE username = ?", (username_clean,))
    user = cursor.fetchone()

    if not user:
        print(f"[Login] 登录失败: 用户不存在 (IP={client_ip})")
        sys.stdout.flush()
        conn.close()
        raise HTTPException(status_code=400, detail="用户名或密码错误")

    if not verify_pwd(password_clean, user['password']):
        print(f"[Login] 登录失败: 密码不匹配 (IP={client_ip})")
        sys.stdout.flush()
        conn.close()
        raise HTTPException(status_code=400, detail="用户名或密码错误")

    with _login_attempts_lock:
        _login_attempts.pop((client_ip, username_clean), None)

    # 旧密码哈希在成功登录后平滑升级，不要求现有用户重新设置密码。
    if not user['password'].startswith('scrypt$'):
        try:
            cursor.execute("UPDATE users SET password = ? WHERE id = ? AND password = ?", (encrypt_pwd(password_clean), user['id'], user['password']))
            conn.commit()
        except Exception:
            pass

    conn.close()

    if user['status'] == 'pending':
        return {"code": 300, "message": "您的注册申请正在审批中，暂无法登录。"}

    if user['status'] == 'rejected':
        return {"code": 301, "message": "您的注册申请已被拒绝，请重新注册或联系管理员。"}

    if user['status'] == 'disabled':
        return {"code": 302, "message": "该账号已被管理员停用，请联系管理员处理。"}

    # 勾选"保持登录"签发 30 天 token；不勾选签发 1 天 token
    # （前端在不勾选时使用 sessionStorage，关闭浏览器即清除，实现"关闭浏览器失效"）
    remember_flag = str(remember).strip().lower() in ("true", "1", "yes", "on")
    expire_seconds = 30 * 24 * 3600 if remember_flag else 1 * 24 * 3600
    token = generate_token(user['id'], user['role'], user['username'], expire_seconds)
    return {
        "code": 200,
        "message": "登录成功",
        "data": {
            "token": token,
            "role": user['role'],
            "username": user['username'],
            "real_name": user['real_name'],
            "company": user['company']
        }
    }

# 获取当前用户状态
@app.get("/api/user/status")
def user_status(current_user = Depends(get_current_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    # 额外去 records 表查询该用户最近提交的一条数据以用于回填（民族、常住地址、工种、学历、区域权限）
    cursor.execute('''
    SELECT nation, address, job, education, region_auth 
    FROM records 
    WHERE user_id = ? 
    ORDER BY id DESC LIMIT 1
    ''', (current_user['id'],))
    last_record = cursor.fetchone()
    conn.close()
    
    saved_data = {}
    if last_record:
        saved_data = {
            "nation": last_record["nation"],
            "address": last_record["address"],
            "job": last_record["job"],
            "education": last_record["education"],
            "region_auth": last_record["region_auth"]
        }
    else:
        # 如果是首次录入（没有历史记录），则为空
        saved_data = {
            "nation": "",
            "address": "",
            "job": "",
            "education": "",
            "region_auth": ""
        }

    return {
        "code": 200,
        "data": {
            "id": current_user["id"],
            "username": current_user["username"],
            "real_name": current_user["real_name"],
            "company": current_user["company"],
            "status": current_user["status"],
            "role": current_user["role"],
            "saved_fields": saved_data
        }
    }

# 获取待审批用户列表（仅管理员）
# 获取所有注册普通用户列表（包括 pending, approved, rejected，仅管理员）
@app.get("/api/admin/pending")
def get_pending_users(admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    try:
        cursor.execute('''
            SELECT u.id, u.username, u.real_name, u.company, u.status, u.created_at,
                   (SELECT MIN(r.created_at) FROM records r WHERE r.user_id = u.id) AS first_record_at
            FROM users u
            WHERE u.role != 'admin' AND u.is_deleted = 0
            ORDER BY u.id DESC
        ''')
        users = [dict(row) for row in cursor.fetchall()]
    except sqlite3.OperationalError:
        try:
            cursor.execute("SELECT id, username, real_name, company, status FROM users WHERE role != 'admin' AND is_deleted = 0 ORDER BY id DESC")
            users = [dict(row) for row in cursor.fetchall()]
        except sqlite3.OperationalError:
            cursor.execute("SELECT id, username, real_name, company, status FROM users WHERE role != 'admin' ORDER BY id DESC")
            users = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return {"code": 200, "data": users}

# 审批操作（仅管理员）
@app.post("/api/admin/approve")
def approve_user(user_id: int = Form(...), action: str = Form(...), admin = Depends(get_admin_user)):
    if action not in ['approved', 'rejected']:
        raise HTTPException(status_code=400, detail="非法审批操作")
        
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET status = ? WHERE id = ?", (action, user_id))
    conn.commit()
    conn.close()
    return {"code": 200, "message": "审批成功"}

# 删除注册用户（仅管理员，物理删除以防再度登录）
@app.post("/api/admin/user/delete")
def delete_user(user_id: int = Form(...), admin = Depends(get_admin_user)):
    _require_primary_admin(admin)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # 安全检查，防止删除管理员
    cursor.execute("SELECT role FROM users WHERE id = ?", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        raise HTTPException(status_code=404, detail="用户不存在")
    if user[0] == 'admin':
        conn.close()
        raise HTTPException(status_code=400, detail="无权删除管理员账户")
        
    cursor.execute("UPDATE users SET is_deleted = 1, username = username || '_deleted_' || id WHERE id = ?", (user_id,))
    conn.commit()
    conn.close()
    return {"code": 200, "message": "用户删除成功（已标记为已删除）"}

# 停用/启用注册用户（仅管理员）。停用只改变登录状态，不会删除或改写该用户过去录入的培训记录。
@app.post("/api/admin/user/status")
def set_user_status(
    user_id: int = Form(...),
    status: str = Form(...),
    admin = Depends(get_admin_user)
):
    _require_primary_admin(admin)
    if status not in ('approved', 'disabled'):
        raise HTTPException(status_code=400, detail="不支持的账号状态")

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT role, is_deleted FROM users WHERE id = ?", (user_id,))
        user = cursor.fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="用户不存在")
        if user[0] == 'admin':
            raise HTTPException(status_code=400, detail="不能停用管理员账户")
        if user[1] == 1:
            raise HTTPException(status_code=400, detail="已删除的用户不能修改状态")

        cursor.execute("UPDATE users SET status = ? WHERE id = ?", (status, user_id))
        conn.commit()
        return {
            "code": 200,
            "message": "账号已停用，历史培训记录保持不变" if status == 'disabled' else "账号已启用"
        }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[Error] 更新注册用户状态失败: {e}")
        raise HTTPException(status_code=500, detail="更新账号状态失败")
    finally:
        conn.close()

# 删除培训人员记录（仅管理员，物理删除关联照片）
@app.post("/api/admin/record/delete")
def delete_record(record_id: int = Form(...), admin = Depends(get_admin_user)):
    _require_primary_admin(admin)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # 1. 获取照片路径，以便随后进行物理删除
    cursor.execute("SELECT photo_path, site_photo_paths FROM records WHERE id = ?", (record_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="该人员记录不存在")
        
    photo_path = row[0]
    site_photo_paths = _parse_site_photo_paths(row[1])
    
    # 2. 从数据库删除记录
    cursor.execute("DELETE FROM records WHERE id = ?", (record_id,))
    conn.commit()
    conn.close()
    
    # 3. 物理删除照片文件
    if photo_path and os.path.exists(photo_path):
        try:
            os.remove(photo_path)
        except Exception:
            pass
    for paths in site_photo_paths.values():
        for path in paths:
            managed_path = _managed_upload_path(path)
            if managed_path:
                try:
                    os.remove(managed_path)
                except Exception:
                    pass
            
    return {"code": 200, "message": "记录删除成功"}


# 管理员修改普通用户信息（仅管理员）
@app.post("/api/admin/user/update")
def admin_update_user(
    user_id: int = Form(...),
    username: str = Form(...),
    real_name: str = Form(...),
    company: str = Form(...),
    password: str = Form(None),
    admin = Depends(get_admin_user)
):
    _require_primary_admin(admin)
    username = username.strip()
    real_name = real_name.strip()
    company = company.strip()
    
    if not username:
        raise HTTPException(status_code=400, detail="申请账号（电话）不能为空")
    if not real_name:
        raise HTTPException(status_code=400, detail="真实姓名不能为空")
    if not company:
        raise HTTPException(status_code=400, detail="工作单位不能为空")
        
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    try:
        # 安全检查，防止把管理员账户改成别人的普通账号，或者改动管理员名字
        cursor.execute("SELECT role FROM users WHERE id = ?", (user_id,))
        user = cursor.fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="该用户不存在")
        if user[0] == 'admin':
            raise HTTPException(status_code=400, detail="无权修改系统管理员账号")
            
        # 查重
        cursor.execute("SELECT id FROM users WHERE username = ? AND id != ?", (username, user_id))
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail="该账号（电话）已被其他用户使用")
            
        # 更新数据
        if password and password.strip():
            cursor.execute(
                "UPDATE users SET username = ?, real_name = ?, company = ?, password = ? WHERE id = ?",
                (username, real_name, company, encrypt_pwd(password.strip()), user_id)
            )
        else:
            cursor.execute(
                "UPDATE users SET username = ?, real_name = ?, company = ? WHERE id = ?",
                (username, real_name, company, user_id)
            )
        conn.commit()
        return {"code": 200, "message": "用户信息修改成功！"}
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        print(f"[Error] 管理员更新用户失败: {e}")
        raise HTTPException(status_code=500, detail="用户信息更新失败")
    finally:
        conn.close()

# 管理员快速修改培训人员的区域权限
@app.post("/api/admin/record/update_region")
def admin_update_region(
    record_id: int = Form(...),
    region_auth: str = Form(...),
    admin = Depends(get_admin_user)
):
    if not region_auth.strip():
        raise HTTPException(status_code=400, detail="区域权限不能为空")
        
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # 检查记录是否存在
    cursor.execute("SELECT id FROM records WHERE id = ?", (record_id,))
    if not cursor.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="记录不存在")
        
    cursor.execute("UPDATE records SET region_auth = ? WHERE id = ?", (region_auth.strip(), record_id))
    conn.commit()
    conn.close()
    return {"code": 200, "message": "区域权限更改成功"}

def _register_ocr_crop(result, user_id):
    path = (result or {}).get('temp_id_card_img')
    if path and safe_temp_id_path(path):
        with get_db() as conn:
            conn.execute('INSERT OR IGNORE INTO ocr_upload_owners (path, user_id) VALUES (?, ?)', (path.replace('\\', '/'), user_id))
            conn.commit()


@app.post("/api/ocr_idcard")
async def api_ocr_idcard(file: UploadFile = File(...), current_user = Depends(get_current_user)):
    temp_ids_dir = "uploads/temp_ids"
    os.makedirs(temp_ids_dir, exist_ok=True)
    
    # S6: 扩展名白名单校验
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ['.jpg', '.jpeg', '.png', '.bmp']:
        ext = '.jpg'
    temp_path = os.path.join(temp_ids_dir, f"ocr_raw_{uuid.uuid4().hex}{ext}").replace('\\', '/')
    try:
        MAX_OCR_FILE_SIZE = MAX_UPLOAD_PHOTO_BYTES
        content = await file.read(MAX_OCR_FILE_SIZE + 1)
        if len(content) > MAX_OCR_FILE_SIZE:
            raise HTTPException(status_code=400, detail="身份证照片请先压缩至 300KB 以内")

        with open(temp_path, "wb") as f:
            f.write(content)
            
        try:
            # 仅在 Redis 与至少一个 OCR worker 都可用时投递，避免结果后端长时间重连。
            from redis import Redis
            from app.celery_app import celery_app
            from app.tasks import ocr_idcard_task

            Redis.from_url(REDIS_URL, socket_connect_timeout=0.3, socket_timeout=0.3).ping()
            if not celery_app.control.ping(timeout=0.5):
                raise RuntimeError("没有可用的 OCR worker")
            task = ocr_idcard_task.delay(temp_path)
            result = task.get(timeout=15, interval=0.1)
        except Exception as celery_err:
            print(f"[OCR-Fallback] 队列不可用，立即启用本地识别: {celery_err}")
            # 降级：直接在主线程中调用原有的 OCR 处理逻辑
            result = ocr_idcard_process(temp_path)
            
        if os.path.exists(temp_path):
            try: os.remove(temp_path)
            except: pass
            
        if result and "id_number" in result and "id_card" not in result:
            result["id_card"] = result["id_number"]
            
        _register_ocr_crop(result, current_user['id'])
        return {"code": 200, **result}
    except HTTPException:
        if os.path.exists(temp_path):
            try: os.remove(temp_path)
            except: pass
        raise
    except Exception as e:
        if os.path.exists(temp_path):
            try: os.remove(temp_path)
            except: pass
        print(f"[Error] OCR 识别失败: {e}")
        raise HTTPException(status_code=500, detail="身份证识别失败，请重试或手动输入")

# 新接口一：提交异步 OCR 任务
@app.post("/idcard/ocr")
async def submit_ocr_task(file: UploadFile = File(...), current_user = Depends(get_current_user)):
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ['.jpg', '.jpeg', '.png', '.bmp']:
        raise HTTPException(status_code=400, detail="Unsupported image format. Allowed: jpg, jpeg, png, bmp")
        
    temp_ids_dir = "uploads/temp_ids"
    os.makedirs(temp_ids_dir, exist_ok=True)
    temp_filename = f"ocr_raw_{uuid.uuid4().hex}{ext}"
    temp_path = os.path.join(temp_ids_dir, temp_filename).replace('\\', '/')
    
    try:
        MAX_OCR_FILE_SIZE = MAX_UPLOAD_PHOTO_BYTES
        content = await file.read(MAX_OCR_FILE_SIZE + 1)
        if len(content) > MAX_OCR_FILE_SIZE:
            raise HTTPException(status_code=400, detail="身份证照片请先压缩至 300KB 以内")

        with open(temp_path, "wb") as f:
            f.write(content)
            
        from app.tasks import ocr_idcard_task
        task = ocr_idcard_task.delay(temp_path)
        with get_db() as conn:
            conn.execute('INSERT INTO ocr_task_owners (task_id, user_id) VALUES (?, ?)', (task.id, current_user['id']))
            conn.commit()
        return {"task_id": task.id}
    except HTTPException:
        if os.path.exists(temp_path):
            try: os.remove(temp_path)
            except: pass
        raise
    except Exception as e:
        if os.path.exists(temp_path):
            try: os.remove(temp_path)
            except: pass
        print(f"[Error] OCR task submit failed: {e}")
        raise HTTPException(status_code=500, detail="图片处理失败，请重试")

# 新接口二：查询异步 OCR 任务结果
@app.get("/idcard/result/{task_id}")
async def get_ocr_result(task_id: str, current_user = Depends(get_current_user)):
    with get_db() as conn:
        if not conn.execute('SELECT 1 FROM ocr_task_owners WHERE task_id = ? AND user_id = ?', (task_id, current_user['id'])).fetchone():
            raise HTTPException(status_code=404, detail='识别任务不存在')
    from celery.result import AsyncResult
    from app.celery_app import celery_app
    res = AsyncResult(task_id, app=celery_app)
    
    if res.status == 'SUCCESS':
        _register_ocr_crop(res.result, current_user['id'])
        return {
            "status": "success",
            "data": res.result
        }
    elif res.status in ['PENDING', 'RECEIVED', 'STARTED', 'RETRY']:
        return {
            "status": "pending"
        }
    else:
        return {
            "status": "failed",
            "error": str(res.result) if res.result else "Unknown task execution failure"
        }

@app.get("/api/record/download_word/{record_id}")
def download_word(record_id: int, token: str = None, authorization: str = Header(None)):
    user_info = _resolve_user_from_token_or_header(token, authorization)
        
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    requester_company = ''
    if user_info['role'] != 'admin':
        cursor.execute("SELECT company FROM users WHERE id = ?", (user_info['id'],))
        requester = cursor.fetchone()
        requester_company = ((requester['company'] if requester else '') or '').strip()
        if not requester_company:
            conn.close()
            raise HTTPException(status_code=403, detail="账号未设置单位，无法查看单位共享资料")
    
    if user_info['role'] == 'admin':
        cursor.execute("""
            SELECT r.*, COALESCE(NULLIF(r.company, ''), u.company, '') AS training_company
            FROM records r 
            LEFT JOIN users u ON r.user_id = u.id 
            WHERE r.id = ?
        """, (record_id,))
    else:
        cursor.execute("""
            SELECT r.*, COALESCE(NULLIF(r.company, ''), u.company, '') AS training_company
            FROM records r 
            LEFT JOIN users u ON r.user_id = u.id 
            WHERE r.id = ?
              AND COALESCE(NULLIF(TRIM(r.company), ''), u.company, '') = ?
        """, (record_id, requester_company))
        
    row = cursor.fetchone()
    conn.close()
    
    if not row:
        raise HTTPException(status_code=404, detail="登记卡未找到或您无权查看")
        
    # 无论何时，如果身份证裁剪图存在，则在下载时重新实时生成 Word 文件，以保持日期为当前下载日期，且同步所有最新文字修改
    word_path = row['word_path']
    id_card = row['id_card']
    idcard_save_dir = "uploads/idcards"
    perm_id_img_path = os.path.join(idcard_save_dir, f"{id_card}.png").replace('\\', '/')
    
    if id_card and os.path.exists(perm_id_img_path):
        try:
            record_data = {
                "姓名": row['name'],
                "性别": row['gender'],
                "年龄": row['age'],
                "联系电话": row['phone'],
                "岗位": row['job'],
                "常住地址": row['address'],
                "工作单位": row['training_company'] or '',
                "created_at": row['created_at']
            }
            temp_word_path = generate_record_card(record_data, perm_id_img_path)
            
            # 更新数据库路径
            conn_write = sqlite3.connect(DB_PATH)
            cursor_write = conn_write.cursor()
            cursor_write.execute("UPDATE records SET word_path = ? WHERE id = ?", (temp_word_path, record_id))
            conn_write.commit()
            conn_write.close()
            
            # 尝试删除旧的 Word 文件
            if word_path and word_path != temp_word_path and os.path.exists(word_path):
                try: os.remove(word_path)
                except: pass
                
            word_path = temp_word_path
        except Exception as e:
            print(f"Error regenerating word card on download: {e}")
            
    if not word_path or not os.path.exists(word_path):
        raise HTTPException(status_code=404, detail="该登记卡 Word 文件不存在或已被删除")
        
    raw_name = row['name'] or "用户"
    download_filename = f"{raw_name}登记卡.docx"
    headers = {
        "Content-Disposition": f"attachment; filename*=utf-8''{urllib.parse.quote(download_filename)}"
    }
    return FileResponse(
        word_path, 
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers=headers
    )

@app.get("/api/record/download_info_card/{record_id}")
def download_info_card(record_id: int, token: str = None, authorization: str = Header(None)):
    user_info = _resolve_user_from_token_or_header(token, authorization)
    with get_db() as conn:
        cursor = conn.cursor()
        requester_company = ''
        if user_info['role'] != 'admin':
            cursor.execute("SELECT company FROM users WHERE id = ?", (user_info['id'],))
            requester = cursor.fetchone()
            requester_company = ((requester['company'] if requester else '') or '').strip()
            if not requester_company:
                raise HTTPException(status_code=403, detail="账号未设置单位，无法查看单位共享资料")
        if user_info['role'] == 'admin':
            cursor.execute("SELECT r.*, COALESCE(NULLIF(r.company, ''), u.company, '') AS company FROM records r LEFT JOIN users u ON r.user_id=u.id WHERE r.id=?", (record_id,))
        else:
            cursor.execute("""
                SELECT r.*, COALESCE(NULLIF(r.company, ''), u.company, '') AS company
                FROM records r
                LEFT JOIN users u ON r.user_id = u.id
                WHERE r.id = ?
                  AND COALESCE(NULLIF(TRIM(r.company), ''), u.company, '') = ?
            """, (record_id, requester_company))
        record = cursor.fetchone()
        if not record:
            raise HTTPException(status_code=404, detail="信息卡未找到或无权下载")
        exam = _latest_welding_exam(cursor, record_id)
        path = generate_information_card_pdf(record, exam)
    return FileResponse(path, media_type='application/pdf', headers={'Content-Disposition': f"attachment; filename*=utf-8''{urllib.parse.quote(_download_filename(record['name'], '信息卡.pdf'))}"})

@app.post("/api/admin/record/{record_id}/issue_certificate")
def issue_certificate(record_id: int, admin = Depends(get_admin_user)):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT r.*, COALESCE(NULLIF(r.company, ''), u.company, '') AS company FROM records r LEFT JOIN users u ON r.user_id=u.id WHERE r.id=?", (record_id,))
        record = cursor.fetchone()
        if not record:
            raise HTTPException(status_code=404, detail="人员记录不存在")
        exam = _latest_welding_exam(cursor, record_id)
        if not exam or exam['result'] != 'qualified' or exam['ndt_status'] not in ('qualified', 'not_required'):
            raise HTTPException(status_code=400, detail="仅考试合格且探伤合格（或无需探伤）的人员可以签发合格证")
        issuer = (admin['real_name'] or admin['username']).strip()
        issued_at = beijing_now().strftime('%Y-%m-%d %H:%M:%S')
        path = generate_qualification_certificate(record, exam, issuer, issued_at)
        cursor.execute("UPDATE records SET certificate_path=?, certificate_issuer=?, certificate_issued_at=? WHERE id=?", (path, issuer, issued_at, record_id))
        conn.commit()
    return {'code': 200, 'message': '合格证已签发'}

@app.get("/api/admin/record/{record_id}/download_certificate")
def download_certificate(record_id: int, admin = Depends(get_admin_user)):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM records WHERE id=?", (record_id,))
        record = cursor.fetchone()
        if not record or not record['certificate_path']:
            raise HTTPException(status_code=404, detail="合格证尚未签发")
        # Certificates are kept as JPG files after signing.  Re-render them on
        # download so template placeholder changes (such as <xmmc>) immediately
        # apply to certificates that were issued before the template update.
        exam = _latest_welding_exam(cursor, record_id)
        issuer_name = _row_value(record, 'certificate_issuer') or _row_value(admin, 'real_name') or _row_value(admin, 'username')
        issued_at = _row_value(record, 'certificate_issued_at') or beijing_now().strftime('%Y-%m-%d %H:%M:%S')
        certificate_path = generate_qualification_certificate(record, exam, issuer_name, issued_at)
        cursor.execute("UPDATE records SET certificate_path=? WHERE id=?", (certificate_path, record_id))
        conn.commit()
    return FileResponse(certificate_path, media_type='image/jpeg', headers={'Content-Disposition': f"attachment; filename*=utf-8''{urllib.parse.quote(_download_filename(record['name'], '合格证.jpg'))}"})

# 录入培训数据
@app.post("/api/record")
async def create_record(
    name: str = Form(...),
    nation: str = Form(""),
    id_card: str = Form(...),
    phone: str = Form(...),
    address: str = Form(...),
    job: str = Form(...),
    education: str = Form(""),
    region_auth: str = Form(""),
    exam_project: str = Form(""),
    certificate_work_item: str = Form(""),
    certificate_expiry: str = Form(""),
    welder_code: str = Form(""),
    team: str = Form(""),
    remark: str = Form(""),
    id_card_img_path: str = Form(None),
    photo: UploadFile = File(...),
    site_photo_group_1: list[UploadFile] = File(default=[]),
    site_photo_group_2: list[UploadFile] = File(default=[]),
    current_user = Depends(get_current_user)
):
    if not validate_id_card(id_card):
        raise HTTPException(status_code=400, detail="身份证号码格式不正确")

    remark = (remark or '').strip()
    if len(remark) > 1000:
        raise HTTPException(status_code=400, detail="备注不能超过1000个字符")

    prepared_site_photos = await _prepare_site_photos((site_photo_group_1, site_photo_group_2))

    # 解析身份证
    gender, age = parse_id_card(id_card)
    
    # 保存照片到 uploads
    file_ext = os.path.splitext(photo.filename)[1].lower()
    ALLOWED_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.gif'}
    if not file_ext or file_ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="不支持的图片格式，仅允许 jpg, jpeg, png, gif")
        
    content = await _read_compressed_photo(photo, "大头照")
    
    filename = f"{current_user['id']}_{int(datetime.now().timestamp())}{file_ext}"
    photo_path = os.path.join(UPLOAD_DIR, filename).replace('\\', '/')
    
    with open(photo_path, "wb") as f:
        f.write(content)
        
    # 插入记录
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
    INSERT INTO records (user_id, photo_path, name, nation, id_card, phone, address, job, education, region_auth, exam_project, certificate_work_item, certificate_expiry, welder_code, team, gender, age, company, remark, created_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (current_user['id'], photo_path, name, nation, id_card, phone, address, job, education, region_auth, exam_project, certificate_work_item, certificate_expiry, welder_code, team.strip(), gender, age, current_user['company'].strip(), remark, beijing_now().strftime("%Y-%m-%d %H:%M:%S")))
    record_id = cursor.lastrowid
    try:
        if prepared_site_photos[0] or prepared_site_photos[1]:
            site_photo_paths = _append_site_photos(record_id, prepared_site_photos)
            cursor.execute("UPDATE records SET site_photo_paths = ? WHERE id = ?", (site_photo_paths, record_id))
        conn.commit()
    except Exception:
        conn.rollback()
        try:
            os.remove(photo_path)
        except OSError:
            pass
        raise
    finally:
        conn.close()
    
    # 自动生成登记卡 Word
    word_path = None
    perm_id_img_path = None
    if safe_temp_id_path(id_card_img_path, current_user):
        try:
            # 持久化身份证照片
            idcard_save_dir = "uploads/idcards"
            os.makedirs(idcard_save_dir, exist_ok=True)
            perm_id_img_path = os.path.join(idcard_save_dir, f"{id_card}.png").replace('\\', '/')
            shutil.copy2(id_card_img_path, perm_id_img_path)
            
            record_data = {
                "姓名": name,
                "性别": gender,
                "年龄": age,
                "联系电话": phone,
                "岗位": job,
                "常住地址": address,
                "工作单位": current_user['company'],
                "created_at": beijing_now().strftime("%Y-%m-%d %H:%M:%S")
            }
            word_path = generate_record_card(record_data, perm_id_img_path)
            
            # 删除临时裁剪出的身份证照片
            try: os.remove(id_card_img_path)
            except: pass
            
            # 写入数据库记录
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            cursor.execute("UPDATE records SET word_path = ? WHERE id = ?", (word_path, record_id))
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"Error generating word card: {e}")
            
    return {"code": 200, "message": "信息录入成功！"}

# 获取同一单位的历史记录。记录归属仍用于服务端写入权限校验。
@app.get("/api/records")
def get_user_records(name: str = None, record_status: str = None, current_user = Depends(get_current_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    current_company = (current_user['company'] or '').strip()
    if current_company:
        # 兼容历史数据中 records.company 为空、仅 users.company 有值的情况。
        conditions = ["COALESCE(NULLIF(TRIM(r.company), ''), u.company, '') = ?"]
        params = [current_company]
    else:
        # 未设置单位的旧账号不能意外查看全部空单位记录，仍只显示自己的记录。
        conditions = ["r.user_id = ?"]
        params = [current_user['id']]
    
    if name and name.strip():
        conditions.append("r.name LIKE ?")
        params.append(f"%{name.strip()}%")

    normalized_status = (record_status or '').strip().lower()
    if normalized_status == 'exited':
        conditions.append("COALESCE(TRIM(r.exit_date), '') != ''")
    elif normalized_status == 'qualified':
        conditions.append('''
            (
              SELECT CASE
                WHEN w.result = 'qualified' AND w.ndt_status IN ('qualified', 'not_required') THEN 'qualified'
                ELSE 'unqualified'
              END
              FROM welding_skill_exams w
              WHERE w.record_id = r.id
              ORDER BY w.id DESC
              LIMIT 1
            ) = 'qualified'
        ''')
    elif normalized_status == 'unqualified':
        conditions.append('''
            (
              SELECT CASE
                WHEN w.result = 'unqualified' OR (w.result = 'qualified' AND w.ndt_status = 'unqualified') THEN 'unqualified'
                ELSE 'other'
              END
              FROM welding_skill_exams w
              WHERE w.record_id = r.id
              ORDER BY w.id DESC
              LIMIT 1
            ) = 'unqualified'
        ''')
    query = f'''
    SELECT r.*, u.real_name AS recorder_name,
           CASE WHEN r.user_id = ? THEN 1 ELSE 0 END AS is_owner,
           (
             SELECT w.result
             FROM welding_skill_exams w
             WHERE w.record_id = r.id
             ORDER BY w.id DESC
             LIMIT 1
           ) AS latest_welding_exam_result
           ,(
             SELECT w.ndt_status
             FROM welding_skill_exams w
             WHERE w.record_id = r.id
             ORDER BY w.id DESC
             LIMIT 1
           ) AS latest_welding_ndt_status
           ,(
             SELECT w.ndt_attempt_count
             FROM welding_skill_exams w
             WHERE w.record_id = r.id
             ORDER BY w.id DESC
             LIMIT 1
           ) AS latest_welding_ndt_attempt_count
           ,(
             SELECT w.is_terminated
             FROM welding_skill_exams w
             WHERE w.record_id = r.id
             ORDER BY w.id DESC
             LIMIT 1
           ) AS latest_welding_is_terminated
           ,(
             SELECT w.cancel_reason
             FROM welding_skill_exams w
             WHERE w.record_id = r.id
             ORDER BY w.id DESC
             LIMIT 1
           ) AS latest_welding_cancel_reason
           ,(
             SELECT w.defect_issues
             FROM welding_skill_exams w
             WHERE w.record_id = r.id
             ORDER BY w.id DESC
             LIMIT 1
           ) AS latest_welding_defect_issues
           ,(
             SELECT COUNT(*)
             FROM welding_skill_exams w
             WHERE w.record_id = r.id
           ) AS welding_exam_count
           ,(
             SELECT w.photo_paths
             FROM welding_skill_exams w
             WHERE w.record_id = r.id
             ORDER BY w.id DESC
             LIMIT 1
           ) AS latest_welding_exam_photo_paths
           ,(
             SELECT w.ndt_photo_paths
             FROM welding_skill_exams w
             WHERE w.record_id = r.id
             ORDER BY w.id DESC
             LIMIT 1
           ) AS latest_welding_ndt_photo_paths
    FROM records r
    LEFT JOIN users u ON r.user_id = u.id
    WHERE {" AND ".join(conditions)}
    ORDER BY r.created_at DESC
    '''
    cursor.execute(query, [current_user['id'], *params])
    records = [dict(row) for row in cursor.fetchall()]
    _enrich_records_exam_metadata(cursor, records)
    conn.close()
    return {"code": 200, "data": records}


@app.get("/api/welding-skill-exam/status")
def get_welding_skill_exam_status(record_id: int, current_user = Depends(get_current_user)):
    if not _can_read_upload(current_user, f'uploads/welding_skill_exams/{record_id}/status'):
        raise HTTPException(status_code=403, detail='无权查看该人员考试状态')
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, user_id FROM records WHERE id = ?", (record_id,))
        record = cursor.fetchone()
        if not record:
            raise HTTPException(status_code=404, detail="人员记录不存在")

        cursor.execute("""
            SELECT * FROM welding_skill_exams
            WHERE record_id = ?
            ORDER BY id ASC
        """, (record_id,))
        exams = [dict(row) for row in cursor.fetchall()]
        exam_count = len(exams)
        latest_exam = exams[-1] if exams else None

        latest_result = latest_exam['result'] if latest_exam else None
        is_terminated = bool(latest_exam.get('is_terminated')) if latest_exam else False
        ndt_required = bool(latest_exam.get('ndt_required')) if latest_exam else False
        ndt_status = latest_exam.get('ndt_status', '') if latest_exam else ''
        ndt_attempt_count = int(latest_exam.get('ndt_attempt_count') or 0) if latest_exam else 0

        # 外观考核资格：未终止，且满足：
        # 1. 从未考核 (exam_count == 0)
        # 2. 考过1次且外观不合格 (补考实操)
        # 3. 考过1次且探伤不合格重来 (exam_count == 1 and ndt_status == 'unqualified')
        can_exam = not is_terminated and (
            exam_count == 0 or (
                exam_count == 1 and (
                    latest_result == 'unqualified' or (latest_result == 'qualified' and ndt_status == 'unqualified')
                )
            )
        )
        is_exam_retake = exam_count >= 1

        # 探伤考核资格：实操外观合格，且需要探伤，且处于 pending 状态，且未终止，且探伤尝试次数 < 2
        can_ndt = (
            latest_result == 'qualified'
            and ndt_required
            and ndt_status == 'pending'
            and not is_terminated
            and ndt_attempt_count < 2
        )
        is_ndt_retake = ndt_attempt_count >= 1 or exam_count >= 2

        return {
            "code": 200,
            "data": {
                "record_id": record_id,
                "name": record['name'],
                "exam_count": exam_count,
                "latest_result": latest_result,
                "latest_defect": latest_exam.get('defect_issues', '') if latest_exam else '',
                "cancel_reason": latest_exam.get('cancel_reason', '') if latest_exam else '',
                "is_terminated": 1 if is_terminated else 0,
                "ndt_required": ndt_required,
                "ndt_status": ndt_status,
                "ndt_attempt_count": ndt_attempt_count,
                "can_exam": can_exam,
                "is_exam_retake": is_exam_retake,
                "can_ndt": can_ndt,
                "is_ndt_retake": is_ndt_retake
            }
        }


@app.post("/api/welding-skill-exam")
async def save_welding_skill_exam(
    record_id: int = Form(...),
    result: str = Form(...),
    defect_issues: str = Form(""),
    cancel_reason: str = Form(""),
    requires_ndt: str = Form("false"),
    is_terminated: str = Form("false"),
    photos: list[UploadFile] = File(default=[]),
    current_user = Depends(get_current_user)
):
    """保存一次焊接技能实操外观考试及其连续拍摄的过程照片。"""
    if current_user['role'] != 'admin':
        raise HTTPException(status_code=403, detail="仅管理员或二级管理员可以进行考试")
    result = (result or '').strip()
    defect_issues = (defect_issues or '').strip()
    cancel_reason = (cancel_reason or '').strip()
    needs_ndt = str(requires_ndt).strip().lower() in ('1', 'true', 'yes', 'on')
    force_terminate = str(is_terminated).strip().lower() in ('1', 'true', 'yes', 'on')
    if result not in ('qualified', 'unqualified'):
        raise HTTPException(status_code=400, detail="考试结果无效")
    if result == 'unqualified' and not defect_issues:
        raise HTTPException(status_code=400, detail="不合格时请填写缺陷问题")
    if result == 'unqualified':
        needs_ndt = False
    if len(defect_issues) > 1000:
        raise HTTPException(status_code=400, detail="缺陷问题不能超过1000个字符")
    if len(cancel_reason) > 1000:
        raise HTTPException(status_code=400, detail="放弃补考理由不能超过1000个字符")

    uploaded_photos = [photo for photo in (photos or []) if photo and photo.filename]
    if not uploaded_photos:
        raise HTTPException(status_code=400, detail="请至少拍摄一张考试过程照片")
    if len(uploaded_photos) > 60:
        raise HTTPException(status_code=400, detail="一次考试最多上传60张照片")

    prepared_photos = []
    allowed_extensions = {'.jpg', '.jpeg', '.png'}
    for photo in uploaded_photos:
        if photo.content_type and not photo.content_type.startswith('image/'):
            raise HTTPException(status_code=400, detail="考试照片必须为图片文件")
        content = await _read_compressed_photo(photo, "考试照片")
        extension = os.path.splitext(photo.filename)[1].lower()
        prepared_photos.append((extension if extension in allowed_extensions else '.jpg', content))

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, user_id FROM records WHERE id = ?", (record_id,))
        record = cursor.fetchone()
        if not record:
            raise HTTPException(status_code=404, detail="人员记录不存在")

        cursor.execute(
            "SELECT result, ndt_required, ndt_status, is_terminated FROM welding_skill_exams WHERE record_id = ? ORDER BY id ASC",
            (record_id,)
        )
        prior_attempts = [dict(r) for r in cursor.fetchall()]
        if len(prior_attempts) >= 2 or any(p.get('is_terminated') for p in prior_attempts):
            raise HTTPException(status_code=409, detail="该人员已无考核机会或考核已终止")
        if prior_attempts:
            last = prior_attempts[-1]
            if last['result'] == 'qualified' and (last.get('ndt_status') in ('qualified', 'pending', 'not_required') or last.get('is_terminated')):
                raise HTTPException(status_code=409, detail="该人员考试已合格或考核已结束，不能再次参加考试")

        # 补考不合格直接终止，或者初考不合格选取消直接终止
        if result == 'unqualified' and len(prior_attempts) == 0 and force_terminate and not cancel_reason:
            raise HTTPException(status_code=400, detail="放弃补考时必须填写理由")
        terminated_flag = 1 if (force_terminate or (result == 'unqualified' and len(prior_attempts) >= 1)) else 0

        photo_dir = os.path.join(UPLOAD_DIR, 'welding_skill_exams', str(record_id), uuid.uuid4().hex)
        written_paths = []
        try:
            os.makedirs(photo_dir, exist_ok=True)
            for index, (extension, content) in enumerate(prepared_photos, start=1):
                path = os.path.join(photo_dir, f"{index}{extension}").replace('\\', '/')
                with open(path, 'wb') as file:
                    file.write(content)
                written_paths.append(path)
            cursor.execute('''
                INSERT INTO welding_skill_exams (record_id, user_id, result, defect_issues, cancel_reason, photo_paths, ndt_required, ndt_status, is_terminated, ndt_attempt_count, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            ''', (
                record_id, record['user_id'], result, defect_issues, cancel_reason, json.dumps(written_paths, ensure_ascii=False),
                int(needs_ndt), 'pending' if needs_ndt else 'not_required', terminated_flag, beijing_now().strftime("%Y-%m-%d %H:%M:%S")
            ))
            conn.commit()
        except Exception:
            for path in written_paths:
                try:
                    os.remove(path)
                except OSError:
                    pass
            raise

    return {
        "code": 200,
        "message": "焊接技能实操外观考试已保存",
        "photo_count": len(written_paths),
        "is_terminated": bool(terminated_flag),
        "attempt_number": len(prior_attempts) + 1
    }


@app.post("/api/welding-skill-exam/ndt")
async def complete_welding_ndt(
    record_id: int = Form(...),
    result: str = Form("qualified"),
    action: str = Form("submit"),
    is_terminated: str = Form("false"),
    cancel_reason: str = Form(""),
    photos: list[UploadFile] = File(default=[]),
    current_user = Depends(get_current_user)
):
    """保存探伤照片，并处理探伤合格/不合格/补考流程。"""
    if current_user['role'] == 'admin':
        raise HTTPException(status_code=403, detail="探伤仅可由对应的注册用户录入")
    if result not in ('qualified', 'unqualified'):
        raise HTTPException(status_code=400, detail="探伤结果无效")
    cancel_reason = (cancel_reason or '').strip()
    if len(cancel_reason) > 1000:
        raise HTTPException(status_code=400, detail="放弃补考理由不能超过1000个字符")
    uploaded_photos = [photo for photo in (photos or []) if photo and photo.filename]
    if not uploaded_photos:
        raise HTTPException(status_code=400, detail="请至少拍摄一张探伤照片")
    if len(uploaded_photos) > 60:
        raise HTTPException(status_code=400, detail="一次探伤最多上传60张照片")

    force_terminate = str(is_terminated).strip().lower() in ('1', 'true', 'yes', 'on')
    is_retake_action = str(action).strip().lower() == 'retake'

    prepared_photos = []
    allowed_extensions = {'.jpg', '.jpeg', '.png'}
    for photo in uploaded_photos:
        if photo.content_type and not photo.content_type.startswith('image/'):
            raise HTTPException(status_code=400, detail="探伤照片必须为图片文件")
        content = await _read_compressed_photo(photo, "探伤照片")
        extension = os.path.splitext(photo.filename)[1].lower()
        prepared_photos.append((extension if extension in allowed_extensions else '.jpg', content))

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT id, ndt_attempt_count, is_terminated FROM welding_skill_exams
            WHERE record_id = ? AND user_id = ? AND result = 'qualified' AND ndt_status = 'pending'
            ORDER BY id DESC LIMIT 1
        ''', (record_id, current_user['id']))
        exam = cursor.fetchone()
        if not exam:
            raise HTTPException(status_code=404, detail="未找到待探伤的合格考试记录")

        current_attempt = int(exam['ndt_attempt_count'] or 0)
        if current_attempt >= 2 or exam['is_terminated']:
            raise HTTPException(status_code=409, detail="该人员已无探伤考核机会或考核已终止")

        photo_dir = os.path.join(UPLOAD_DIR, 'welding_skill_exams', str(record_id), f"ndt_{uuid.uuid4().hex}")
        written_paths = []
        try:
            os.makedirs(photo_dir, exist_ok=True)
            for index, (extension, content) in enumerate(prepared_photos, start=1):
                path = os.path.join(photo_dir, f"{index}{extension}").replace('\\', '/')
                with open(path, 'wb') as file:
                    file.write(content)
                written_paths.append(path)

            if result == 'qualified':
                # 探伤合格
                cursor.execute('''
                    UPDATE welding_skill_exams
                    SET ndt_status = 'qualified', ndt_attempt_count = ?, ndt_photo_paths = ?, is_terminated = 0
                    WHERE id = ?
                ''', (current_attempt + 1, json.dumps(written_paths, ensure_ascii=False), exam['id']))
                msg = "探伤合格已保存"
                terminated = False
                redirect_to_exam = False
            else:
                # 探伤不合格
                cursor.execute("SELECT count(*) as total FROM welding_skill_exams WHERE record_id = ?", (record_id,))
                total_exams = (cursor.fetchone() or {})['total'] or 1

                if total_exams <= 1 and is_retake_action and not force_terminate:
                    # 初次探伤不合格，选择重来：记录探伤不合格，未终止，允许重走实操外观考试
                    cursor.execute('''
                        UPDATE welding_skill_exams
                        SET ndt_status = 'unqualified', ndt_attempt_count = 1, is_terminated = 0, ndt_photo_paths = ?
                        WHERE id = ?
                    ''', (json.dumps(written_paths, ensure_ascii=False), exam['id']))
                    msg = "初次探伤不合格已记录，现进入重新实操外观考试"
                    terminated = False
                    redirect_to_exam = True
                else:
                    # 初次探伤选取消，或者重考后探伤仍不合格：直接终止！
                    if total_exams <= 1 and (force_terminate or not is_retake_action) and not cancel_reason:
                        raise HTTPException(status_code=400, detail="放弃补考时必须填写理由")
                    cursor.execute('''
                        UPDATE welding_skill_exams
                        SET ndt_status = 'unqualified', ndt_attempt_count = 2, is_terminated = 1, cancel_reason = CASE WHEN ? != '' THEN ? ELSE cancel_reason END, ndt_photo_paths = ?
                        WHERE id = ?
                    ''', (cancel_reason, cancel_reason, json.dumps(written_paths, ensure_ascii=False), exam['id']))
                    msg = "探伤不合格，考试已终止"
                    terminated = True
                    redirect_to_exam = False

            conn.commit()
        except Exception:
            for path in written_paths:
                try:
                    os.remove(path)
                except OSError:
                    pass
            raise

    return {
        "code": 200,
        "message": msg,
        "photo_count": len(written_paths),
        "is_terminated": terminated,
        "redirect_to_exam": redirect_to_exam
    }

# 修改已录入的信息（仅能修改属于自己的记录）
@app.post("/api/record/exit")
def confirm_record_exit(record_id: int = Form(...), exit_date: str = Form(...), current_user = Depends(get_current_user)):
    if current_user['role'] == 'admin':
        raise HTTPException(status_code=403, detail="退场只能由录入人员在客户端历史中确认")
    try:
        datetime.strptime(exit_date, "%Y-%m-%d")
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="请选择正确的退场日期")
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT id, exit_date FROM records WHERE id = ? AND user_id = ?", (record_id, current_user['id']))
    record = cursor.fetchone()
    if not record:
        conn.close()
        raise HTTPException(status_code=403, detail="无权操作此人员记录")
    if record['exit_date']:
        conn.close()
        raise HTTPException(status_code=409, detail="退场日期已确认，不能重复修改")
    cursor.execute("SELECT result, ndt_status FROM welding_skill_exams WHERE record_id = ? ORDER BY id DESC LIMIT 1", (record_id,))
    exam = cursor.fetchone()
    if not exam or exam['result'] != 'qualified' or exam['ndt_status'] not in ('qualified', 'not_required'):
        conn.close()
        raise HTTPException(status_code=400, detail="仅考试合格且探伤已完成（或无需探伤）的人员可以退场")
    cursor.execute("UPDATE records SET exit_date = ? WHERE id = ?", (exit_date, record_id))
    conn.commit()
    conn.close()
    return {"code": 200, "message": "退场日期已确认"}


@app.post("/api/record/update")
async def update_record(
    record_id: int = Form(...),
    name: str = Form(...),
    nation: str = Form(None),
    id_card: str = Form(...),
    phone: str = Form(...),
    address: str = Form(...),
    job: str = Form(...),
    education: str = Form(None),
    region_auth: str = Form(""),
    exam_project: str = Form(None),
    certificate_work_item: str = Form(None),
    certificate_expiry: str = Form(None),
    welder_code: str = Form(None),
    team: str = Form(None),
    remark: str = Form(""),
    id_card_img_path: str = Form(None),
    photo: UploadFile = File(None),
    site_photo_group_1: list[UploadFile] = File(default=[]),
    site_photo_group_2: list[UploadFile] = File(default=[]),
    removed_site_photo_paths: str = Form(""),
    current_user = Depends(get_current_user)
):
    if not validate_id_card(id_card):
        raise HTTPException(status_code=400, detail="身份证号码格式不正确")

    remark = (remark or '').strip()
    if len(remark) > 1000:
        raise HTTPException(status_code=400, detail="备注不能超过1000个字符")

    prepared_site_photos = await _prepare_site_photos((site_photo_group_1, site_photo_group_2))

    # 解析身份证
    gender, age = parse_id_card(id_card)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    # 确认记录存在且属于当前用户
    cursor.execute("SELECT * FROM records WHERE id = ? AND user_id = ?", (record_id, current_user['id']))
    record = cursor.fetchone()
    if not record:
        conn.close()
        raise HTTPException(status_code=403, detail="无权修改此记录，或记录不存在")

    cursor.execute("SELECT result, ndt_status, is_terminated, (SELECT COUNT(*) FROM welding_skill_exams WHERE record_id = ?) AS exam_count FROM welding_skill_exams WHERE record_id = ? ORDER BY id DESC LIMIT 1", (record_id, record_id))
    latest_exam = cursor.fetchone()
    if latest_exam:
        if latest_exam['result'] == 'qualified' and latest_exam['ndt_status'] in ('qualified', 'not_required'):
            conn.close()
            raise HTTPException(status_code=403, detail="该人员已合格，信息已锁定，不能修改")
        if latest_exam['is_terminated'] or int(latest_exam['exam_count'] or 0) >= 2:
            conn.close()
            raise HTTPException(status_code=403, detail="该人员考试未通过且已终止（或放弃补考），信息已锁定，不能修改")

    # The client no longer exposes nation and education; preserve any legacy values on edit.
    nation = (record['nation'] if nation is None else nation) or ''
    education = (record['education'] if education is None else education) or ''
    exam_project = (record['exam_project'] if exam_project is None else exam_project) or ''
    certificate_work_item = (record['certificate_work_item'] if certificate_work_item is None else certificate_work_item) or ''
    certificate_expiry = (record['certificate_expiry'] if certificate_expiry is None else certificate_expiry) or ''
    welder_code = (record['welder_code'] if welder_code is None else welder_code) or ''
    team = (record['team'] if team is None else team) or ''
    site_photo_paths, removed_site_photos = _remove_site_photo_paths(
        record['site_photo_paths'], removed_site_photo_paths
    )
        
    # 判断是否创建超过一星期（7天）
    created_dt = datetime.strptime(record['created_at'], "%Y-%m-%d %H:%M:%S")
    is_over_week = (beijing_now() - created_dt) > timedelta(days=7)
    
    if is_over_week:
        if prepared_site_photos[0] or prepared_site_photos[1] or removed_site_photos:
            conn.close()
            raise HTTPException(status_code=400, detail="超过 7 天的记录需先完成修改审核，暂不能追加现场照片")
        # 1. 检查是否已经存在 pending 的申请
        cursor.execute("SELECT id FROM record_updates WHERE record_id = ? AND status = 'pending'", (record_id,))
        if cursor.fetchone():
            conn.close()
            raise HTTPException(status_code=400, detail="您的修改申请正在审批中，请勿重复提交")
            
        # 2. 如果用户上传了新照片，保存为临时文件以供审批
        temp_photo_path = record['photo_path']
        if photo and photo.filename:
            photo_content = await _read_compressed_photo(photo, "大头照")
            file_ext = os.path.splitext(photo.filename)[1].lower()
            if not file_ext:
                file_ext = '.jpg'
            filename = f"temp_update_record_{record_id}_{int(datetime.now().timestamp())}{file_ext}"
            temp_photo_path = os.path.join(UPLOAD_DIR, filename).replace('\\', '/')
            with open(temp_photo_path, "wb") as f:
                f.write(photo_content)
        
        # 3. 身份证照临时裁剪路径暂存
        temp_id_card_img_path = None
        if safe_temp_id_path(id_card_img_path, current_user):
            temp_id_card_img_path = id_card_img_path
            
        # 4. 插入修改申请表
        cursor.execute('''
        INSERT INTO record_updates (
            record_id, user_id, name, nation, id_card, phone, address, job, education, region_auth, exam_project, certificate_work_item, certificate_expiry, welder_code, team, remark, photo_path, id_card_img_path, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        ''', (
            record_id, current_user['id'], name.strip(), nation.strip(), id_card.strip(), phone.strip(),
            address.strip(), job.strip(), education.strip(), region_auth.strip(), exam_project.strip(), certificate_work_item.strip(), certificate_expiry.strip(), welder_code.strip(), team.strip(), remark, temp_photo_path, temp_id_card_img_path,
            beijing_now().strftime("%Y-%m-%d %H:%M:%S")
        ))
        conn.commit()
        conn.close()
        return {"code": 200, "message": "信息修改申请已提交，等待管理员审批", "pending_approval": True}

    if prepared_site_photos[0] or prepared_site_photos[1]:
        site_photo_paths = _append_site_photos(
            record_id, prepared_site_photos, site_photo_paths
        )

    photo_path = record['photo_path']
    old_photo_path = None
    if photo and photo.filename:
        photo_content = await _read_compressed_photo(photo, "大头照")
        # 保存新照片
        file_ext = os.path.splitext(photo.filename)[1]
        if not file_ext:
            file_ext = '.jpg'
        filename = f"{current_user['id']}_{int(datetime.now().timestamp())}{file_ext}"
        new_photo_path = os.path.join(UPLOAD_DIR, filename).replace('\\', '/')
        
        with open(new_photo_path, "wb") as f:
            f.write(photo_content)
            
        old_photo_path = photo_path
        photo_path = new_photo_path
        
    # 原本的 word 路径
    old_word_path = record['word_path']
    new_word_path = old_word_path
    
    idcard_save_dir = "uploads/idcards"
    os.makedirs(idcard_save_dir, exist_ok=True)
    perm_id_img_path = os.path.join(idcard_save_dir, f"{id_card}.png").replace('\\', '/')
    
    # 1. 检查是否有新上传并裁剪的身份证
    if safe_temp_id_path(id_card_img_path, current_user):
        try:
            # 覆盖原永久照片
            shutil.copy2(id_card_img_path, perm_id_img_path)
            # 删除临时照片
            try: os.remove(id_card_img_path)
            except: pass
        except Exception as e:
            print(f"Error copying new idcard image: {e}")
            
    # 2. 如果永久照片存在，重新生成 Word 登记卡
    if os.path.exists(perm_id_img_path):
        try:
            record_data = {
                "姓名": name,
                "性别": gender,
                "年龄": age,
                "联系电话": phone,
                "岗位": job,
                "常住地址": address,
                "工作单位": record['company'] or current_user['company'],
                "created_at": record['created_at']
            }
            new_word_path = generate_record_card(record_data, perm_id_img_path)
            
            # 如果生成了新的 Word 且路径发生变化，删除旧的 Word
            if old_word_path and new_word_path != old_word_path and os.path.exists(old_word_path):
                try: os.remove(old_word_path)
                except: pass
        except Exception as e:
            print(f"Error regenerating word card: {e}")
            
    cursor.execute('''
    UPDATE records 
    SET name = ?, nation = ?, id_card = ?, phone = ?, address = ?, job = ?, education = ?, region_auth = ?, exam_project = ?, certificate_work_item = ?, certificate_expiry = ?, welder_code = ?, team = ?, remark = ?, gender = ?, age = ?, photo_path = ?, word_path = ?, site_photo_paths = ?
    WHERE id = ? AND user_id = ?
    ''', (name, nation, id_card, phone, address, job, education, region_auth, exam_project, certificate_work_item, certificate_expiry, welder_code, team, remark, gender, age, photo_path, new_word_path, site_photo_paths, record_id, current_user['id']))
    
    conn.commit()
    conn.close()
    if old_photo_path and old_photo_path != photo_path and os.path.exists(old_photo_path):
        try:
            os.remove(old_photo_path)
        except OSError:
            pass
    for path in removed_site_photos:
        managed_path = _managed_upload_path(path)
        if managed_path:
            try:
                os.remove(managed_path)
            except OSError:
                pass
    return {"code": 200, "message": "信息修改成功！"}

# 管理员修改培训人员记录（无权属检查）
@app.post("/api/admin/record/update")
async def admin_update_record(
    record_id: int = Form(...),
    name: str = Form(...),
    nation: str = Form(...),
    id_card: str = Form(...),
    phone: str = Form(...),
    address: str = Form(...),
    job: str = Form(...),
    education: str = Form(...),
    region_auth: str = Form(""),
    exam_project: str = Form(""),
    certificate_work_item: str = Form(""),
    certificate_expiry: str = Form(""),
    welder_code: str = Form(""),
    team: str = Form(""),
    remark: str = Form(""),
    id_card_img_path: str = Form(None),
    photo: UploadFile = File(None),
    admin = Depends(get_admin_user)
):
    if not validate_id_card(id_card):
        raise HTTPException(status_code=400, detail="身份证号码格式不正确")

    remark = (remark or '').strip()
    if len(remark) > 1000:
        raise HTTPException(status_code=400, detail="备注不能超过1000个字符")

    # 解析身份证
    gender, age = parse_id_card(id_card)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    # 确认记录存在
    cursor.execute("SELECT * FROM records WHERE id = ?", (record_id,))
    record = cursor.fetchone()
    if not record:
        conn.close()
        raise HTTPException(status_code=404, detail="该人员记录不存在")
        
    photo_path = record['photo_path']
    if photo and photo.filename:
        photo_content = await _read_compressed_photo(photo, "大头照")
        # 保存新照片
        file_ext = os.path.splitext(photo.filename)[1]
        if not file_ext:
            file_ext = '.jpg'
        filename = f"{record['user_id']}_{int(datetime.now().timestamp())}{file_ext}"
        new_photo_path = os.path.join(UPLOAD_DIR, filename).replace('\\', '/')
        
        with open(new_photo_path, "wb") as f:
            f.write(photo_content)
            
        # 尝试删除旧照片
        if photo_path and os.path.exists(photo_path):
            try:
                os.remove(photo_path)
            except Exception:
                pass
        photo_path = new_photo_path
        
    # 原本的 word 路径
    old_word_path = record['word_path']
    new_word_path = old_word_path
    
    idcard_save_dir = "uploads/idcards"
    os.makedirs(idcard_save_dir, exist_ok=True)
    perm_id_img_path = os.path.join(idcard_save_dir, f"{id_card}.png").replace('\\', '/')
    
    # 1. 检查是否有新上传并裁剪的身份证
    if safe_temp_id_path(id_card_img_path):
        try:
            # 覆盖原永久照片
            shutil.copy2(id_card_img_path, perm_id_img_path)
            # 删除临时照片
            try: os.remove(id_card_img_path)
            except: pass
        except Exception as e:
            print(f"Error copying new idcard image: {e}")
            
    # 2. 如果永久照片存在，重新生成 Word 登记卡
    if os.path.exists(perm_id_img_path):
        try:
            company_name = record['company'] or ''
            
            record_data = {
                "姓名": name,
                "性别": gender,
                "年龄": age,
                "联系电话": phone,
                "岗位": job,
                "常住地址": address,
                "工作单位": company_name,
                "created_at": record['created_at']
            }
            new_word_path = generate_record_card(record_data, perm_id_img_path)
            
            # 如果生成了新的 Word 且路径发生变化，删除旧 of Word
            if old_word_path and new_word_path != old_word_path and os.path.exists(old_word_path):
                try: os.remove(old_word_path)
                except: pass
        except Exception as e:
            print(f"Error regenerating word card: {e}")
            
    cursor.execute('''
    UPDATE records 
    SET name = ?, nation = ?, id_card = ?, phone = ?, address = ?, job = ?, education = ?, region_auth = ?, exam_project = ?, certificate_work_item = ?, certificate_expiry = ?, welder_code = ?, team = ?, remark = ?, gender = ?, age = ?, photo_path = ?, word_path = ?
    WHERE id = ?
    ''', (name, nation, id_card, phone, address, job, education, region_auth, exam_project, certificate_work_item, certificate_expiry, welder_code, team.strip(), remark, gender, age, photo_path, new_word_path, record_id))
    
    conn.commit()
    conn.close()
    return {"code": 200, "message": "管理员修改记录成功！"}

# 获取所有已审核通过且未删除用户的单位列表（去重，仅管理员）
# 排序逻辑：按 exam_records 中最后答题完毕时间降序，最近有人答完题的单位排最前面
@app.get("/api/admin/companies")
def get_approved_companies(admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    query = """
        WITH companies AS (
            SELECT company FROM users
            WHERE role != 'admin' AND status = 'approved' AND company IS NOT NULL AND company != ''
            UNION
            SELECT company FROM records
            WHERE company IS NOT NULL AND company != ''
        )
        SELECT c.company, MAX(e.created_at) AS last_exam_time
        FROM companies c
        LEFT JOIN exam_records e ON c.company = e.company
        GROUP BY c.company
        ORDER BY
            CASE WHEN MAX(e.created_at) IS NULL THEN 1 ELSE 0 END ASC,
            MAX(e.created_at) DESC,
            c.company ASC
    """
    cursor.execute(query)
    sorted_companies = [row[0] for row in cursor.fetchall()]
    conn.close()
    return {"code": 200, "data": sorted_companies}

# 获取所有已存在的班组列表（仅管理员，供筛选器使用）
@app.get("/api/admin/teams")
def get_admin_teams(admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT TRIM(team) FROM records WHERE team IS NOT NULL AND TRIM(team) != '' ORDER BY team ASC")
    teams = [row[0] for row in cursor.fetchall() if row[0]]
    conn.close()
    return {"code": 200, "data": teams}

# 获取所有已存在的班组列表（公开接口，供手机端/客户端使用）
@app.get("/api/teams")
def get_teams():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT TRIM(team) FROM records WHERE team IS NOT NULL AND TRIM(team) != '' ORDER BY team ASC")
    teams = [row[0] for row in cursor.fetchall() if row[0]]
    conn.close()
    return {"code": 200, "teams": teams}

# 获取所有已审核通过用户的单位列表（公开接口，供答题页面使用）
# 排序逻辑：按 exam_records 中最后答题完毕时间降序，最近有人答完题的单位排最前面
@app.get("/api/companies")
def get_companies():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    query = """
        WITH companies AS (
            SELECT company FROM users
            WHERE role != 'admin' AND company IS NOT NULL AND company != ''
            UNION
            SELECT company FROM records
            WHERE company IS NOT NULL AND company != ''
        )
        SELECT c.company, MAX(e.created_at) AS last_exam_time
        FROM companies c
        LEFT JOIN exam_records e ON c.company = e.company
        GROUP BY c.company
        ORDER BY
            CASE WHEN MAX(e.created_at) IS NULL THEN 1 ELSE 0 END ASC,
            MAX(e.created_at) DESC,
            c.company ASC
    """
    cursor.execute(query)
    sorted_companies = [row[0] for row in cursor.fetchall()]
    conn.close()
    return {"code": 200, "data": sorted_companies}

def _parse_region_list(s):
    """把逗号分隔的区域字符串解析为去空列表。"""
    if not s or not s.strip():
        return []
    return [r.strip() for r in s.split(',') if r.strip()]

def _region_match_conditions(column, region_list):
    """生成逗号分隔多区域匹配条件。

    region_auth 存储为 "三元肥,尿素塔" 逗号分隔多值。
    用 ','||col||',' LIKE '%,区域,%' 精确匹配，避免 '尿素塔' 误配 '尿素塔A'。
    返回 (sql_fragment, params)，region_list 为空时返回 (None, [])。
    """
    if not region_list:
        return None, []
    conds = [f"',' || IFNULL({column}, '') || ',' LIKE '%,' || ? || ',%'" for _ in region_list]
    return "(" + " OR ".join(conds) + ")", list(region_list)

# 查看所有已录入的信息（仅管理员，支持日期、单位、关键字、区域权限、岗位与班组筛选）
def _build_admin_record_filter_clauses(
    start_date: str = None,
    end_date: str = None,
    company: str = None,
    name: str = None,
    record_status: str = None,
    regions: str = None,
    job: str = None,
    team: str = None,
):
    conditions = []
    params = []

    region_list = _parse_region_list(regions or '')
    if region_list:
        region_sql, region_params = _region_match_conditions('r.region_auth', region_list)
        if region_sql:
            conditions.append(region_sql)
            params.extend(region_params)

    if job and job.strip():
        conditions.append("TRIM(r.job) = ?")
        params.append(job.strip())

    if team and team.strip():
        conditions.append("TRIM(r.team) = ?")
        params.append(team.strip())

    if company and company.strip():
        conditions.append("r.company = ?")
        params.append(company.strip())

    if name and name.strip():
        keyword = f"%{name.strip()}%"
        conditions.append("(r.name LIKE ? OR r.company LIKE ? OR r.id_card LIKE ? OR r.phone LIKE ?)")
        params.extend([keyword, keyword, keyword, keyword])

    start = start_date.strip() if start_date and start_date.strip() else None
    end = end_date.strip() if end_date and end_date.strip() else None

    if start:
        conditions.append("substr(r.created_at, 1, 10) >= ?")
        params.append(start)

    if end:
        conditions.append("substr(r.created_at, 1, 10) <= ?")
        params.append(end)

    normalized_status = (record_status or '').strip().lower()
    if normalized_status == 'exited':
        conditions.append("COALESCE(TRIM(r.exit_date), '') != ''")
    elif normalized_status == 'qualified':
        conditions.append('''
            (
              SELECT CASE
                WHEN w.result = 'qualified' AND w.ndt_status IN ('qualified', 'not_required') THEN 'qualified'
                ELSE 'unqualified'
              END
              FROM welding_skill_exams w
              WHERE w.record_id = r.id
              ORDER BY w.id DESC
              LIMIT 1
            ) = 'qualified'
        ''')
    elif normalized_status == 'unqualified':
        conditions.append('''
            (
              SELECT CASE
                WHEN w.result = 'unqualified' OR (w.result = 'qualified' AND w.ndt_status = 'unqualified') THEN 'unqualified'
                ELSE 'other'
              END
              FROM welding_skill_exams w
              WHERE w.record_id = r.id
              ORDER BY w.id DESC
              LIMIT 1
            ) = 'unqualified'
        ''')

    return conditions, params


@app.get("/api/admin/records")
def get_all_records(start_date: str = None, end_date: str = None, company: str = None, name: str = None, record_status: str = None, regions: str = None, job: str = None, team: str = None, page: int = 1, limit: int = 20, admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    conditions, params = _build_admin_record_filter_clauses(
        start_date=start_date,
        end_date=end_date,
        company=company,
        name=name,
        record_status=record_status,
        regions=regions,
        job=job,
        team=team,
    )
        
    where_clause = ""
    if conditions:
        where_clause = "WHERE " + " AND ".join(conditions)
        
    total = 0
    if limit > 0:
        count_query = f'''
        SELECT COUNT(*) 
        FROM records r 
        LEFT JOIN users u ON r.user_id = u.id 
        {where_clause}
        '''
        cursor.execute(count_query, params)
        total = cursor.fetchone()[0]
        
        query = f'''
        SELECT r.*, u.real_name as recorder_name,
               (SELECT w.result FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_exam_result,
                (SELECT w.ndt_status FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_ndt_status,
                (SELECT w.ndt_attempt_count FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_ndt_attempt_count,
                (SELECT w.is_terminated FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_is_terminated,
                (SELECT w.cancel_reason FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_cancel_reason,
                (SELECT w.defect_issues FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_defect_issues,
                (SELECT COUNT(*) FROM welding_skill_exams w WHERE w.record_id = r.id) AS welding_exam_count,
                (SELECT w.photo_paths FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_exam_photo_paths,
                (SELECT w.ndt_photo_paths FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_ndt_photo_paths
        FROM records r 
        LEFT JOIN users u ON r.user_id = u.id 
        {where_clause}
        ORDER BY r.is_gate_downloaded ASC, r.created_at DESC
        LIMIT ? OFFSET ?
        '''
        offset = (page - 1) * limit
        cursor.execute(query, params + [limit, offset])
    else:
        query = f'''
        SELECT r.*, u.real_name as recorder_name,
               (SELECT w.result FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_exam_result,
                (SELECT w.ndt_status FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_ndt_status,
                (SELECT w.ndt_attempt_count FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_ndt_attempt_count,
                (SELECT w.is_terminated FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_is_terminated,
                (SELECT w.cancel_reason FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_cancel_reason,
                (SELECT w.defect_issues FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_defect_issues,
                (SELECT COUNT(*) FROM welding_skill_exams w WHERE w.record_id = r.id) AS welding_exam_count,
                (SELECT w.photo_paths FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_exam_photo_paths,
                (SELECT w.ndt_photo_paths FROM welding_skill_exams w WHERE w.record_id = r.id ORDER BY w.id DESC LIMIT 1) AS latest_welding_ndt_photo_paths
        FROM records r 
        LEFT JOIN users u ON r.user_id = u.id 
        {where_clause}
        ORDER BY r.is_gate_downloaded ASC, r.created_at DESC
        '''
        cursor.execute(query, params)
        
    records = [dict(row) for row in cursor.fetchall()]
    _enrich_records_exam_metadata(cursor, records)
    conn.close()
    return {
        "code": 200, 
        "data": records,
        "total": total if limit > 0 else len(records),
        "page": page,
        "limit": limit
    }


@app.get("/api/admin/records/{record_id}/archive")
def get_employee_archive_json(
    record_id: int,
    exam_record_id: Optional[int] = None,
    admin = Depends(get_admin_user),
):
    """获取单人焊工考核电子档案 JSON。"""
    with get_db() as conn:
        cursor = conn.cursor()
        archive = build_employee_archive_data(
            cursor, record_id, exam_record_id=exam_record_id, upload_dir=UPLOAD_DIR
        )
    if not archive:
        raise HTTPException(status_code=404, detail="该人员记录不存在")
    return {"code": 200, "data": archive_to_public_dict(archive)}


@app.get("/api/admin/records/{record_id}/archive/pdf")
def download_employee_archive_pdf(
    record_id: int,
    exam_record_id: Optional[int] = None,
    token: Optional[str] = None,
    authorization: str = Header(None),
):
    """导出单人焊工考核电子档案 A4 PDF。"""
    _resolve_user_from_token_or_header(token, authorization, require_admin=True)
    with get_db() as conn:
        cursor = conn.cursor()
        archive = build_employee_archive_data(
            cursor, record_id, exam_record_id=exam_record_id, upload_dir=UPLOAD_DIR
        )
    if not archive:
        raise HTTPException(status_code=404, detail="该人员记录不存在")
    pdf_bytes = render_employee_archive_pdf(archive)
    emp_name = safe_filename_part(archive.get("basic", {}).get("name") or f"员工{record_id}")
    filename = f"{emp_name}_焊工考核档案.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=utf-8''{urllib.parse.quote(filename)}"},
    )


@app.get("/api/admin/export/archives")
def export_employee_archives_zip(
    ids: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    company: Optional[str] = None,
    name: Optional[str] = None,
    record_status: Optional[str] = None,
    regions: Optional[str] = None,
    job: Optional[str] = None,
    team: Optional[str] = None,
    token: Optional[str] = None,
    authorization: str = Header(None),
):
    """批量导出工人考核档案 PDF 压缩包（支持勾选 ids 或当前筛选条件）。"""
    _resolve_user_from_token_or_header(token, authorization, require_admin=True)
    with get_db() as conn:
        cursor = conn.cursor()
        conditions, params = _build_admin_record_filter_clauses(
            start_date=start_date,
            end_date=end_date,
            company=company,
            name=name,
            record_status=record_status,
            regions=regions,
            job=job,
            team=team,
        )
        if ids and ids.strip():
            id_list = parse_id_list(ids)
            placeholders = ','.join('?' for _ in id_list)
            conditions.append(f"r.id IN ({placeholders})")
            params.extend(id_list)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        cursor.execute(
            f"SELECT r.id FROM records r {where_clause} ORDER BY r.is_gate_downloaded ASC, r.created_at DESC",
            params,
        )
        target_ids = [int(row['id']) for row in cursor.fetchall()]
        if not target_ids:
            raise HTTPException(status_code=404, detail="没有可导出的工人档案")

        zip_buffer = io.BytesIO()
        used_names = {}
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
            for rec_id in target_ids:
                archive = build_employee_archive_data(cursor, rec_id, upload_dir=UPLOAD_DIR)
                if not archive:
                    continue
                pdf_bytes = render_employee_archive_pdf(archive)
                emp_name = safe_filename_part(archive.get("basic", {}).get("name") or f"员工{rec_id}")
                id_card_val = str(archive.get("basic", {}).get("id_card") or "")
                tail = id_card_val[-6:] if len(id_card_val) >= 6 else str(rec_id)
                base_name = f"{emp_name}_{tail}_焊工考核档案"
                count = used_names.get(base_name, 0)
                used_names[base_name] = count + 1
                pdf_name = f"{base_name}.pdf" if count == 0 else f"{base_name}_{count + 1}.pdf"
                zf.writestr(pdf_name, pdf_bytes)

    return _zip_download_response(zip_buffer.getvalue(), "工人考核档案汇总.zip")

# 门禁导出 - 仅 CSV 导入表 (并更新已下载状态)
@app.get("/api/admin/export/gate/csv")
def export_gate_csv(ids: str = None, admin = Depends(get_admin_user)):
    id_list = parse_id_list(ids)
    with get_db() as conn:
        cursor = conn.cursor()
        records, placeholders = fetch_records_by_ids(cursor, id_list, gate_only=False)
        if not records:
            raise HTTPException(status_code=404, detail="未找到对应的记录")
        csv_data = build_gate_csv(records)
        # 将门禁下载状态更新为已下载(1)
        cursor.execute(f"UPDATE records SET is_gate_downloaded = 1 WHERE id IN ({placeholders})", id_list)
        conn.commit()
    return _csv_download_response(csv_data, "培训人员导入表.csv")

# 门禁导出 - 仅照片压缩包
@app.get("/api/admin/export/gate/photos")
def export_gate_photos(ids: str = None, admin = Depends(get_admin_user)):
    id_list = parse_id_list(ids)
    with get_db() as conn:
        cursor = conn.cursor()
        records, _ = fetch_records_by_ids(cursor, id_list, gate_only=False)
    if not records:
        raise HTTPException(status_code=404, detail="未找到对应的记录")
    return _zip_download_response(pack_photos_zip(records), "培训人员照片.zip")

# 门禁下载旧版兼容接口 (CSV 导入表和照片打包，支持按 ids 筛选，并更新已下载状态)
@app.get("/api/admin/export/gate")
def export_gate_old_compatible(ids: str = None, admin = Depends(get_admin_user)):
    id_list = parse_id_list(ids)
    with get_db() as conn:
        cursor = conn.cursor()
        records, placeholders = fetch_records_by_ids(cursor, id_list, gate_only=False)
        if not records:
            raise HTTPException(status_code=404, detail="未找到对应的记录")
        csv_data = build_gate_csv(records)
        # CSV 导入表 + 照片合并打包
        zip_buffer = io.BytesIO()
        with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zip_file:
            zip_file.writestr("培训人员导入表.csv", csv_data)
            added_filenames = set()
            for r in records:
                photo_path = r['photo_path']
                if not photo_path or not os.path.exists(photo_path):
                    continue
                file_ext = os.path.splitext(photo_path)[1] or '.jpg'
                base_filename = f"{safe_filename_part(r['name'])}_{safe_filename_part(r['id_card'])}"
                filename = f"{base_filename}{file_ext}"
                counter = 1
                while filename in added_filenames:
                    filename = f"{base_filename}_{counter}{file_ext}"
                    counter += 1
                added_filenames.add(filename)
                zip_file.write(photo_path, arcname=filename)
        cursor.execute(f"UPDATE records SET is_gate_downloaded = 1 WHERE id IN ({placeholders})", id_list)
        conn.commit()
    return _zip_download_response(zip_buffer.getvalue(), "门禁系统导入包.zip")

# 导出并下载 Excel (按已有模板的格式，支持按 ids/日期区间/岗位/班组 筛选)
@app.get("/api/admin/export/excel")
def export_excel(ids: str = None, start_date: str = None, end_date: str = None, company: str = None, name: str = None, job: str = None, team: str = None, admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    conditions = []
    params = []
    
    if company and company.strip():
        conditions.append("r.company = ?")
        params.append(company.strip())
        
    if job and job.strip():
        conditions.append("TRIM(r.job) = ?")
        params.append(job.strip())
        
    if team and team.strip():
        conditions.append("TRIM(r.team) = ?")
        params.append(team.strip())
        
    if name and name.strip():
        conditions.append("r.name LIKE ?")
        params.append(f"%{name.strip()}%")
    
    if ids:
        id_list = [int(x) for x in ids.split(',') if x.strip()]
        placeholders = ','.join(['?'] * len(id_list))
        conditions.append(f"r.id IN ({placeholders})")
        params.extend(id_list)
        
    start = start_date.strip() if start_date and start_date.strip() else None
    end = end_date.strip() if end_date and end_date.strip() else None
    
    if start and not end:
        end = start
    elif end and not start:
        start = end
        
    if start:
        conditions.append("substr(r.created_at, 1, 10) >= ?")
        params.append(start)
        
    if end:
        conditions.append("substr(r.created_at, 1, 10) <= ?")
        params.append(end)
        
    where_clause = ""
    if conditions:
        where_clause = "WHERE " + " AND ".join(conditions)
        
    query = f'''
    SELECT r.*
    FROM records r 
    LEFT JOIN users u ON r.user_id = u.id 
    {where_clause}
    ORDER BY r.is_gate_downloaded ASC, r.created_at DESC
    '''
    
    cursor.execute(query, params)
    records = cursor.fetchall()
    
    template_path = '06.03.xlsx'
    if not os.path.exists(template_path):
        # 如果模板不见了，则重新生成一个空的带表头的 Workbook
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sheet1"
        ws.append([
            "姓名", "性别", "民族", "年龄", "身份证号码", "联系电话", "现常住地址", "公司名称", 
            "岗位/工种", "学历", "培训日期", "考试成绩", "有效期限", "区域权限", "人员在各单位间流动情况", 
            "最近一次培训日期", "特殊工种证有效期", "备注"
        ])
    else:
        wb = openpyxl.load_workbook(template_path)
        ws = wb.active
        
    # 清空除第一行表头外的所有行（以防模板里有之前的数据）
    if ws.max_row > 1:
        ws.delete_rows(2, ws.max_row)
        
    for r in records:
        # 查询最近一次答题记录：优先按姓名+身份证后六位匹配，兼容旧记录回退姓名+单位
        r_company = r['company'] if r['company'] else ""
        r_id_card = str(r['id_card'] or '').strip()
        r_last6 = r_id_card[-6:] if len(r_id_card) >= 6 else ""
        exam_row = None
        if r_last6:
            cursor.execute('''
                SELECT created_at, score FROM exam_records
                WHERE name = ? AND TRIM(COALESCE(id_last6, '')) = ?
                ORDER BY created_at DESC, id DESC LIMIT 1
            ''', (r['name'], r_last6))
            exam_row = cursor.fetchone()
        if not exam_row:
            cursor.execute('''
                SELECT created_at, score FROM exam_records
                WHERE name = ? AND company = ?
                ORDER BY created_at DESC, id DESC LIMIT 1
            ''', (r['name'], r_company))
            exam_row = cursor.fetchone()
        
        train_date = ""
        exam_score = ""
        if exam_row:
            train_date = exam_row[0][:10] if exam_row[0] else ""  # 取 YYYY-MM-DD
            exam_score = exam_row[1]
            
        row_data = [
            r['name'],
            r['gender'],
            r['nation'],
            r['age'],
            r['id_card'],
            r['phone'],
            r['address'],
            r['company'],
            r['job'],
            r['education'],
            train_date, # 培训日期
            exam_score, # 考试成绩
            "", # 有效期限
            r['region_auth'], # 区域权限
            "", # 流动情况
            "", # 最近一次培训日期
            "", # 特殊工种证有效期
            r['remark'] or ""  # 备注
        ]
        ws.append(row_data)
        
    conn.close()

    # L5: 用内存缓冲返回，避免写死文件名在并发导出时互相覆盖
    out_buffer = io.BytesIO()
    wb.save(out_buffer)
    out_buffer.seek(0)
    return Response(
        content=out_buffer.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename*=utf-8''%E5%9F%B9%E8%AE%AD%E4%BA%BA%E5%91%98%E4%BF%A1%E6%81%AF%E8%A1%A8.xlsx"}
    )

# 导出并下载 CSV (按已有模板的格式)
@app.get("/api/admin/export/csv")
def export_csv(admin = Depends(get_admin_user)):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute('''
        SELECT r.*
        FROM records r
        LEFT JOIN users u ON r.user_id = u.id
        ORDER BY r.created_at DESC
        ''')
        records = cursor.fetchall()
    return _csv_download_response(build_gate_csv(records), "培训人员导入表.csv")

# 导出并下载照片压缩包（仅管理员）
@app.get("/api/admin/export/photos")
def export_photos(admin = Depends(get_admin_user)):
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT photo_path, name, id_card FROM records")
        records = cursor.fetchall()
    return _zip_download_response(pack_photos_zip(records), "培训人员照片.zip")

# 获取同单位的所有人员记录（供客户端检索并用于门禁恢复）
@app.get("/api/user/company_records")
def get_company_records(name: str = None, current_user = Depends(get_current_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    query = '''
    SELECT r.*, u.real_name as recorder_name
    FROM records r
    LEFT JOIN users u ON r.user_id = u.id
    WHERE r.company = ? AND (r.gate_restore_status IS NULL OR r.gate_restore_status != 'pending')
    '''
    params = [current_user['company']]
    
    if name and name.strip():
        query += " AND r.name LIKE ?"
        params.append(f"%{name.strip()}%")
        
    query += " ORDER BY r.created_at DESC"
    
    cursor.execute(query, params)
    records = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return {"code": 200, "data": records}

# 提交门禁恢复申请（回复门禁）
@app.post("/api/user/record/restore_gate")
def restore_gate(ids: str = Form(...), current_user = Depends(get_current_user)):
    if not ids:
        raise HTTPException(status_code=400, detail="请选择需要恢复门禁的人员")
        
    id_list = [int(x) for x in ids.split(',') if x.strip()]
    if not id_list:
        raise HTTPException(status_code=400, detail="没有勾选任何有效的人员记录")
        
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    # 验证这些 records 都属于该用户所在的公司，防越权
    placeholders = ','.join(['?'] * len(id_list))
    check_query = f'''
    SELECT r.id FROM records r
    LEFT JOIN users u ON r.user_id = u.id
    WHERE r.id IN ({placeholders}) AND r.company = ?
    '''
    cursor.execute(check_query, id_list + [current_user['company']])
    allowed_ids = [row[0] for row in cursor.fetchall()]
    
    if len(allowed_ids) != len(id_list):
        conn.close()
        raise HTTPException(status_code=403, detail="部分记录不存在或无权操作")
        
    # 更新 records 的门禁恢复状态
    update_query = f'''
    UPDATE records
    SET gate_restore_status = 'pending', is_restore_downloaded = 0
    WHERE id IN ({placeholders})
    '''
    cursor.execute(update_query, id_list)
    conn.commit()
    conn.close()
    return {"code": 200, "message": "门禁恢复申请提交成功"}

# 查看所有提交了门禁恢复申请的人员记录（仅管理员）
@app.get("/api/admin/restore_records")
def get_restore_records(admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    cursor.execute('''
    SELECT r.*, u.real_name as recorder_name
    FROM records r
    LEFT JOIN users u ON r.user_id = u.id
    WHERE r.gate_restore_status = 'pending'
    ORDER BY r.is_restore_downloaded ASC, r.created_at DESC
    ''')
    records = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return {"code": 200, "data": records}

# 删除门禁恢复申请记录（仅管理员）
@app.post("/api/admin/delete_restore_gate")
def delete_restore_gate(ids: str = Form(...), admin = Depends(get_admin_user)):
    _require_primary_admin(admin)
    if not ids:
        raise HTTPException(status_code=400, detail="请选择需要删除的记录")
        
    id_list = [int(x) for x in ids.split(',') if x.strip()]
    if not id_list:
        raise HTTPException(status_code=400, detail="无有效记录ID")
        
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    placeholders = ','.join(['?'] * len(id_list))
    update_query = f'''
    UPDATE records
    SET gate_restore_status = NULL, is_restore_downloaded = 0
    WHERE id IN ({placeholders})
    '''
    cursor.execute(update_query, id_list)
    conn.commit()
    conn.close()
    return {"code": 200, "message": "门禁恢复记录删除成功"}


# 门禁恢复导出 - 仅 CSV 导入表 (并更新 is_restore_downloaded)
@app.get("/api/admin/export/restore/csv")
def export_restore_csv(ids: str = None, admin = Depends(get_admin_user)):
    id_list = parse_id_list(ids)
    with get_db() as conn:
        cursor = conn.cursor()
        records, placeholders = fetch_records_by_ids(cursor, id_list, gate_only=True)
        if not records:
            raise HTTPException(status_code=404, detail="未找到对应的恢复申请记录")
        csv_data = build_gate_csv(records)
        # 将门禁恢复下载状态更新为已下载(1)
        cursor.execute(f"UPDATE records SET is_restore_downloaded = 1 WHERE id IN ({placeholders})", id_list)
        conn.commit()
    return _csv_download_response(csv_data, "恢复人员导入表.csv")

# 门禁恢复导出 - 仅照片压缩包
@app.get("/api/admin/export/restore/photos")
def export_restore_photos(ids: str = None, admin = Depends(get_admin_user)):
    id_list = parse_id_list(ids)
    with get_db() as conn:
        cursor = conn.cursor()
        records, _ = fetch_records_by_ids(cursor, id_list, gate_only=True)
    if not records:
        raise HTTPException(status_code=404, detail="未找到对应的记录")
    return _zip_download_response(pack_photos_zip(records), "恢复人员照片.zip")

# 题库导入模板下载（免登录，方便管理员与出题人员直接获取标准 Excel 模板）
@app.get("/api/exam_bank/template")
def download_exam_bank_template():
    template_path = os.path.join(TEMPLATE_DIR, "题库导入模板.xlsx")
    if not os.path.isfile(template_path):
        raise HTTPException(status_code=404, detail="题库模板文件不存在")
    fname = "焊工理论题库导入模板.xlsx"
    return FileResponse(
        template_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename*=utf-8''{urllib.parse.quote(fname)}",
            "Cache-Control": "no-store",
        },
    )


# 题库上传更新
@app.post("/api/admin/upload_exam_bank")
async def upload_exam_bank(
    exam_type: str = Form(...),
    file: UploadFile = File(...),
    admin = Depends(get_admin_user)
):
    """管理员上传 xlsx 题库文件，替换 shiti/ 目录中的对应文件"""
    exam_file_map = get_exam_file_map()
    target_filename = exam_file_map.get(exam_type)
    if not target_filename:
        raise HTTPException(status_code=400, detail=f"未知的考试类型: {exam_type}")

    if not file.filename.endswith('.xlsx'):
        raise HTTPException(status_code=400, detail="仅支持 .xlsx 格式文件")

    content = await file.read()

    # 验证文件有效性
    try:
        count = len(read_exam_questions(io.BytesIO(content)))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        print(f"[Error] 题库文件解析失败: {e}")
        raise HTTPException(status_code=400, detail="题库文件格式错误，无法解析")
    
    # 保存文件
    os.makedirs('shiti', exist_ok=True)
    target_path = os.path.join('shiti', target_filename)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir='shiti', delete=False) as f:
            temp_path = f.name
            f.write(content)
        os.replace(temp_path, target_path)
    finally:
        if temp_path and os.path.exists(temp_path):
            os.remove(temp_path)

    EXAM_QUESTIONS_CACHE.pop(target_filename, None)
    
    return {"code": 200, "message": f"{exam_type}题库更新成功", "question_count": count}

# ---------------- 考试相关接口 ----------------

# S5: 考试验证接口频率限制 — 同一 IP 5 分钟内最多 10 次，防止暴力穷举身份证后6位
_verify_attempts = defaultdict(list)
_VERIFY_WINDOW = 300  # 5分钟
_VERIFY_MAX = 10      # 最多10次

def _check_verify_rate(client_ip: str):
    now = time.time()
    attempts = _verify_attempts[client_ip]
    _verify_attempts[client_ip] = [t for t in attempts if now - t < _VERIFY_WINDOW]
    if len(_verify_attempts[client_ip]) >= _VERIFY_MAX:
        raise HTTPException(status_code=429, detail="验证尝试过于频繁，请5分钟后再试")
    _verify_attempts[client_ip].append(now)

# 考试身份验证（无需登录）
@app.post("/api/exam/verify")
def exam_verify(data: dict, request: Request):
    client_ip = request.client.host if request.client else "unknown"
    _check_verify_rate(client_ip)

    name = (data.get('name') or '').strip()
    id_last6 = (data.get('id_last6') or '').strip()
    
    if not name or not id_last6 or len(id_last6) != 6:
        raise HTTPException(status_code=400, detail="请输入姓名和身份证号后六位")
    
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    # Match by both name and ID suffix, then take the most recently uploaded
    # training entry.  Older training entries stay available in search results.
    latest_training = get_latest_training_record(cursor, name, id_last6)
    if latest_training:
        conn.close()
        return {
            "code": 200,
            "matched": True,
            "company": latest_training['training_company'] or ''
        }

    cursor.execute("SELECT 1 FROM records WHERE SUBSTR(id_card, -6) = ? LIMIT 1", (id_last6,))
    if cursor.fetchone():
        # 身份证后六位匹配但姓名不匹配
        conn.close()
        return {"code": 200, "matched": False, "error": "name_mismatch"}
    
    # 身份证后六位不匹配，检查姓名是否存在
    cursor.execute("SELECT id FROM records WHERE name = ?", (name,))
    name_matches = cursor.fetchall()
    
    if name_matches:
        # 姓名匹配但身份证后六位不匹配
        conn.close()
        return {"code": 200, "matched": False, "error": "id_mismatch"}
    
    # 都不匹配，检查审批表
    cursor.execute("""
        SELECT * FROM exam_approvals
        WHERE name = ? AND id_last6 = ?
        ORDER BY created_at DESC LIMIT 1
    """, (name, id_last6))
    approval = cursor.fetchone()
    
    if approval:
        if approval['status'] == 'approved':
            conn.close()
            return {"code": 200, "matched": True, "company": approval['company'] or '', "approved": True}
        elif approval['status'] == 'pending':
            conn.close()
            return {"code": 200, "matched": False, "error": "pending_approval"}
        elif approval['status'] == 'rejected':
            # 被拒绝后可以重新提交
            cursor.execute("""
                INSERT INTO exam_approvals (name, id_last6, status, created_at)
                VALUES (?, ?, 'pending', ?)
            """, (name, id_last6, beijing_now().strftime("%Y-%m-%d %H:%M:%S")))
            conn.commit()
            conn.close()
            return {"code": 200, "matched": False, "error": "not_found"}
    
    # 完全没有记录，创建审批申请
    cursor.execute("""
        INSERT INTO exam_approvals (name, id_last6, status, created_at)
        VALUES (?, ?, 'pending', ?)
    """, (name, id_last6, beijing_now().strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    conn.close()
    return {"code": 200, "matched": False, "error": "not_found"}


@app.post("/api/exam/check_eligibility")
def check_exam_eligibility(data: dict):
    """在开始答题前确认身份和该科目的重考资格。"""
    name = (data.get('name') or '').strip()
    id_last6 = (data.get('id_last6') or '').strip()
    exam_type = (data.get('exam_type') or '').strip()
    if not name or len(id_last6) != 6 or not exam_type:
        raise HTTPException(status_code=400, detail="缺少姓名、身份证后六位或考试科目")

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        latest_training = get_latest_training_record(cursor, name, id_last6)
        if not latest_training:
            cursor.execute('''
                SELECT 1 FROM exam_approvals
                WHERE name = ? AND id_last6 = ? AND status = 'approved'
                ORDER BY created_at DESC LIMIT 1
            ''', (name, id_last6))
            if not cursor.fetchone():
                raise HTTPException(status_code=403, detail="请先完成身份验证")

        attempts = get_exam_attempts(cursor, name, id_last6, exam_type)
        passed = next((row for row in attempts if row['score'] >= EXAM_PASSING_SCORE), None)
        if passed:
            if not _is_qualified_exam_row(passed):
                sign_token = generate_exam_sign_token(passed['id'], name, id_last6)
                return {
                    "code": 200,
                    "allowed": False,
                    "need_sign": True,
                    "detail": f"您已在{exam_type}考试中取得{passed['score']}分（已合格），请完成手写签字确认",
                    "data": {
                        "exam_record_id": passed['id'],
                        "sign_token": sign_token,
                        "name": passed['name'],
                        "company": passed['company'],
                        "exam_type": passed['exam_type'],
                        "score": passed['score'],
                        "answered_count": passed['answered_count'],
                        "correct_count": passed['correct_count'],
                        "duration": passed['duration'],
                        "created_at": passed['created_at'],
                    },
                }
            return {
                "code": 200,
                "allowed": False,
                "need_sign": False,
                "detail": f"您已在{exam_type}考试中取得{passed['score']}分并完成签字，无需重复答题"
            }
        remaining = max(0, EXAM_MAX_ATTEMPTS - len(attempts))
        if not remaining:
            return {"code": 200, "allowed": False, "need_sign": False,
                    "attempts_remaining": 0, "detail": "初考及补考均未通过，考试已结束"}
        return {"code": 200, "allowed": True, "attempts_remaining": remaining}
    finally:
        conn.close()

# 获取答题审批列表（管理员）
@app.get("/api/admin/exam-approvals")
def get_exam_approvals(admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM exam_approvals ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, created_at DESC")
    approvals = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return {"code": 200, "data": approvals}

# 审批答题申请（管理员）
@app.put("/api/admin/exam-approvals/{approval_id}/approve")
def approve_exam_approval(approval_id: int, data: dict = None, admin = Depends(get_admin_user)):
    company = ''
    if data:
        company = (data.get('company') or '').strip()
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("UPDATE exam_approvals SET status = 'approved', company = ? WHERE id = ?", (company, approval_id))
    if cursor.rowcount == 0:
        conn.close()
        raise HTTPException(status_code=404, detail="审批记录不存在")
    conn.commit()
    conn.close()
    return {"code": 200, "message": "已批准该答题申请"}

# 拒绝答题申请（管理员）
@app.put("/api/admin/exam-approvals/{approval_id}/reject")
def reject_exam_approval(approval_id: int, admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("UPDATE exam_approvals SET status = 'rejected' WHERE id = ?", (approval_id,))
    if cursor.rowcount == 0:
        conn.close()
        raise HTTPException(status_code=404, detail="审批记录不存在")
    conn.commit()
    conn.close()
    return {"code": 200, "message": "已拒绝该答题申请"}

# ================== 新增：人员信息修改审批 & 消息提醒 API ==================

# 1. 获取修改申请列表（管理员）
@app.get("/api/admin/record-updates")
def get_record_updates(admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute('''
        SELECT 
            ru.id as update_id, ru.record_id, ru.user_id, ru.status, ru.created_at as apply_time,
            ru.name as new_name, ru.nation as new_nation, ru.id_card as new_id_card, ru.phone as new_phone,
            ru.address as new_address, ru.job as new_job, ru.education as new_education, ru.region_auth as new_region_auth,
            ru.exam_project as new_exam_project, ru.certificate_work_item as new_certificate_work_item, ru.certificate_expiry as new_certificate_expiry, ru.welder_code as new_welder_code, ru.team as new_team, ru.remark as new_remark,
            ru.photo_path as new_photo_path, ru.id_card_img_path as new_id_card_img_path,
            r.name as old_name, r.nation as old_nation, r.id_card as old_id_card, r.phone as old_phone,
            r.address as old_address, r.job as old_job, r.education as old_education, r.region_auth as old_region_auth,
            r.exam_project as old_exam_project, r.certificate_work_item as old_certificate_work_item, r.certificate_expiry as old_certificate_expiry, r.welder_code as old_welder_code, r.team as old_team, r.remark as old_remark,
            r.photo_path as old_photo_path, r.word_path as old_word_path,
            COALESCE(NULLIF(r.company, ''), u.company, '') as old_company
        FROM record_updates ru
        LEFT JOIN records r ON ru.record_id = r.id
        LEFT JOIN users u ON ru.user_id = u.id
        ORDER BY CASE WHEN ru.status='pending' THEN 0 ELSE 1 END, ru.created_at DESC
    ''')
    updates = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return {"code": 200, "data": updates}

# 2. 批准人员信息修改申请（管理员）
@app.post("/api/admin/record-updates/{update_id}/approve")
def approve_record_update(update_id: int, admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    cursor.execute("SELECT * FROM record_updates WHERE id = ?", (update_id,))
    update_req = cursor.fetchone()
    if not update_req:
        conn.close()
        raise HTTPException(status_code=404, detail="申请记录不存在")
        
    if update_req['status'] != 'pending':
        conn.close()
        raise HTTPException(status_code=400, detail="该申请已被处理")
        
    record_id = update_req['record_id']
    user_id = update_req['user_id']
    
    cursor.execute("SELECT * FROM records WHERE id = ?", (record_id,))
    record = cursor.fetchone()
    
    if not record:
        conn.close()
        raise HTTPException(status_code=404, detail="对应的培训人员记录不存在")

    company = record['company'] or ''
        
    # 处理头像照片的转正和旧照物理删除
    final_photo_path = record['photo_path']
    new_photo_req = update_req['photo_path']
    if new_photo_req and new_photo_req != record['photo_path']:
        if os.path.exists(new_photo_req):
            formal_filename = os.path.basename(new_photo_req).replace("temp_update_record_", "")
            formal_photo_path = os.path.join(UPLOAD_DIR, formal_filename).replace('\\', '/')
            try:
                os.rename(new_photo_req, formal_photo_path)
                final_photo_path = formal_photo_path
            except Exception:
                final_photo_path = new_photo_req
                
            if record['photo_path'] and os.path.exists(record['photo_path']):
                try: os.remove(record['photo_path'])
                except: pass
                
    # 处理新身份证裁剪图片的转正
    new_id_card = update_req['id_card']
    idcard_save_dir = "uploads/idcards"
    os.makedirs(idcard_save_dir, exist_ok=True)
    perm_id_img_path = os.path.join(idcard_save_dir, f"{new_id_card}.png").replace('\\', '/')
    
    temp_id_card_img_path = update_req['id_card_img_path']
    if temp_id_card_img_path and os.path.exists(temp_id_card_img_path):
        try:
            shutil.copy2(temp_id_card_img_path, perm_id_img_path)
            try: os.remove(temp_id_card_img_path)
            except: pass
        except Exception as e:
            print(f"Error copying idcard image during approval: {e}")
            
    # 解析新身份证信息并重新生成 Word 登记卡
    gender, age = parse_id_card(new_id_card)
    new_word_path = record['word_path']
    if os.path.exists(perm_id_img_path):
        try:
            record_data = {
                "姓名": update_req['name'],
                "性别": gender,
                "年龄": age,
                "联系电话": update_req['phone'],
                "岗位": update_req['job'],
                "常住地址": update_req['address'],
                "工作单位": company,
                "created_at": record['created_at']
            }
            new_word_path = generate_record_card(record_data, perm_id_img_path)
            
            if record['word_path'] and new_word_path != record['word_path'] and os.path.exists(record['word_path']):
                try: os.remove(record['word_path'])
                except: pass
        except Exception as e:
            print(f"Error regenerating word card during approval: {e}")
            
    # 更新 records 记录
    cursor.execute('''
        UPDATE records 
        SET name = ?, nation = ?, id_card = ?, phone = ?, address = ?, job = ?, education = ?, region_auth = ?, exam_project = ?, certificate_work_item = ?, certificate_expiry = ?, welder_code = ?, team = ?, remark = ?, gender = ?, age = ?, photo_path = ?, word_path = ?
        WHERE id = ?
    ''', (
        update_req['name'], update_req['nation'], new_id_card, update_req['phone'], update_req['address'],
        update_req['job'], update_req['education'], update_req['region_auth'], update_req['exam_project'], update_req['certificate_work_item'], update_req['certificate_expiry'], update_req['welder_code'], update_req['team'], update_req['remark'], gender, age, final_photo_path, new_word_path,
        record_id
    ))
    
    # 更新申请状态
    cursor.execute("UPDATE record_updates SET status = 'approved' WHERE id = ?", (update_id,))
    
    conn.commit()
    conn.close()
    return {"code": 200, "message": "审批已通过，人员信息已更新"}

# 3. 拒绝人员信息修改申请（管理员）
@app.post("/api/admin/record-updates/{update_id}/reject")
def reject_record_update(update_id: int, admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    cursor.execute("SELECT * FROM record_updates WHERE id = ?", (update_id,))
    update_req = cursor.fetchone()
    if not update_req:
        conn.close()
        raise HTTPException(status_code=404, detail="申请记录不存在")
        
    if update_req['status'] != 'pending':
        conn.close()
        raise HTTPException(status_code=400, detail="该申请已被处理")
        
    record_id = update_req['record_id']
    cursor.execute("SELECT photo_path FROM records WHERE id = ?", (record_id,))
    record = cursor.fetchone()
    
    # 物理删除临时生成的照片
    temp_photo_path = update_req['photo_path']
    if temp_photo_path and record and temp_photo_path != record['photo_path']:
        if os.path.exists(temp_photo_path):
            try: os.remove(temp_photo_path)
            except: pass
            
    # 物理删除临时身份证照片
    temp_id_card_img_path = update_req['id_card_img_path']
    if temp_id_card_img_path and os.path.exists(temp_id_card_img_path):
        try: os.remove(temp_id_card_img_path)
        except: pass
        
    cursor.execute("UPDATE record_updates SET status = 'rejected' WHERE id = ?", (update_id,))
    conn.commit()
    conn.close()
    return {"code": 200, "message": "审批已拒绝，原人员信息保持不变"}

# 4. 获取管理员消息提醒数（答题没有数据的提醒 + 超过7天修改审批）
@app.get("/api/admin/badge-count")
def get_badge_count(admin = Depends(get_admin_user)):
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    
    cursor.execute("SELECT COUNT(*) FROM exam_approvals WHERE status = 'pending'")
    exam_pending = cursor.fetchone()[0]
    
    cursor.execute("SELECT COUNT(*) FROM record_updates WHERE status = 'pending'")
    record_pending = cursor.fetchone()[0]
    
    try:
        cursor.execute("SELECT COUNT(*) FROM users WHERE role != 'admin' AND status = 'pending' AND is_deleted = 0")
        user_pending = cursor.fetchone()[0]
    except sqlite3.OperationalError:
        try:
            cursor.execute("SELECT COUNT(*) FROM users WHERE role != 'admin' AND status = 'pending'")
            user_pending = cursor.fetchone()[0]
        except sqlite3.OperationalError:
            user_pending = 0
    
    conn.close()
    return {
        "code": 200,
        "data": {
            "exam_pending": exam_pending,
            "record_pending": record_pending,
            "user_pending": user_pending,
            "total": exam_pending + record_pending + user_pending
        }
    }

# =========================================================================

# 获取试题（无需登录）
@app.get("/api/get_questions")
def get_questions(file: str):
    if not is_exam_open():
        raise HTTPException(status_code=403, detail="当前非考试开放时间，禁止获取试卷")

    # S6: 白名单校验——只允许 configs 中已配置的题库文件名，杜绝路径遍历
    allowed_files = set(get_exam_file_map().values())
    if file not in allowed_files:
        raise HTTPException(status_code=400, detail="非法或未知的试题文件")

    # 构建完整路径
    shiti_dir = 'shiti'
    file_path = os.path.join(shiti_dir, file)
    
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="试题文件不存在")
    
    try:
        # 只下发题干、题型和选项，不泄露正确答案或解析。
        fields = ("id", "question", "question_type", "options")
        questions = [
            {field: question[field] for field in fields}
            for question in get_exam_bank_questions(file)
        ]
        return {"code": 200, "data": questions}
    except HTTPException:
        raise
    except Exception as e:
        print(f"读取试题失败: {e}")
        raise HTTPException(status_code=500, detail="读取试题失败")

# 保存答题记录（防作弊后端判分）
def _process_signature_data_url(signature_data: str) -> Image.Image:
    """校验手写签名 Data URL 非空、含有效笔迹并裁切为透明背景 PNG 图像。"""
    sig_str = (signature_data or '').strip()
    if not sig_str:
        raise HTTPException(status_code=400, detail="请签字后提交")
    if ',' not in sig_str or not sig_str.lower().startswith('data:image/'):
        raise HTTPException(status_code=400, detail="签名图片格式不正确")
    header, b64_payload = sig_str.split(',', 1)
    if 'base64' not in header.lower():
        raise HTTPException(status_code=400, detail="签名编码格式不正确")
    try:
        raw_bytes = base64.b64decode(b64_payload, validate=True)
    except Exception:
        raise HTTPException(status_code=400, detail="签名图片解码失败")
    if len(raw_bytes) == 0 or len(raw_bytes) > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="签名图片体积异常或超过 2MB 限制")

    try:
        img = Image.open(io.BytesIO(raw_bytes)).convert("RGBA")
        arr = np.array(img)
    except Exception:
        raise HTTPException(status_code=400, detail="无法识别签名图片内容")

    # 同时兼容白底黑字与透明底黑字画布：有效笔迹要求 alpha > 20 且非纯白
    alpha = arr[:, :, 3]
    min_rgb = np.min(arr[:, :, :3], axis=2)
    ink_mask = (alpha > 20) & (min_rgb < 240)
    ink_pixels = int(np.count_nonzero(ink_mask))
    if ink_pixels < 40:
        raise HTTPException(status_code=400, detail="请签字后提交")

    # 清除白底为透明背景，裁切至笔迹范围并保留适度边距
    arr[~ink_mask, 3] = 0
    ys, xs = np.where(ink_mask)
    h, w = arr.shape[:2]
    pad = 12
    x0 = max(0, int(xs.min()) - pad)
    y0 = max(0, int(ys.min()) - pad)
    x1 = min(w, int(xs.max()) + pad + 1)
    y1 = min(h, int(ys.max()) + pad + 1)
    clean_img = Image.fromarray(arr[y0:y1, x0:x1], mode="RGBA")
    if clean_img.width > 800:
        new_height = max(1, round(clean_img.height * (800 / clean_img.width)))
        clean_img = clean_img.resize((800, new_height), Image.Resampling.LANCZOS)
    return clean_img


# 保存答题记录（防作弊后端判分 + 交卷前强制手写签字）
@app.post("/api/save_exam_record")
def save_exam_record(data: dict):
    if not is_exam_open():
        raise HTTPException(status_code=403, detail="当前非考试开放时间，禁止提交答卷")
    conn = None
    sig_path = None
    try:
        name = (data.get('name') or '').strip()
        company = (data.get('company') or '').strip()
        id_last6 = (data.get('id_last6') or '').strip()
        exam_type = data.get('exam_type')
        duration = data.get('duration')
        started_at = (data.get('started_at') or '').strip()[:32] or None
        user_answers = data.get('answers', [])
        signature_data = (data.get('signature_data') or '').strip()

        if not name or not exam_type or len(id_last6) != 6:
            raise HTTPException(status_code=400, detail="缺少必要信息")

        # 强制校验本人手写签字，未签字或空白签字直接拦截，绝不写入成绩
        clean_sig_img = _process_signature_data_url(signature_data)

        # 1. 在后端重新加载正确答案，确保防作弊安全性（使用缓存优化）
        file_name = get_exam_file_map().get(exam_type)
        if not file_name:
            raise HTTPException(status_code=400, detail="未知的考试类型")
        questions = get_exam_bank_questions(file_name)
        questions_by_id = {q['id']: q for q in questions}
        questions_by_text = {q['question']: q for q in questions}

        # 2. 对比计分
        correct_count = 0
        details = []
        for ua in user_answers:
            q_text = ua.get('question', '').strip()
            user_ans = ua.get('user_answer', '').strip()
            # 使用 Excel 行号区分同名题目；兼容尚未刷新页面的旧版考生。
            question = (questions_by_id.get(ua['question_id']) if 'question_id' in ua
                        else questions_by_text.get(q_text))
            if not question or question['question'] != q_text:
                raise HTTPException(status_code=400, detail="题库已更新或题目无效，请重新开始考试")
            correct_ans = question['correct_answer']
            normalized = normalize_exam_answer(user_ans, question['question_type'], question['options'])
            is_correct_bool = bool(normalized) and normalized == correct_ans
            if is_correct_bool:
                correct_count += 1

            details.append({
                "question": q_text,
                "question_type": question['question_type'],
                "options": question['options'],
                "user_answer": normalized or user_ans,
                "correct_answer": correct_ans,
                "is_correct": 1 if is_correct_bool else 0
            })

        total_questions = len(user_answers)
        score = round((correct_count / total_questions) * 100) if total_questions > 0 else 0
        answered_count = len([a for a in user_answers if a.get('user_answer')])

        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        # Never trust the company sent by the browser for an existing trainee.
        # Serialize eligibility checks and inserts so simultaneous submissions cannot exceed the limit.
        cursor.execute("BEGIN IMMEDIATE")
        # The newest training record is the source of truth for the exam unit.
        latest_training = get_latest_training_record(cursor, name, id_last6)
        if latest_training:
            company = latest_training['training_company'] or ''
        else:
            cursor.execute('''
                SELECT 1 FROM exam_approvals
                WHERE name = ? AND id_last6 = ? AND status = 'approved'
                ORDER BY created_at DESC LIMIT 1
            ''', (name, id_last6))
            if not cursor.fetchone():
                raise HTTPException(status_code=403, detail="请先完成身份验证")

        if not company:
            raise HTTPException(status_code=400, detail="缺少工作单位")

        # 服务端再次强制校验，避免绕过页面直接提交重复答卷。
        attempts = get_exam_attempts(cursor, name, id_last6, exam_type)
        passed = next((row for row in attempts if row['score'] >= EXAM_PASSING_SCORE), None)
        if passed:
            raise HTTPException(
                status_code=409,
                detail=f"您已在{exam_type}考试中取得{passed['score']}分，已合格，不能重新答题"
            )
        if len(attempts) >= EXAM_MAX_ATTEMPTS:
            raise HTTPException(status_code=409, detail="初考及补考均未通过，考试已结束")

        # 防刷题限制：同一姓名+单位+科目交卷后 2 分钟内不能再次提交。
        cursor.execute('''
            SELECT created_at FROM exam_records
            WHERE name = ? AND company = ? AND exam_type = ?
            ORDER BY created_at DESC LIMIT 1
        ''', (name, company, exam_type))
        recent = cursor.fetchone()
        if recent and recent[0]:
            try:
                last_time = datetime.strptime(str(recent[0])[:19], "%Y-%m-%d %H:%M:%S")
                if (beijing_now() - last_time).total_seconds() < 120:
                    raise HTTPException(status_code=429, detail="刚交卷后需等待 2 分钟才能再次提交")
            except HTTPException:
                raise
            except Exception:
                pass  # 时间解析失败则放行，不阻塞正常流程

        # 插入答题记录并原子落盘本人手写签字
        created_at_str = beijing_now().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute('''
            INSERT INTO exam_records (name, company, id_last6, exam_type, score, answered_count, correct_count, duration, started_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (name, company, id_last6, exam_type, score, answered_count, correct_count, duration, started_at, created_at_str))

        record_id = cursor.lastrowid

        # 插入答题详情
        for d in details:
            cursor.execute('''
                INSERT INTO exam_details (exam_record_id, question, question_type, options_json, user_answer, correct_answer, is_correct)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (record_id, d["question"], d["question_type"], json.dumps(d["options"], ensure_ascii=False),
                  d["user_answer"], d["correct_answer"], d["is_correct"]))

        os.makedirs(SIGNATURES_DIR, exist_ok=True)
        filename = f"sign_{record_id}_{uuid.uuid4().hex[:12]}.png"
        sig_path = os.path.join(SIGNATURES_DIR, filename).replace('\\', '/')
        clean_sig_img.save(sig_path, format="PNG")
        cursor.execute(
            "UPDATE exam_records SET signature_path = ?, signed_at = ? WHERE id = ?",
            (sig_path, created_at_str, record_id),
        )

        conn.commit()
        conn.close()
        conn = None

        is_passed = score >= EXAM_PASSING_SCORE

        return {
            "code": 200,
            "message": "答题记录与手写签字保存成功",
            "data": {
                "exam_record_id": record_id,
                "name": name,
                "company": company,
                "exam_type": exam_type,
                "duration": duration,
                "score": score,
                "correct_count": correct_count,
                "answered_count": answered_count,
                "total_count": total_questions,
                "passed": is_passed,
                "can_retake": not is_passed and len(attempts) + 1 < EXAM_MAX_ATTEMPTS,
                "need_sign": False,
                "signed": True,
                "signed_at": created_at_str,
                "signature_url": f"/{sig_path}",
                "sign_token": "",
                "created_at": created_at_str,
            }
        }
    except HTTPException:
        if sig_path:
            _remove_managed_upload(sig_path)
        if conn:
            try:
                conn.rollback()
                conn.close()
            except Exception:
                pass
        raise  # L2: 保留 400/403/429 等具体错误，不被通用异常吞掉
    except Exception as e:
        print(f"保存答题记录失败: {e}")
        if sig_path:
            _remove_managed_upload(sig_path)
        if conn:  # L7: 异常时回滚，避免产生有主记录无详情的脏数据
            try:
                conn.rollback()
                conn.close()
            except Exception:
                pass
        raise HTTPException(status_code=500, detail="保存答题记录与后端判分失败")


@app.post("/api/exam/sign")
def sign_exam_record(data: dict):
    """历史已合格未签字记录补签接口：校验笔迹非空并落盘透明 PNG。"""
    try:
        exam_record_id = int(data.get('exam_record_id') or 0)
    except (TypeError, ValueError):
        exam_record_id = 0
    sign_token = (data.get('sign_token') or '').strip()
    signature_data = (data.get('signature_data') or '').strip()

    if exam_record_id <= 0 or not sign_token or not signature_data:
        raise HTTPException(status_code=400, detail="缺少签字参数")

    token_info = verify_exam_sign_token(sign_token, exam_record_id)
    if not token_info:
        raise HTTPException(status_code=403, detail="签字凭证无效或已过期，请重新验证后补签")

    clean_img = _process_signature_data_url(signature_data)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM exam_records WHERE id = ?", (exam_record_id,))
        exam_row = cursor.fetchone()
        if not exam_row:
            raise HTTPException(status_code=404, detail="未找到对应的考试记录")
        if int(exam_row['score'] or 0) < EXAM_PASSING_SCORE:
            raise HTTPException(status_code=400, detail="该次考试尚未达到合格分数线，无需签字")
        if str(exam_row['name'] or '').strip() != token_info['name'] or (
            str(exam_row['id_last6'] or '').strip() and str(exam_row['id_last6'] or '').strip() != token_info['id_last6']
        ):
            raise HTTPException(status_code=403, detail="考生身份与签字凭证不一致")

        os.makedirs(SIGNATURES_DIR, exist_ok=True)
        filename = f"sign_{exam_record_id}_{uuid.uuid4().hex[:12]}.png"
        sig_path = os.path.join(SIGNATURES_DIR, filename).replace('\\', '/')
        clean_img.save(sig_path, format="PNG")
        signed_at = beijing_now().strftime("%Y-%m-%d %H:%M:%S")
        old_sig = exam_row['signature_path']

        cursor.execute(
            "UPDATE exam_records SET signature_path = ?, signed_at = ? WHERE id = ?",
            (sig_path, signed_at, exam_record_id),
        )
        conn.commit()
        if old_sig and old_sig != sig_path:
            _remove_managed_upload(old_sig)

        return {
            "code": 200,
            "message": "手写签字确认成功",
            "data": {
                "exam_record_id": exam_record_id,
                "signed": True,
                "signed_at": signed_at,
                "signature_url": f"/{sig_path}",
            },
        }
    finally:
        conn.close()

# 获取答题记录列表（管理员权限）
@app.get("/api/admin/exam_records")
def get_exam_records(company: str = '', exam_type: str = '', name: str = '', 
                     page: int = 1, limit: int = 20,
                     current_user = Depends(get_admin_user)):
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        base_query = "FROM exam_records WHERE 1=1"
        params = []
        
        if company:
            base_query += " AND company LIKE ?"
            params.append(f"%{company}%")
        if exam_type:
            base_query += " AND exam_type = ?"
            params.append(exam_type)
        if name:
            # 手机端合并搜索：姓名、工作单位、身份证后六位及科目均可查。
            keyword = f"%{name}%"
            base_query += " AND (name LIKE ? OR company LIKE ? OR exam_type LIKE ? OR EXISTS (SELECT 1 FROM records r WHERE r.name = exam_records.name AND r.company = exam_records.company AND (r.id_card LIKE ? OR r.phone LIKE ?)))"
            params.extend([keyword, keyword, keyword, keyword, keyword])
            
        # 查出全部符合条件的记录，以便在内存中去重合并多次答题
        query = f"SELECT * {base_query} ORDER BY created_at DESC"
        cursor.execute(query, params)
        records = cursor.fetchall()
        
        grouped = {}
        for r in records:
            is_passed = 1 if int(r['score'] or 0) >= EXAM_PASSING_SCORE else 0
            sig_path = (r['signature_path'] or '').strip() if 'signature_path' in r.keys() else ''
            has_sig = bool(_managed_upload_path(sig_path))
            is_signed = 1 if has_sig else 0
            signed_at = (r['signed_at'] or '') if 'signed_at' in r.keys() else ''
            signature_url = f"/{sig_path.replace(os.sep, '/')}" if has_sig else ''
            id_last6_val = (r['id_last6'] or '') if 'id_last6' in r.keys() else ''
            key = (r['name'], r['company'], r['exam_type'])
            if key not in grouped:
                grouped[key] = {
                    "id": r['id'],
                    "name": r['name'],
                    "company": r['company'],
                    "id_last6": id_last6_val,
                    "exam_type": r['exam_type'],
                    "score": r['score'],
                    "answered_count": r['answered_count'],
                    "correct_count": r['correct_count'],
                    "duration": r['duration'],
                    "created_at": r['created_at'],
                    "is_passed": is_passed,
                    "is_signed": is_signed,
                    "signed_at": signed_at,
                    "signature_url": signature_url,
                    "history": []
                }
            grouped[key]["history"].append({
                "id": r['id'],
                "score": r['score'],
                "answered_count": r['answered_count'],
                "correct_count": r['correct_count'],
                "duration": r['duration'],
                "created_at": r['created_at'],
                "is_passed": is_passed,
                "is_signed": is_signed,
                "signed_at": signed_at,
                "signature_url": signature_url,
            })
            
        grouped_list = list(grouped.values())
        total = len(grouped_list)
        
        # 进行分页
        if limit > 0:
            offset = (page - 1) * limit
            paginated_records = grouped_list[offset : offset + limit]
        else:
            paginated_records = grouped_list
            
        conn.close()
        
        return {
            "code": 200, 
            "data": paginated_records,
            "total": total,
            "page": page,
            "limit": limit
        }
    except Exception as e:
        print(f"获取答题记录失败: {e}")
        raise HTTPException(status_code=500, detail="获取答题记录失败")

# 获取答题详情（管理员权限）
@app.get("/api/admin/exam_record_detail/{record_id}")
def get_exam_record_detail(record_id: int, current_user = Depends(get_admin_user)):
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        # 获取主记录
        cursor.execute("SELECT * FROM exam_records WHERE id = ?", (record_id,))
        record = cursor.fetchone()
        
        if not record:
            raise HTTPException(status_code=404, detail="答题记录不存在")
        
        # 获取详情
        cursor.execute("SELECT * FROM exam_details WHERE exam_record_id = ? ORDER BY id", (record_id,))
        details = cursor.fetchall()
        
        detail_list = [exam_detail_from_row(d) for d in details]

        ex_last6 = (record['id_last6'] or '').strip() if 'id_last6' in record.keys() else ''
        matched_record_id = None
        if ex_last6:
            cursor.execute(
                "SELECT id FROM records WHERE name = ? AND SUBSTR(id_card, -6) = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                (record['name'], ex_last6),
            )
            matched_row = cursor.fetchone()
            if matched_row:
                matched_record_id = int(matched_row['id'])
        if matched_record_id is None:
            cursor.execute(
                "SELECT id FROM records WHERE name = ? AND company = ? ORDER BY created_at DESC, id DESC LIMIT 1",
                (record['name'], record['company']),
            )
            matched_row = cursor.fetchone()
            if matched_row:
                matched_record_id = int(matched_row['id'])

        sig_path = (record['signature_path'] or '').strip() if 'signature_path' in record.keys() else ''
        has_sig = bool(_managed_upload_path(sig_path))
        
        conn.close()
        
        return {"code": 200, "data": {
            "id": record['id'],
            "name": record['name'],
            "company": record['company'],
            "id_last6": ex_last6,
            "exam_type": record['exam_type'],
            "score": record['score'],
            "answered_count": record['answered_count'],
            "correct_count": record['correct_count'],
            "duration": record['duration'],
            "started_at": (record['started_at'] or '') if 'started_at' in record.keys() else '',
            "created_at": record['created_at'],
            "is_passed": 1 if int(record['score'] or 0) >= EXAM_PASSING_SCORE else 0,
            "is_signed": 1 if has_sig else 0,
            "signed_at": (record['signed_at'] or '') if 'signed_at' in record.keys() else '',
            "signature_url": f"/{sig_path.replace(os.sep, '/')}" if has_sig else '',
            "matched_record_id": matched_record_id,
            "details": detail_list
        }}
    except HTTPException:
        raise
    except Exception as e:
        print(f"获取答题详情失败: {e}")
        raise HTTPException(status_code=500, detail="获取答题详情失败")

# 导出答题过程 Word（仅管理员）
@app.get("/api/admin/exam_records/{record_id}/download")
def download_exam_record(record_id: int, admin = Depends(get_admin_user)):
    from docx import Document
    from docx.shared import Pt, RGBColor, Inches
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    import io
    import urllib.parse
    from fastapi.responses import StreamingResponse
    
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    # 查 exam_records
    cursor.execute("SELECT * FROM exam_records WHERE id = ?", (record_id,))
    record = cursor.fetchone()
    if not record:
        conn.close()
        raise HTTPException(status_code=404, detail="未找到对应的答题记录")
        
    # 查 exam_details
    cursor.execute("SELECT * FROM exam_details WHERE exam_record_id = ? ORDER BY id", (record_id,))
    details = cursor.fetchall()
    conn.close()
    
    doc = Document()
    
    # 设置大标题
    title = doc.add_paragraph()
    title_run = title.add_run("在线答题过程及详情报告")
    title_run.font.size = Pt(16)
    title_run.bold = True
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    
    # 基本信息表格
    table = doc.add_table(rows=4, cols=4)
    table.style = 'Table Grid'
    
    # 表格内容填充
    def set_cell_text(row_idx, col_idx, label, val):
        row = table.rows[row_idx]
        row.cells[col_idx].text = label
        row.cells[col_idx].paragraphs[0].runs[0].bold = True
        row.cells[col_idx+1].text = str(val or "")
        
    set_cell_text(0, 0, "姓名", record['name'])
    set_cell_text(0, 2, "工作单位", record['company'] or "暂无单位")
    set_cell_text(1, 0, "考试科目", record['exam_type'])
    
    is_pass = int(record['score'] or 0) >= EXAM_PASSING_SCORE
    set_cell_text(1, 2, "得分", f"{record['score']}分 ({'通过' if is_pass else '未通过'})")
    
    set_cell_text(2, 0, "答题用时", record['duration'])
    set_cell_text(2, 2, "提交时间", record['created_at'])

    sig_fs = _managed_upload_path(record['signature_path'] if 'signature_path' in record.keys() else None)
    signed_at_val = (record['signed_at'] or '') if 'signed_at' in record.keys() else ''
    sign_label = "已手写签字确认" if sig_fs else ("待手写签字" if is_pass else "未达到签字线")
    set_cell_text(3, 0, "签字状态", sign_label)
    set_cell_text(3, 2, "签字时间", signed_at_val or "—")

    if sig_fs:
        sig_p = doc.add_paragraph()
        sig_run = sig_p.add_run("考生手写签字确认：")
        sig_run.bold = True
        try:
            doc.add_picture(sig_fs, width=Inches(2.2))
        except Exception:
            pass
    
    doc.add_paragraph() # 空行
    
    # 答题详情
    h = doc.add_paragraph()
    h_run = h.add_run("答题详情记录")
    h_run.bold = True
    h_run.font.size = Pt(12)
    
    for idx, item in enumerate(details):
        item = exam_detail_from_row(item)
        p = doc.add_paragraph()
        p.add_run(f"{idx + 1}. 【{item['question_type']}】{item['question']}\n").bold = True
        for key, value in item['options'].items():
            p.add_run(f"   {key + '. ' if item['question_type'] != '判断题' else ''}{value}\n")
        
        user_ans = item['user_answer']
        corr_ans = item['correct_answer']
        is_correct = item['is_correct'] == 1
        
        p.add_run("   您的答案：")
        user_run = p.add_run(f"{user_ans}")
        if is_correct:
            user_run.font.color.rgb = RGBColor(16, 185, 129) # 绿
        else:
            user_run.font.color.rgb = RGBColor(239, 68, 68) # 红
            
        p.add_run("    正确答案：")
        p.add_run(f"{corr_ans}").font.color.rgb = RGBColor(16, 185, 129)
        
        p.add_run("    判定结果：")
        res_run = p.add_run("回答正确" if is_correct else "回答错误")
        res_run.bold = True
        if is_correct:
            res_run.font.color.rgb = RGBColor(16, 185, 129)
        else:
            res_run.font.color.rgb = RGBColor(239, 68, 68)
            
    # 输出到 stream
    file_stream = io.BytesIO()
    doc.save(file_stream)
    file_stream.seek(0)
    
    filename = f"{record['company'] or '单位'}_{record['name']}_{record['exam_type']}答题详情.docx"
    encoded_filename = urllib.parse.quote(filename)
    headers = {
        'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_filename}"
    }
    return StreamingResponse(
        file_stream, 
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document", 
        headers=headers
    )


# ---------------- 静态页面路由 ----------------

# 托管 uploads 目录以查看照片
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")
app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/", response_class=HTMLResponse)
def index():
    with open("static/login.html", "r", encoding="utf-8") as f:
        return f.read()

@app.get("/login", response_class=HTMLResponse)
def get_login():
    with open("static/login.html", "r", encoding="utf-8") as f:
        return f.read()

@app.get("/client", response_class=HTMLResponse)
def get_client():
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    with open("static/client.html", "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read(), headers=headers)

@app.get("/welding-skill-exam", response_class=HTMLResponse)
def get_welding_skill_exam():
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    with open("static/welding_skill_exam.html", "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read(), headers=headers)

@app.get("/ndt", response_class=HTMLResponse)
def get_ndt():
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    with open("static/ndt.html", "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read(), headers=headers)

@app.get("/admin", response_class=HTMLResponse)
def get_admin():
    headers = {
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
        "Expires": "0"
    }
    with open("static/admin.html", "r", encoding="utf-8") as f:
        return HTMLResponse(content=f.read(), headers=headers)

# 获取可用岗位/工种列表（公开接口，供客户端动态加载及筛选使用）
@app.get("/api/job_types")
def get_job_types():
    default_jobs = '普工,木工,泥工,钢筋工,电焊工,电工,安拆工,塔吊司机,吊车司机,信号工,电梯司机,管理人员,安全员'
    jobs_str = get_config('job_types', default_jobs)
    configured_list = [j.strip() for j in jobs_str.split(',') if j.strip()]
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT DISTINCT TRIM(job) FROM records WHERE job IS NOT NULL AND TRIM(job) != ''")
    db_jobs = [row[0] for row in cursor.fetchall() if row[0]]
    conn.close()
    all_jobs = list(dict.fromkeys(configured_list + db_jobs))
    return {"code": 200, "job_types": all_jobs}

# 获取可用岗位列表（仅管理员，供管理端筛选器使用）
@app.get("/api/admin/jobs")
def get_admin_jobs(admin = Depends(get_admin_user)):
    return get_job_types()

# 获取可用区域列表（公开接口，无需登录）
@app.get("/api/regions")
def get_regions():
    regions_str = get_config('regions', '三元肥,尿素塔')
    regions_list = [r.strip() for r in regions_str.split(',') if r.strip()]
    return {"code": 200, "regions": regions_list}

# 获取考试科目列表（无需登录，供考生和管理员使用）
@app.get("/api/exam_subjects")
def get_exam_subjects():
    subjects = get_exam_subjects_list()
    # 首次访问时把默认配置写入数据库（保持原行为）
    if not get_config('exam_subjects', ''):
        save_exam_subjects_list(subjects)
    return {"code": 200, "data": subjects}

# 增加新考试科目（仅管理员）
@app.post("/api/admin/add_exam_subject")
def add_exam_subject(name: str = Form(...), admin = Depends(get_admin_user)):
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="科目名称不能为空")

    subjects = get_exam_subjects_list()

    # 检查重名
    for s in subjects:
        if s['name'] == name:
            raise HTTPException(status_code=400, detail="该科目已存在")

    # 新科目文件名直接设为 科目名.xlsx
    subjects.append({"name": name, "file": f"{name}.xlsx"})
    save_exam_subjects_list(subjects)

    return {"code": 200, "message": "科目增加成功", "data": subjects}

# 删除考试科目（仅管理员）
@app.post("/api/admin/delete_exam_subject")
def delete_exam_subject(name: str = Form(...), admin = Depends(get_admin_user)):
    _require_primary_admin(admin)
    name = name.strip()
    subjects = get_exam_subjects_list()

    # 过滤掉要删除的科目
    new_subjects = [s for s in subjects if s['name'] != name]
    if len(new_subjects) == len(subjects):
        raise HTTPException(status_code=404, detail="未找到该科目")

    save_exam_subjects_list(new_subjects)
    return {"code": 200, "message": "科目删除成功", "data": new_subjects}

# 获取考试配置（仅管理员）
@app.get("/api/admin/storage-cleanup/preview")
def preview_storage_cleanup(
    start_date: str,
    end_date: str,
    admin = Depends(get_admin_user)
):
    """Preview a destructive cleanup without modifying database rows or files."""
    _require_primary_admin(admin)
    start_date, end_date = _parse_cleanup_dates(start_date, end_date)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        plan = _build_storage_cleanup_plan(conn.cursor(), start_date, end_date)
        return {
            "code": 200,
            "data": {
                "start_date": start_date,
                "end_date": end_date,
                "record_count": len(plan['records']),
                "update_request_count": len(plan['updates']),
                "file_count": len(plan['files']),
                "estimated_bytes": plan['estimated_bytes'],
                "file_counts": plan['file_counts'],
                "exam_records_kept": True
            }
        }
    finally:
        conn.close()


@app.post("/api/admin/storage-cleanup")
def cleanup_storage(
    start_date: str = Form(...),
    end_date: str = Form(...),
    confirm_phrase: str = Form(...),
    admin = Depends(get_admin_user)
):
    """Permanently remove selected training archives and their managed files."""
    _require_primary_admin(admin)
    if confirm_phrase.strip() != "清理资料":
        raise HTTPException(status_code=400, detail="请输入“清理资料”后才能执行永久清理")

    start_date, end_date = _parse_cleanup_dates(start_date, end_date)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    plan = None
    try:
        cursor = conn.cursor()
        # A write lock ensures the previewed records cannot change midway through
        # cleanup. New records outside the selected range remain unaffected.
        cursor.execute("BEGIN IMMEDIATE")
        plan = _build_storage_cleanup_plan(cursor, start_date, end_date)
        if not plan['records']:
            conn.rollback()
            return {
                "code": 200,
                "message": "所选日期内没有可清理的录入资料",
                "data": {
                    "record_count": 0,
                    "update_request_count": 0,
                    "file_count": 0,
                    "bytes_reclaimed": 0,
                    "exam_records_kept": True
                }
            }

        date_filter = "substr(created_at, 1, 10) >= ? AND substr(created_at, 1, 10) <= ?"
        cursor.execute(
            f"DELETE FROM record_updates WHERE record_id IN (SELECT id FROM records WHERE {date_filter})",
            (start_date, end_date)
        )
        cursor.execute(
            f"DELETE FROM records WHERE {date_filter}",
            (start_date, end_date)
        )
        conn.commit()

        removed_files = 0
        bytes_reclaimed = 0
        failed_files = 0
        for file_path, info in plan['files'].items():
            try:
                os.remove(file_path)
                removed_files += 1
                bytes_reclaimed += info['size']
            except OSError:
                failed_files += 1

        # SQLite keeps freed pages until vacuumed. Checkpoint and vacuum after
        # committing so the storage cleanup actually releases disk space.
        vacuum_error = ''
        try:
            cursor.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            cursor.execute("VACUUM")
        except sqlite3.Error as error:
            vacuum_error = str(error)
            print(f"[Storage cleanup] Database vacuum skipped: {vacuum_error}")

        return {
            "code": 200,
            "message": "资料清理完成",
            "data": {
                "record_count": len(plan['records']),
                "update_request_count": len(plan['updates']),
                "file_count": removed_files,
                "failed_file_count": failed_files,
                "bytes_reclaimed": bytes_reclaimed,
                "database_vacuumed": not bool(vacuum_error),
                "exam_records_kept": True
            }
        }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as error:
        conn.rollback()
        print(f"[Storage cleanup] Failed: {error}")
        raise HTTPException(status_code=500, detail="资料清理失败，未完成的数据库删除已回滚")
    finally:
        conn.close()


@app.get("/api/admin/config")
def get_configs_api(admin = Depends(get_admin_user)):
    default_jobs = '普工,木工,泥工,钢筋工,电焊工,电工,安拆工,塔吊司机,吊车司机,信号工,电梯司机,管理人员,安全员'
    return {
        "code": 200,
        "data": {
            "exam_start_time": get_config('exam_start_time', '08:00:00')[:5],
            "exam_end_time": get_config('exam_end_time', '12:00:00')[:5],
            "regions": get_config('regions', '三元肥,尿素塔'),
            "job_types": get_config('job_types', default_jobs)
        }
    }

# 修改考试配置（仅管理员）
@app.post("/api/admin/config")
def save_config_api(
    start_time: str = Form(...),
    end_time: str = Form(...),
    regions: str = Form(""),
    job_types: str = Form(""),
    admin = Depends(get_admin_user)
):
    if len(start_time) == 5:
        start_time = f"{start_time}:00"
    if len(end_time) == 5:
        end_time = f"{end_time}:00"
        
    try:
        datetime.strptime(start_time, "%H:%M:%S")
        datetime.strptime(end_time, "%H:%M:%S")
    except ValueError:
        raise HTTPException(status_code=400, detail="时间格式不正确")
        
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    try:
        cursor.execute("INSERT OR REPLACE INTO configs (key, value) VALUES ('exam_start_time', ?)", (start_time,))
        cursor.execute("INSERT OR REPLACE INTO configs (key, value) VALUES ('exam_end_time', ?)", (end_time,))
        cursor.execute("INSERT OR REPLACE INTO configs (key, value) VALUES ('regions', ?)", (regions.strip(),))
        cursor.execute("INSERT OR REPLACE INTO configs (key, value) VALUES ('job_types', ?)", (job_types.strip(),))
        conn.commit()
        return {"code": 200, "message": "配置保存成功"}
    except Exception as e:
        print(f"[Error] 保存考试配置失败: {e}")
        raise HTTPException(status_code=500, detail="保存配置失败")
    finally:
        conn.close()

# 修改管理员密码（仅管理员）
@app.post("/api/admin/update_password")
def update_admin_password(
    old_password: str = Form(...),
    new_password: str = Form(...),
    admin = Depends(get_admin_user)
):
    new_password = new_password.strip()
    if len(new_password) < 12 or new_password in ('admin123', 'admin1234'):
        raise HTTPException(status_code=400, detail='管理员新密码至少需要12位，不能使用默认密码')
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT password FROM users WHERE id = ?", (admin['id'],))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="管理员用户不存在")

        stored_pwd = row[0]
        if not verify_pwd(old_password, stored_pwd):
            raise HTTPException(status_code=400, detail="旧密码不正确")

        hashed_pwd = encrypt_pwd(new_password)
        cursor.execute("UPDATE users SET password = ? WHERE id = ?", (hashed_pwd, admin['id']))
        conn.commit()
        return {"code": 200, "message": "密码修改成功"}
    except HTTPException:
        raise  # L3: 保留具体错误，统一用 raise HTTPException 返回正确状态码
    except Exception as e:
        print(f"[Error] 修改管理员密码失败: {e}")
        raise HTTPException(status_code=500, detail="修改密码失败")
    finally:
        conn.close()

@app.post("/api/admin/profile/name")
def update_admin_profile_name(real_name: str = Form(...), admin = Depends(get_admin_user)):
    clean_name = real_name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="姓名不能为空")
    if len(clean_name) > 50:
        raise HTTPException(status_code=400, detail="姓名不能超过50个字符")
    with get_db() as conn:
        conn.execute("UPDATE users SET real_name=? WHERE id=?", (clean_name, admin['id']))
        conn.commit()
    return {"code": 200, "message": "姓名已保存"}

# 获取二级管理员列表（仅超级管理员）
@app.get("/api/admin/sub_admins")
def get_sub_admins(admin = Depends(get_admin_user)):
    if admin['username'] != 'admin':
        raise HTTPException(status_code=403, detail="无权执行此操作，仅限超级管理员")
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id, username, real_name, company, status, role FROM users WHERE role = 'admin' AND username != 'admin'")
        rows = cursor.fetchall()
        sub_admins = []
        for r in rows:
            sub_admins.append({
                "id": r["id"],
                "username": r["username"],
                "real_name": r["real_name"],
                "company": r["company"],
                "status": r["status"],
                "role": r["role"]
            })
        return {"code": 200, "data": sub_admins}
    except Exception as e:
        print(f"[Error] 获取二级管理员列表失败: {e}")
        raise HTTPException(status_code=500, detail="获取列表失败")
    finally:
        conn.close()

# 添加二级管理员（仅超级管理员）
@app.post("/api/admin/add_sub_admin")
def add_sub_admin(
    username: str = Form(...),
    password: str = Form(...),
    real_name: str = Form("二级管理员"),
    company: str = Form("管理部"),
    admin = Depends(get_admin_user)
):
    if admin['username'] != 'admin':
        raise HTTPException(status_code=403, detail="无权执行此操作，仅限超级管理员")
    
    username_clean = username.strip()
    password_clean = password.strip()
    if not username_clean or not password_clean:
        raise HTTPException(status_code=400, detail="用户名和密码不能为空")
    if len(password_clean) < 6:
        raise HTTPException(status_code=400, detail="密码长度不能少于6位")

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM users WHERE username = ?", (username_clean,))
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail="该用户名已存在")
        
        hashed_pwd = encrypt_pwd(password_clean)
        cursor.execute(
            "INSERT INTO users (username, password, real_name, company, status, role) VALUES (?, ?, ?, ?, ?, ?)",
            (username_clean, hashed_pwd, real_name.strip(), company.strip(), 'approved', 'admin')
        )
        conn.commit()
        return {"code": 200, "message": "二级管理员添加成功"}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[Error] 添加二级管理员失败: {e}")
        raise HTTPException(status_code=500, detail="添加失败")
    finally:
        conn.close()

# 删除二级管理员（仅超级管理员）
@app.post("/api/admin/delete_sub_admin")
def delete_sub_admin(
    sub_admin_id: int = Form(...),
    admin = Depends(get_admin_user)
):
    if admin['username'] != 'admin':
        raise HTTPException(status_code=403, detail="无权执行此操作，仅限超级管理员")
    
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT username FROM users WHERE id = ?", (sub_admin_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="该管理员不存在")
        if row[0] == 'admin':
            raise HTTPException(status_code=400, detail="不能删除超级管理员")
        
        cursor.execute("DELETE FROM users WHERE id = ?", (sub_admin_id,))
        conn.commit()
        return {"code": 200, "message": "二级管理员删除成功"}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[Error] 删除二级管理员失败: {e}")
        raise HTTPException(status_code=500, detail="删除失败")
    finally:
        conn.close()

# 修改二级管理员账户名称和密码（仅超级管理员）
@app.post("/api/admin/update_sub_admin")
def update_sub_admin(
    sub_admin_id: int = Form(...),
    new_username: str = Form(...),
    new_password: str = Form(None), # 留空表示不修改
    real_name: str = Form(None),
    company: str = Form(None),
    admin = Depends(get_admin_user)
):
    if admin['username'] != 'admin':
        raise HTTPException(status_code=403, detail="无权执行此操作，仅限超级管理员")
    
    new_username_clean = new_username.strip()
    if not new_username_clean:
        raise HTTPException(status_code=400, detail="用户名不能为空")

    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT username FROM users WHERE id = ?", (sub_admin_id,))
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="该管理员不存在")
        if row[0] == 'admin':
            raise HTTPException(status_code=400, detail="不能在此接口修改超级管理员")

        # 检查新用户名是否冲突 (排除自身)
        cursor.execute("SELECT id FROM users WHERE username = ? AND id != ?", (new_username_clean, sub_admin_id))
        if cursor.fetchone():
            raise HTTPException(status_code=400, detail="用户名已存在")

        if new_password and new_password.strip():
            new_password_clean = new_password.strip()
            if len(new_password_clean) < 6:
                raise HTTPException(status_code=400, detail="密码长度不能少于6位")
            hashed_pwd = encrypt_pwd(new_password_clean)
            cursor.execute(
                "UPDATE users SET username = ?, password = ? WHERE id = ?",
                (new_username_clean, hashed_pwd, sub_admin_id)
            )
        else:
            cursor.execute(
                "UPDATE users SET username = ? WHERE id = ?",
                (new_username_clean, sub_admin_id)
            )
            
        if real_name is not None:
            cursor.execute("UPDATE users SET real_name = ? WHERE id = ?", (real_name.strip(), sub_admin_id))
        if company is not None:
            cursor.execute("UPDATE users SET company = ? WHERE id = ?", (company.strip(), sub_admin_id))
            
        conn.commit()
        return {"code": 200, "message": "二级管理员信息更新成功"}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[Error] 更新二级管理员失败: {e}")
        raise HTTPException(status_code=500, detail="更新失败")
    finally:
        conn.close()

# 考试页面（无需登录）
@app.get("/exam", response_class=HTMLResponse)
def get_exam():
    if not is_exam_open():
        start_str = get_config('exam_start_time', '08:00:00')[:5]
        end_str = get_config('exam_end_time', '12:00:00')[:5]
        return HTMLResponse(content=f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <title>考试未开放</title>
            <style>
                body {{
                    background: #0f172a;
                    color: #e2e8f0;
                    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    height: 100vh;
                    margin: 0;
                }}
                .card {{
                    background: rgba(255, 255, 255, 0.03);
                    border: 1px solid rgba(255, 255, 255, 0.08);
                    padding: 40px;
                    border-radius: 16px;
                    text-align: center;
                    max-width: 420px;
                    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.5);
                    backdrop-filter: blur(12px);
                }}
                .icon {{
                    font-size: 3.5rem;
                    margin-bottom: 20px;
                }}
                h1 {{
                    font-size: 1.6rem;
                    margin-bottom: 15px;
                    background: linear-gradient(to right, #f43f5e, #fb7185);
                    -webkit-background-clip: text;
                    -webkit-text-fill-color: transparent;
                }}
                p {{
                    font-size: 0.95rem;
                    color: #94a3b8;
                    line-height: 1.6;
                    margin: 10px 0;
                }}
                .time-box {{
                    margin-top: 25px;
                    padding: 10px 20px;
                    background: rgba(56, 189, 248, 0.08);
                    border: 1px dashed rgba(56, 189, 248, 0.3);
                    border-radius: 8px;
                    font-weight: 600;
                    color: #38bdf8;
                    display: inline-block;
                }}
            </style>
        </head>
        <body>
            <div class="card">
                <div class="icon">🚫</div>
                <h1>当前非考试开放时间</h1>
                <p>在线答题系统目前处于关闭状态。</p>
                <p>为防范乱答题和非考试时段的非授权提交，请在开放时段访问。</p>
                <div class="time-box">每天 {start_str} - {end_str}</div>
            </div>
        </body>
        </html>
        """, status_code=403)
        
    with open("static/exam.html", "r", encoding="utf-8") as f:
        return HTMLResponse(
            content=f.read(),
            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
        )


def _load_qr_poster_font(size: int):
    for fp in (
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "C:/Windows/Fonts/msyh.ttc",
        "C:/Windows/Fonts/simhei.ttf",
    ):
        if os.path.isfile(fp):
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _render_exam_qr_png(target_url: str, poster: bool = False) -> bytes:
    """使用 ReportLab QRCode 矩阵 + PIL 生成高清考试二维码或可打印海报 PNG。"""
    from reportlab.graphics.barcode import qr as rl_qr

    widget = rl_qr.QrCodeWidget(target_url, barLevel="M")
    widget.qr.make()
    n = widget.qr.getModuleCount()
    border = 4
    scale = 16
    grid = np.full((n + 2 * border, n + 2 * border), 255, dtype=np.uint8)
    for r in range(n):
        for c in range(n):
            if widget.qr.isDark(r, c):
                grid[r + border, c + border] = 0
    qr_size = (n + 2 * border) * scale
    qr_img = (
        Image.fromarray(grid, mode="L")
        .resize((qr_size, qr_size), Image.Resampling.NEAREST)
        .convert("RGB")
    )

    if not poster:
        buf = io.BytesIO()
        qr_img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    W, H = 720, 880
    card = Image.new("RGB", (W, H), (255, 255, 255))
    draw = ImageDraw.Draw(card)
    # 边框与顶部色带
    draw.rectangle([20, 20, W - 20, H - 20], outline=(203, 213, 225), width=2)
    draw.rectangle([20, 20, W - 20, 148], fill=(30, 58, 138))

    title_font = _load_qr_poster_font(38)
    sub_font = _load_qr_poster_font(22)
    url_font = _load_qr_poster_font(20)

    def _draw_centered(text: str, y: int, font, fill):
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        draw.text(((W - tw) // 2, y), text, font=font, fill=fill)

    _draw_centered("焊工理论考核 · 扫码答题", 46, title_font, (255, 255, 255))
    _draw_centered("微信或手机浏览器扫描下方二维码进入答题", 104, sub_font, (219, 234, 254))

    target_qr_px = 560
    qr_resized = qr_img.resize((target_qr_px, target_qr_px), Image.Resampling.NEAREST)
    qr_x = (W - target_qr_px) // 2
    qr_y = 196
    draw.rectangle([qr_x - 10, qr_y - 10, qr_x + target_qr_px + 10, qr_y + target_qr_px + 10], outline=(226, 232, 240), width=2)
    card.paste(qr_resized, (qr_x, qr_y))

    _draw_centered("交卷前须本人手写签字确认 · 成绩自动关联工人档案", 782, sub_font, (51, 65, 85))
    _draw_centered(target_url, 822, url_font, (100, 116, 139))

    buf = io.BytesIO()
    card.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# 动态生成焊工理论考试二维码（免登录，自动适配当前访问域名/IP 与端口）
@app.get("/api/exam/qrcode")
def get_exam_qrcode(request: Request, poster: int = 0, download: int = 0):
    scheme = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    target_url = f"{scheme}://{host}/exam"
    png_bytes = _render_exam_qr_png(target_url, poster=bool(poster))
    headers = {"Cache-Control": "no-store"}
    if download:
        fname = "焊工理论考试二维码(打印版).png" if poster else "焊工理论考试二维码.png"
        headers["Content-Disposition"] = f"attachment; filename*=utf-8''{urllib.parse.quote(fname)}"
    return Response(content=png_bytes, media_type="image/png", headers=headers)

# 诊断服务器环境的调试接口（S3: 收敛为仅管理员可访问，避免公网泄露服务器/数据库信息）
@app.get("/api/debug/check_env")
def check_env(admin = Depends(get_admin_user)):
    # 检查 python-docx 依赖
    try:
        import docx
        docx_msg = "OK"
    except Exception as e:
        docx_msg = f"Error: {str(e)}"
        
    # 检查登记卡模板文件
    template_exists = os.path.exists("登记卡.docx")
    
    # 检查 uploads 目录写入权限
    uploads_writable = False
    uploads_msg = "OK"
    try:
        os.makedirs("uploads/cards", exist_ok=True)
        test_file = "uploads/cards/test_write.txt"
        with open(test_file, "w") as f:
            f.write("test")
        os.remove(test_file)
        uploads_writable = True
    except Exception as e:
        uploads_msg = f"Error: {str(e)}"
    
    # 检查数据库文件
    db_exists = os.path.exists("peixun.db")
    
    # 检查最新 5 条记录的 Word 文件在服务器磁盘上是否真实存在
    recent_files = []
    try:
        conn = sqlite3.connect("peixun.db")
        cursor = conn.cursor()
        cursor.execute("SELECT id, name, word_path FROM records ORDER BY id DESC LIMIT 5")
        rows = cursor.fetchall()
        for r_id, r_name, r_path in rows:
            exists = False
            if r_path:
                exists = os.path.exists(r_path)
            recent_files.append({
                "id": r_id,
                "name": r_name,
                "db_word_path": r_path,
                "actually_exists_on_disk": exists
            })
        conn.close()
    except Exception as e:
        recent_files = [f"DB Query Error: {str(e)}"]
    
    return {
        "python_version": sys.version,
        "python_docx_dependency": docx_msg,
        "template_exists": template_exists,
        "uploads_writable": uploads_writable,
        "uploads_write_error": uploads_msg,
        "database_exists": db_exists,
        "latest_5_records_check": recent_files
    }

# N4: 启动入口统一由 start_server.py 负责，避免维护两份启动逻辑
# 使用方式：python start_server.py
