from __future__ import annotations

import re

DEFAULT_DICTIONARY = {"316": "三一六", "304": "三零四", "ROI": "R O I", "USB": "U S B", "Type-C": "Type C", "L3": "L 三", "L4": "L 四"}
STYLES = {
    "douyin_ecommerce_natural": {"name": "自然电商", "description": "沿用参考声音的交流感，轻微强调卖点，保留自然收声", "instruct": ""},
    "life": {"name": "生活分享", "description": "轻松自然地分享日常体验", "instruct": "请用自然、轻松的日常聊天语气说话。"},
    "parent": {"name": "宝妈分享", "description": "温和、有交流感，不夸张", "instruct": "请用温和亲切的语气自然分享生活经验，不要夸张。"},
    "bright": {"name": "轻快种草", "description": "轻快，有少量情绪起伏", "instruct": "请用轻快自然的语气说话，不要大声喊。"},
    "explain": {"name": "产品讲解", "description": "清楚介绍产品，避免播报腔", "instruct": "请用面对面交流的语气清楚介绍产品。"},
    "quick": {"name": "快速口播", "description": "紧凑自然，建议语速 1.10x", "instruct": "请用稍快而自然的语速说话。"},
    "steady": {"name": "沉稳男声", "description": "降低情绪起伏；音色身份仍取决于参考声音", "instruct": "请用沉稳平和的语气自然说话。"},
    "custom": {"name": "自定义", "description": "使用自定义表达指令，效果需先试听", "instruct": ""},
}


def chinese_number(value: str) -> str:
    digits = "零一二三四五六七八九"
    if "." in value:
        left, right = value.split(".", 1)
        return chinese_number(left) + "点" + "".join(digits[int(x)] for x in right)
    n = int(value)
    if n == 0:
        return "零"
    if n >= 10000 or (len(value) > 1 and value.startswith("0")):
        return "".join(digits[int(x)] for x in value)
    result, zero = "", False
    for power, unit in [(1000, "千"), (100, "百"), (10, "十"), (1, "")]:
        digit, n = divmod(n, power)
        if digit:
            if zero:
                result += "零"
            result += digits[digit] + unit
            zero = False
        elif result and n:
            zero = True
    return result[1:] if result.startswith("一十") else result


def preprocess(text: str, global_dictionary: dict | None = None, project_dictionary: dict | None = None) -> dict:
    display = str(text)
    value = re.sub(r"\s+", " ", display).strip()
    dictionary = {**DEFAULT_DICTIONARY, **(global_dictionary or {}), **(project_dictionary or {})}
    # A single pass prevents replacements from recursively rewriting another dictionary value.
    if dictionary:
        patterns = []
        for key in sorted(dictionary, key=len, reverse=True):
            if not key:
                continue
            boundary = r"(?<![A-Za-z0-9])" + re.escape(key) + r"(?![A-Za-z0-9])" if re.fullmatch(r"[A-Za-z0-9-]+", key) else re.escape(key)
            patterns.append(boundary)
        value = re.sub("|".join(patterns), lambda match: str(dictionary.get(match.group(), match.group())), value)
    value = re.sub(r"(\d+)\s*/\s*(\d+)(?=小时|分钟|秒|天|个月)", lambda m: chinese_number(m[1]) + "或" + chinese_number(m[2]), value)
    value = re.sub(r"(?<![A-Za-z0-9])\d+(?:\.\d+)?(?![A-Za-z0-9])", lambda m: chinese_number(m.group()), value)
    # Keep continuation commas as-is; they convey a different cadence from sentence endings.
    if value and not re.search(r"[，,。！？!?；;…：:]([”’\"'])?$", value):
        value += "。"
    return {"display_text": display, "tts_text": value}
