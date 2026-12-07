#!/usr/bin/env python3
"""Plan contextual sentence edits and put accepted changes back at their original offsets."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile


LITERAL = (
    r"`+[^`\r\n]+`+"
    r"|\[[^\]\r\n]+\]"
    r"|(?:https?://|www\.)[^\s<>()\[\]\"'“”‘’「」『』《》。，、；：！？]+(?<![.,!?;:])"
    r"|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|(?<![A-Za-z])(?:Mr|Mrs|Ms|Dr|Prof|St|Jr|Sr|No|vs|etc|Inc|Ltd|Fig)\.(?![A-Za-z])"
    r"|(?<![A-Za-z])(?:[A-Za-z]\.){2,}"
    r"|[+\-−]?\d+(?:[.,:/：／．\-]\d+)*"
    r"(?:[ \t]?(?:°[CF]|[%％‰℃°]|人民币|美元|港元|万元|亿元|元|公斤|千克|毫克|千米|公里|厘米|毫米|毫升|"
    r"小时|分钟|星期|个月|克|米|升|万|亿|年|月|日|天|周|号|点|时|分|秒|斤|(?:mg|kg|km|cm|mm|ml)(?![A-Za-z])))?"
    r"|[A-Za-z][A-Za-z0-9]*(?:\.[A-Za-z0-9]+)+"
)
CLOSERS = "”’」』》〉）】〕\"')]}"
ENDING = "。！？!?…．."
LOCKED_PUNCTUATION = ENDING + "\"'“”‘’「」『』《》〈〉（）()【】[]{}<>#*_`|~\\"
SCAN = re.compile(rf"{LITERAL}|(?P<end>[{re.escape(ENDING)}]+[{re.escape(CLOSERS)}]*)")
TAIL = re.compile(rf"[{re.escape(ENDING + CLOSERS)}]+$")
LOCKED = re.compile(
    rf"{LITERAL}|[{re.escape(LOCKED_PUNCTUATION)}]|[\t\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]"
)
CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
FENCE = re.compile(r"^(`{3,}|~{3,})(.*)$")
LIST_PREFIX = re.compile(r"^(?:[-+*]|\d{1,9}[.)])[ \t]+")
BLOCK = re.compile(r"^(?:#{1,6}(?:\s|$)|>|(?:[-*_][ \t]*){3,}$|={2,}$|\[[^\]]+\]:)")
UNDERLINE = re.compile(r" {0,3}(?:=+|-+)[ \t]*")
HTML_TAG = re.compile(r"</?[A-Za-z][^>]*>")
YAML_KEY = re.compile(r"^[\w.-]+:[ \t]")


@dataclass(frozen=True)
class Sentence:
    id: int
    line: int
    start: int
    end: int
    text: str


def front_matter_end(lines: list[str]) -> int:
    if not lines or lines[0].removeprefix("\ufeff").strip() != "---":
        return 0
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() in {"---", "..."}:
            return index + 1 if any(YAML_KEY.match(item) for item in lines[1:index]) else 0
    return 0


def editable_lines(source: str, markdown: bool):
    lines = source.splitlines(keepends=True)
    metadata_end = front_matter_end(lines) if markdown else 0
    offset = 0
    open_fence = ""
    in_comment = False

    for line_number, line in enumerate(lines, start=1):
        line_start = offset
        offset += len(line)
        if line_number <= metadata_end:
            continue
        visible = line.removeprefix("\ufeff") if line_number == 1 else line
        body = visible.lstrip()
        body_start = line_start + len(line) - len(body)
        prefix = LIST_PREFIX.match(body)
        if prefix:
            body_start += prefix.end()
            body = body[prefix.end():]
        body = body.rstrip()

        fence = FENCE.match(body)
        if open_fence:
            if fence and fence[1].startswith(open_fence) and not fence[2].strip():
                open_fence = ""
            continue
        if markdown and visible.startswith(("    ", "\t")):
            continue
        if fence:
            open_fence = fence[1]
            continue

        if markdown:
            if in_comment:
                in_comment = "-->" not in body
                continue
            if "<!--" in body:
                in_comment = "-->" not in body.split("<!--", 1)[1]
                continue
            if line_number < len(lines) and UNDERLINE.fullmatch(lines[line_number].rstrip("\r\n")):
                continue

        if body and not BLOCK.match(body) and not any(
            marker in body for marker in ("|", "](", "][", "![")
        ) and not HTML_TAG.search(body):
            yield line_number, body_start, body


def sentence_pieces(body: str):
    start = 0
    for match in SCAN.finditer(body):
        if match.lastgroup == "end":
            yield start, body[start:match.end()]
            start = match.end()
    if start < len(body):
        yield start, body[start:]


def get_sentences(source: str, path: Path) -> list[Sentence]:
    sentences = []
    markdown = path.suffix.lower() in {".md", ".markdown"}
    for line_number, line_offset, body in editable_lines(source, markdown):
        for offset, piece in sentence_pieces(body):
            text = piece.strip()
            if not text or not any(character.isalnum() for character in text):
                continue
            start = line_offset + offset + len(piece) - len(piece.lstrip())
            sentences.append(Sentence(len(sentences) + 1, line_number, start, start + len(text), text))
    return sentences


def batch_ranges(sentences: list[Sentence], size: int, chars: int) -> list[list[int]]:
    batches = []
    start = 0
    count = 0
    for index, sentence in enumerate(sentences):
        if index > start and (index - start >= size or count + len(sentence.text) > chars):
            batches.append([start, index])
            start = index
            count = 0
        count += len(sentence.text)
    if start < len(sentences):
        batches.append([start, len(sentences)])
    return batches


def json_text(document) -> str:
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_bytes(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            temporary.write(data)
            temporary.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)


def require_new_location(output: Path, inputs: list[Path]) -> None:
    if output.resolve() in {path.resolve() for path in inputs}:
        raise ValueError("输出路径与输入冲突，请使用单独的输出文件。")


def make_plan(args) -> None:
    require_new_location(args.out, [args.source])
    raw = args.source.read_bytes()
    sentences = get_sentences(raw.decode("utf-8"), args.source)
    batches = batch_ranges(sentences, args.batch_size, args.batch_chars)
    document = {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "sentences": [asdict(sentence) for sentence in sentences],
        "batches": batches,
    }
    write_bytes(args.out, json_text(document).encode("utf-8"))
    print(json_text({"sentences": len(sentences), "batches": len(batches)}), end="")


def show_batch(args) -> None:
    plan = read_json(args.plan)
    ranges = plan["batches"]
    if not 1 <= args.number <= len(ranges):
        raise ValueError(f"批次 {args.number} 超出范围，共 {len(ranges)} 批。")
    start, end = ranges[args.number - 1]
    sentences = plan["sentences"]
    items = [
        {"role": "target" if start <= index < end else "context",
         **{key: sentences[index][key] for key in ("id", "line", "text")}}
        for index in range(max(0, start - 2), min(len(sentences), end + 2))
    ]
    print(json_text({"batch": args.number, "total": len(ranges), "sentences": items}), end="")


def read_edits(paths: list[Path]) -> dict[int, list[dict]]:
    edits: dict[int, list[dict]] = {}
    for path in paths:
        rows = read_json(path)
        if not isinstance(rows, list):
            raise ValueError(f"{path.name} 需要包含 JSON 数组。")
        for index, row in enumerate(rows, start=1):
            if (
                not isinstance(row, dict)
                or type(row.get("id")) is not int
                or not isinstance(row.get("text"), str)
                or not isinstance(row.get("reason", ""), str)
            ):
                raise ValueError(f"{path.name} 第 {index} 项需要整数 id、字符串 text 和可选字符串 reason。")
            edits.setdefault(row["id"], []).append(row)
    return edits


def final_marks(text: str) -> str:
    match = TAIL.search(text)
    return match[0] if match else ""


def check_edit(original: str, replacement: str) -> str:
    if not replacement or replacement != replacement.strip() or CONTROL.search(replacement):
        return "空句、首尾空白或控制字符"
    if LIST_PREFIX.match(replacement) and not LIST_PREFIX.match(original):
        return "新增了列表标记"
    if LOCKED.findall(original) != LOCKED.findall(replacement):
        return "数字、引号、句末标点或其他受保护内容有变化"
    if final_marks(original) != final_marks(replacement):
        return "句尾标点或引号位置有变化"
    return ""


def apply_edits(args) -> None:
    require_new_location(args.out, [args.source, args.plan, *args.edits])
    raw = args.source.read_bytes()
    plan = read_json(args.plan)
    if hashlib.sha256(raw).hexdigest() != plan["sha256"]:
        raise ValueError("原文与分句时的版本不一致，请按当前原文重新分批。")
    source = raw.decode("utf-8")
    sentences = get_sentences(source, args.source)
    if [asdict(sentence) for sentence in sentences] != plan["sentences"]:
        raise ValueError("分句计划与当前源文件的拆分结果不一致，请重新分批。")
    edits = read_edits(args.edits)
    parts, changed, rejected = [], [], []
    cursor = 0

    for sentence_id, candidates in sorted(edits.items()):
        if not 1 <= sentence_id <= len(sentences):
            rejected.append({"id": sentence_id, "reason": "无此句子 ID"})
            continue
        if len(candidates) != 1:
            rejected.append({"id": sentence_id, "reason": "同一句有多份修改，已保留原句"})
            continue
        sentence = sentences[sentence_id - 1]
        candidate = candidates[0]
        replacement = candidate["text"]
        if replacement == sentence.text:
            continue
        error = check_edit(sentence.text, replacement)
        if error:
            rejected.append({"id": sentence_id, "reason": error})
            continue
        parts.extend([source[cursor:sentence.start], replacement])
        cursor = sentence.end
        changed.append({"id": sentence_id, "line": sentence.line, "reason": candidate.get("reason", "")})

    parts.append(source[cursor:])
    write_bytes(args.out, "".join(parts).encode("utf-8"))
    print(json_text({"sentences": len(sentences), "changed": changed, "rejected": rejected}), end="")


def positive_number(text: str) -> int:
    number = int(text)
    if number < 1:
        raise argparse.ArgumentTypeError("请使用大于零的整数。")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="拆句并生成批次和原文位置")
    plan.add_argument("source", type=Path)
    plan.add_argument("--out", required=True, type=Path)
    plan.add_argument("--batch-size", type=positive_number, default=24)
    plan.add_argument("--batch-chars", type=positive_number, default=1600)
    plan.set_defaults(run=make_plan)

    batch = commands.add_parser("batch", help="查看目标句与两端的上下文")
    batch.add_argument("plan", type=Path)
    batch.add_argument("number", type=positive_number)
    batch.set_defaults(run=show_batch)

    apply = commands.add_parser("apply", help="校验逐句修改并输出完整正文")
    apply.add_argument("source", type=Path)
    apply.add_argument("plan", type=Path)
    apply.add_argument("edits", type=Path, nargs="+")
    apply.add_argument("--out", required=True, type=Path)
    apply.set_defaults(run=apply_edits)

    args = parser.parse_args()
    try:
        args.run(args)
    except (KeyError, OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
