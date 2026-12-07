"""发票 OCR 结构化抽取核心模块。

修复的六类问题：
1. 金额按字段语义取值（价税合计 vs 不含税金额 vs 税额），不再“取到哪个算哪个”；
2. 发票代码/号码按校验位验证，识别成一串空格时判为无效而不是入账；
3. 入账按发票唯一键（代码+号码 / 20 位全电号码）去重，同一发票不重复入账；
4. 商品明细按行切分，表格里每一行都产出一条明细；
5. 电子发票 PDF 按文本层解析，而不是直接提示“不支持”；
6. 每个抽取字段按置信度标注，低置信度字段转入人工复核。

模块内全部函数确定性、无外部依赖、无副作用。
"""

import hashlib
import json
import re
import zlib

# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

_AMOUNT_RE = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?")


def _to_number(value):
    """把 '1,234.56' / '¥113.00' 之类的字符串解析成 float，失败返回 None。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if value is None:
        return None
    m = _AMOUNT_RE.search(str(value))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _norm_text(value):
    """压缩所有空白（含全角空格）为单空格并去首尾。"""
    if value is None:
        return ""
    return re.sub(r"[　\s]+", " ", str(value)).strip()


def _round2(x):
    return None if x is None else round(x + 1e-9, 2)


# ---------------------------------------------------------------------------
# 1. 金额按字段语义
# ---------------------------------------------------------------------------

def _classify_amount_label(label):
    """按标签语义分类金额字段：gross=价税合计(含税)，net=不含税金额，tax=税额。"""
    s = _norm_text(label)
    if not s:
        return None
    if "价税合计" in s or "含税" in s:
        return "gross"
    if "税额" in s or "税款" in s:
        return "tax"
    if "不含税" in s or "金额" in s or "合计" in s:
        return "net"
    return None


def ivo_amount_semantic(fields=None, *args, **kwargs):
    """按字段语义取金额。

    输入：{标签: 值} 字典，或 [(标签, 值), ...]，或 (gross, net, tax) 三元组。
    输出：{"gross": 含税价, "net": 不含税价, "tax": 税额,
           "consistent": net+tax≈gross, "source": 取值来源说明}
    校验不一致时以“价税合计”标签为准，并标记 inconsistent。
    """
    gross = net = tax = None
    source = {}

    items = []
    if isinstance(fields, dict):
        items = list(fields.items())
    elif isinstance(fields, (list, tuple)):
        if fields and all(isinstance(x, (list, tuple)) and len(x) == 2 for x in fields):
            items = list(fields)
        elif len(fields) == 3 and all(_to_number(x) is not None for x in fields):
            gross, net, tax = (_to_number(fields[0]), _to_number(fields[1]),
                               _to_number(fields[2]))
            source = {"gross": "positional", "net": "positional", "tax": "positional"}

    for label, value in items:
        kind = _classify_amount_label(label)
        if kind is None:
            continue
        num = _to_number(value)
        if num is None:
            continue
        # 同类标签出现多次时取第一个可解析的，避免被表内行项目覆盖合计
        if kind == "gross" and gross is None:
            gross, source["gross"] = num, _norm_text(label)
        elif kind == "net" and net is None:
            net, source["net"] = num, _norm_text(label)
        elif kind == "tax" and tax is None:
            tax, source["tax"] = num, _norm_text(label)

    # 语义补全：缺一角时用 含税 = 不含税 + 税额 推导
    if gross is None and net is not None and tax is not None:
        gross, source["gross"] = _round2(net + tax), "derived:net+tax"
    if tax is None and gross is not None and net is not None:
        tax, source["tax"] = _round2(gross - net), "derived:gross-net"
    if net is None and gross is not None and tax is not None:
        net, source["net"] = _round2(gross - tax), "derived:gross-tax"

    consistent = None
    if gross is not None and net is not None and tax is not None:
        consistent = abs(gross - net - tax) < 0.011

    return {
        "gross": _round2(gross),
        "net": _round2(net),
        "tax": _round2(tax),
        "consistent": consistent,
        "source": source,
    }


# ---------------------------------------------------------------------------
# 2. 发票代码/号码校验位
# ---------------------------------------------------------------------------

# 12 位发票代码前 11 位的加权因子（第 12 位为校验位）
_CODE_WEIGHTS_12 = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7)


def _check_code_12(digits):
    total = sum(int(d) * w for d, w in zip(digits[:11], _CODE_WEIGHTS_12))
    check = (11 - total % 11) % 11
    return check != 10 and check == int(digits[11])


def ivo_code_checksum(value=None, *args, **kwargs):
    """发票代码/号码校验。

    规则：
    - 全空白（OCR 识别成一串空格）→ invalid/blank；
    - 20 位纯数字 → 全电发票号码，无校验位，按格式校验；
    - 12 位 → 发票代码，做加权 mod-11 校验位验证；
    - 10 位 → 旧版发票代码，做格式校验；
    - 8 位 → 发票号码，做格式校验；
    输出：{"value", "kind", "valid", "reason"}
    """
    raw = "" if value is None else str(value)
    s = re.sub(r"[　\s]+", "", raw)
    if not s:
        return {"value": "", "kind": None, "valid": False, "reason": "blank"}
    if not s.isdigit():
        return {"value": s, "kind": None, "valid": False, "reason": "non-digit"}
    if len(s) == 20:
        return {"value": s, "kind": "e-invoice-number", "valid": True, "reason": "ok"}
    if len(s) == 12:
        ok = _check_code_12(s)
        return {"value": s, "kind": "invoice-code",
                "valid": ok, "reason": "ok" if ok else "checksum-mismatch"}
    if len(s) == 10:
        return {"value": s, "kind": "invoice-code-legacy", "valid": True, "reason": "ok"}
    if len(s) == 8:
        return {"value": s, "kind": "invoice-number", "valid": True, "reason": "ok"}
    return {"value": s, "kind": None, "valid": False, "reason": "bad-length"}


# ---------------------------------------------------------------------------
# 3. 入账按发票唯一键去重
# ---------------------------------------------------------------------------

def invoice_key(record):
    """发票唯一键：优先 20 位全电号码，否则 (发票代码, 发票号码)。"""
    if not isinstance(record, dict):
        return ("__invalid__", _norm_text(record))
    number = re.sub(r"[　\s]+", "", str(record.get("发票号码") or record.get("number") or ""))
    code = re.sub(r"[　\s]+", "", str(record.get("发票代码") or record.get("code") or ""))
    if len(number) == 20 and number.isdigit():
        return ("e", number)
    return (code, number)


def ivo_unique_dedup(records=None, *args, **kwargs):
    """按发票唯一键去重，同一发票上传两次只入账一次。

    输出：{"kept": [...], "duplicates": [...], "keys": [...]}
    """
    if records is None:
        records = []
    elif isinstance(records, dict):
        records = [records]
    elif not isinstance(records, (list, tuple)):
        records = [records]

    seen = set()
    kept, duplicates, keys = [], [], []
    for rec in records:
        key = invoice_key(rec)
        keys.append(key)
        if key in seen:
            duplicates.append(rec)
        else:
            seen.add(key)
            kept.append(rec)
    return {"kept": kept, "duplicates": duplicates, "keys": keys}


# ---------------------------------------------------------------------------
# 4. 商品明细按行切分
# ---------------------------------------------------------------------------

_DETAIL_HEADER_RE = re.compile(r"(名称|项目|货物|劳务).*(数量|单价|金额)")
_NUMERIC_TAIL_RE = re.compile(r"(-?[\d,]+(?:\.\d+)?%?)\s+")


def ivo_line_split(text=None, *args, **kwargs):
    """把 OCR 出的明细表文本按行切分，每行产出一条明细。

    跳过表头行与合计行；每行第一个 token 为品名，其余数字 token
    依次按 数量/单价/金额/税率/税额 从列尾对齐解析。
    输入也可以是已切行的 list。
    """
    if text is None:
        return []
    if isinstance(text, (list, tuple)):
        lines = [_norm_text(x) for x in text]
    else:
        lines = [_norm_text(x) for x in str(text).splitlines()]
    lines = [l for l in lines if l]

    rows = []
    for line in lines:
        if _DETAIL_HEADER_RE.search(line):
            continue  # 表头
        if line.startswith(("合计", "价税合计", "小计")):
            continue  # 合计行不属于明细
        tokens = line.split(" ")
        if len(tokens) < 2:
            continue
        name, nums = tokens[0], tokens[1:]
        row = {"name": name}
        tail_fields = ["quantity", "unit_price", "amount", "tax_rate", "tax"]
        # 数字列从右往左对齐，缺列时保证金额/税额不错位
        values = nums[-len(tail_fields):]
        offset = len(tail_fields) - len(values)
        for i, tok in enumerate(values):
            field = tail_fields[offset + i]
            if field == "tax_rate":
                row[field] = tok if tok.endswith("%") else tok
            else:
                row[field] = _to_number(tok)
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# 5. 电子发票 PDF 按文本层解析
# ---------------------------------------------------------------------------

def _pdf_unescape(s):
    out = bytearray()
    i = 0
    while i < len(s):
        c = s[i]
        if c == 0x5C and i + 1 < len(s):  # backslash
            nxt = s[i + 1]
            if nxt in b"nrtbf":
                out.append({0x6E: 10, 0x72: 13, 0x74: 9, 0x62: 8, 0x66: 12}[nxt])
                i += 2
            elif nxt in b"()\\":
                out.append(nxt)
                i += 2
            elif 0x30 <= nxt <= 0x37:  # 八进制转义
                j = i + 1
                oct_digits = b""
                while j < len(s) and len(oct_digits) < 3 and 0x30 <= s[j] <= 0x37:
                    oct_digits += bytes([s[j]])
                    j += 1
                out.append(int(oct_digits, 8) & 0xFF)
                i = j
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(c)
            i += 1
    return bytes(out)


def _pdf_extract_strings(content):
    """从内容流中提取 Tj/TJ 文本（文本层）。"""
    chunks = []
    for m in re.finditer(rb"\((?:\\.|[^\\()])*\)\s*Tj", content, re.S):
        chunks.append(_pdf_unescape(m.group(0)[1:m.group(0).rfind(b")")]))
    for m in re.finditer(rb"\[(.*?)\]\s*TJ", content, re.S):
        parts = [_pdf_unescape(sm.group(0)[1:-1])
                 for sm in re.finditer(rb"\((?:\\.|[^\\()])*\)", m.group(1), re.S)]
        if parts:
            chunks.append(b"".join(parts))
    return chunks


def ivo_pdf_textlayer(source=None, *args, **kwargs):
    """解析电子发票 PDF 的文本层。

    输入：文件路径、bytes 或 bytearray。
    输出：{"ok", "type": "pdf", "text", "pages", "encrypted": bool}
    非 PDF 输入返回 ok=False 并说明原因（调用方可走图片 OCR 分支）。
    """
    data = b""
    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
    elif isinstance(source, str):
        try:
            with open(source, "rb") as fh:
                data = fh.read()
        except (OSError, IOError):
            return {"ok": False, "type": None, "text": "",
                    "pages": 0, "error": "unreadable: %s" % source}
    elif source is None:
        return {"ok": False, "type": None, "text": "", "pages": 0, "error": "empty-input"}
    else:
        return {"ok": False, "type": None, "text": "",
                "pages": 0, "error": "unsupported-input-type"}

    if not data.startswith(b"%PDF"):
        return {"ok": False, "type": None, "text": "",
                "pages": 0, "error": "not-a-pdf"}

    encrypted = b"/Encrypt" in data
    pages = len(re.findall(rb"/Type\s*/Page[^s]", data))

    chunks = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\n?endstream", data, re.S):
        raw = m.group(1)
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            pass  # 未压缩的内容流直接用原文
        chunks.extend(_pdf_extract_strings(raw))

    text_parts = []
    for c in chunks:
        for enc in ("utf-8", "utf-16-be", "gb18030", "latin-1"):
            try:
                text_parts.append(c.decode(enc))
                break
            except (UnicodeDecodeError, ValueError):
                continue
    text = "\n".join(t for t in text_parts if t.strip())
    return {"ok": True, "type": "pdf", "text": text,
            "pages": pages, "encrypted": encrypted}


# ---------------------------------------------------------------------------
# 6. 字段按置信度标注
# ---------------------------------------------------------------------------

_CONFIDENCE_LEVELS = ((0.9, "high"), (0.6, "medium"), (0.0, "low"))


def _confidence_level(score):
    for threshold, level in _CONFIDENCE_LEVELS:
        if score >= threshold:
            return level
    return "low"


def ivo_confidence_tag(fields=None, *args, **kwargs):
    """给每个抽取字段打置信度标签。

    输入每个字段可以是：数值分数、(value, score) 二元组、
    或 {"value": v, "score": s} 字典；裸值按 score=1.0 处理。
    输出：{字段: {"value", "score", "level", "needs_review"}}
    """
    if not isinstance(fields, dict):
        if fields is None:
            fields = {}
        else:
            fields = {"value": fields}

    tagged = {}
    for name, spec in fields.items():
        value, score = None, 1.0
        if isinstance(spec, dict):
            value = spec.get("value")
            score = float(spec.get("score", 1.0))
        elif isinstance(spec, (list, tuple)) and len(spec) == 2:
            value, score = spec[0], float(spec[1])
        elif isinstance(spec, (int, float)) and not isinstance(spec, bool):
            if 0.0 <= float(spec) <= 1.0:
                value, score = spec, float(spec)
            else:
                value, score = spec, 1.0
        else:
            value = spec
        score = max(0.0, min(1.0, score))
        level = _confidence_level(score)
        tagged[name] = {
            "value": value,
            "score": round(score, 4),
            "level": level,
            "needs_review": level == "low",
        }
    return tagged


# ---------------------------------------------------------------------------
# 流水线：load / build / render / validate / metrics / audit /
#         fallback / determinism / replay
# ---------------------------------------------------------------------------

def load_invoiceocr(source=None, *args, **kwargs):
    """加载输入为统一的文档记录。

    - dict：视为已结构化的票据字段，直接规范化；
    - bytes / 文件路径：按魔数识别 PDF 走文本层解析，其余按图片占位；
    - 其他：原样包装。
    """
    if isinstance(source, dict):
        doc = dict(source)
        doc.setdefault("type", "fields")
        doc.setdefault("ok", True)
        return doc
    if isinstance(source, (bytes, bytearray)) or (
            isinstance(source, str) and source.strip().lower().endswith(".pdf")):
        parsed = ivo_pdf_textlayer(source)
        return {"type": parsed.get("type") or "unknown", "ok": parsed.get("ok", False),
                "text": parsed.get("text", ""), "raw": parsed}
    if isinstance(source, str):
        return {"type": "image", "ok": True, "path": source, "text": ""}
    return {"type": "raw", "ok": True, "value": source}


def build_invoiceocr(doc=None, *args, **kwargs):
    """从文档记录构建结构化抽取结果，串起六个修复点。"""
    doc = load_invoiceocr(doc) if not isinstance(doc, dict) or "ok" not in doc else doc

    fields = doc.get("fields", doc if doc.get("type") == "fields" else {})
    result = {
        "ok": bool(doc.get("ok", True)),
        "type": doc.get("type"),
        "amounts": ivo_amount_semantic(fields if isinstance(fields, dict) else {}),
        "lines": ivo_line_split(doc.get("text", "")),
        "confidence": ivo_confidence_tag(doc.get("confidence", {})),
    }

    code_check = ivo_code_checksum(fields.get("发票代码") if isinstance(fields, dict) else None)
    num_check = ivo_code_checksum(fields.get("发票号码") if isinstance(fields, dict) else None)
    result["invoice_code"] = code_check
    result["invoice_number"] = num_check
    result["unique_key"] = invoice_key(fields if isinstance(fields, dict) else {})
    result["postable"] = bool(result["ok"]) and (
        code_check["valid"] or num_check["valid"]
    )
    return result


def render_invoiceocr(result=None, *args, **kwargs):
    """把抽取结果渲染为确定性 JSON 文本（键排序、无随机成分）。"""
    if result is None:
        result = {}
    return json.dumps(result, ensure_ascii=False, sort_keys=True, default=str)


def validate_invoiceocr(result=None, *args, **kwargs):
    """校验抽取结果的一致性，返回 {"ok", "issues"}。"""
    if not isinstance(result, dict):
        return {"ok": False, "issues": ["result-not-a-dict"]}
    issues = []
    amounts = result.get("amounts") or {}
    if amounts.get("consistent") is False:
        issues.append("amount-inconsistent: net+tax != gross")
    for label, key in (("invoice_code", "发票代码"), ("invoice_number", "发票号码")):
        check = result.get(key)
        if isinstance(check, dict) and not check.get("valid"):
            issues.append("%s-invalid: %s" % (label, check.get("reason", "unknown")))
    for name, tag in (result.get("confidence") or {}).items():
        if isinstance(tag, dict) and tag.get("needs_review"):
            issues.append("low-confidence: %s" % name)
    if result.get("ok") is False:
        issues.append("document-not-ok")
    return {"ok": not issues, "issues": issues}


def metrics_invoiceocr(results=None, *args, **kwargs):
    """统计一批抽取结果的指标：总量、可入账率、低置信度字段数等。"""
    if results is None:
        results = []
    elif isinstance(results, dict):
        results = [results]
    elif not isinstance(results, (list, tuple)):
        results = [results]

    total = len(results)
    postable = sum(1 for r in results if isinstance(r, dict) and r.get("postable"))
    low_conf = 0
    line_count = 0
    for r in results:
        if not isinstance(r, dict):
            continue
        low_conf += sum(1 for t in (r.get("confidence") or {}).values()
                        if isinstance(t, dict) and t.get("needs_review"))
        line_count += len(r.get("lines") or [])
    return {
        "total": total,
        "postable": postable,
        "postable_rate": (postable / total) if total else 0.0,
        "low_confidence_fields": low_conf,
        "detail_lines": line_count,
    }


def audit_invoiceocr(entry=None, *args, **kwargs):
    """生成确定性的审计记录：内容指纹 + 关键字段摘要（不依赖时钟）。"""
    payload = render_invoiceocr(entry if entry is not None else {})
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    summary = {}
    if isinstance(entry, dict):
        summary = {
            "unique_key": entry.get("unique_key"),
            "postable": entry.get("postable"),
            "gross": (entry.get("amounts") or {}).get("gross"),
        }
    return {"sha256": digest, "summary": summary, "payload": payload}


def fallback_invoiceocr(field=None, *args, **kwargs):
    """抽取失败/低置信度时的兜底：标记人工复核，给出原因。"""
    reason = "unknown"
    value = None
    if isinstance(field, dict):
        reason = field.get("reason") or field.get("error") or "extraction-failed"
        value = field.get("value")
        name = field.get("name", "unknown")
    elif field is not None:
        name, value = str(field), None
        reason = "extraction-failed"
    else:
        name = "unknown"
    return {"field": name, "value": value, "status": "manual_review", "reason": reason}


def determinism_invoiceocr(payload=None, *args, **kwargs):
    """同一输入跑两遍 build+render，结果必须逐字节一致。"""
    first = render_invoiceocr(build_invoiceocr(load_invoiceocr(payload)))
    second = render_invoiceocr(build_invoiceocr(load_invoiceocr(payload)))
    return {"equal": first == second, "output": first}


def replay_invoiceocr(events=None, *args, **kwargs):
    """按审计/日志记录重放：对每个记录的原始输入重新构建并比对指纹。"""
    if events is None:
        events = []
    elif isinstance(events, (dict, str, bytes)):
        events = [events]
    elif not isinstance(events, (list, tuple)):
        events = [events]

    replays = []
    for ev in events:
        source = ev.get("input") if isinstance(ev, dict) else ev
        result = build_invoiceocr(load_invoiceocr(source))
        record = audit_invoiceocr(result)
        replay = {"sha256": record["sha256"], "result_ok": result.get("ok", False)}
        if isinstance(ev, dict) and ev.get("sha256"):
            replay["matches_recorded"] = (ev["sha256"] == record["sha256"])
        replays.append(replay)
    return {"replayed": len(replays), "results": replays}
