"""Read and validate theory questions using the Excel import template."""

import json
import re
import unicodedata

import openpyxl


QUESTION_TYPES = {
    "判断": "判断题", "判断题": "判断题",
    "选择": "选择题", "选择题": "选择题",
    "单选": "选择题", "单选题": "选择题",
    "单项选择": "选择题", "单项选择题": "选择题",
    "多选": "多选题", "多选题": "多选题",
    "多项选择": "多选题", "多项选择题": "多选题",
}

JUDGMENT_OPTIONS = {"对": "对", "错": "错"}
JUDGMENT_ANSWERS = {
    "对": "对", "正确": "对", "√": "对", "t": "对", "true": "对",
    "错": "错", "错误": "错", "×": "错", "f": "错", "false": "错",
}


def _cell_text(value):
    return "" if value is None else str(value).strip()


def normalize_exam_answer(value, question_type, options):
    """Canonicalize an answer; return an empty string for an invalid selection."""
    text = unicodedata.normalize("NFKC", _cell_text(value))
    if question_type == "判断题":
        return JUDGMENT_ANSWERS.get(text.lower(), "")

    letters = re.sub(r"[\s,、;，；]+", "", text.upper())
    if not letters or any(letter not in options for letter in letters):
        return ""
    if question_type == "选择题" and len(letters) != 1:
        return ""
    return "".join(sorted(set(letters)))


def read_exam_questions(source):
    """Read columns A–L, including the original row number as the question ID."""
    workbook = openpyxl.load_workbook(source, read_only=True, data_only=True)
    questions = []
    try:
        for number, row in enumerate(
            workbook.active.iter_rows(min_row=2, max_col=12, values_only=True), start=2
        ):
            cells = [_cell_text(value) for value in row]
            if not any(cells):
                continue
            raw_type, question, _, answer = cells[:4]
            question_type = QUESTION_TYPES.get(raw_type)
            if not question_type:
                raise ValueError(f"第 {number} 行：题目类型须为选择、判断或多选")
            if not question or not answer:
                raise ValueError(f"第 {number} 行：题目和正确答案不能为空")
            if question_type == "判断题":
                options = dict(JUDGMENT_OPTIONS)
            else:
                options = {
                    letter: content
                    for letter, content in zip("ABCDEFGH", cells[4:])
                    if content
                }
                if len(options) < 2:
                    raise ValueError(f"第 {number} 行：选择题或多选题至少填写两个选项")
            correct_answer = normalize_exam_answer(answer, question_type, options)
            if not correct_answer:
                raise ValueError(f"第 {number} 行：正确答案与题型或选项不匹配")
            questions.append({
                "id": number,
                "question": question,
                "question_type": question_type,
                "options": options,
                "correct_answer": correct_answer,
            })
    finally:
        workbook.close()
    if not questions:
        raise ValueError("题库文件中未找到有效题目")
    return questions


def exam_detail_from_row(row):
    """Restore saved question metadata; historical records were judgment questions."""
    detail = dict(row)
    question_type = detail.get("question_type") or "判断题"
    options = json.loads(detail.pop("options_json", None) or "{}")
    if question_type == "判断题" and not options:
        options = dict(JUDGMENT_OPTIONS)
    return {
        "question": detail["question"],
        "question_type": question_type,
        "options": options,
        "user_answer": detail["user_answer"],
        "correct_answer": detail["correct_answer"],
        "is_correct": detail["is_correct"],
    }
