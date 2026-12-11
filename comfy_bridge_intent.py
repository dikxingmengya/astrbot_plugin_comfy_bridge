"""AI 生图工具的“当前原始消息”明确意图检测（纯函数）。

LLM 工具调用本身不可信：模型可能把讨论、引用、否定、用法询问或自己编造的
提示词当成生图请求。这里只检查用户**当前这条原始消息**，不读取工具参数来
证明授权，也不解析命令文本。只有常见的直接祈使请求才放行。

设计取舍：

* 先移除代码块、行内代码、Markdown 引用行和单/双引号内容，避免
  “他说‘帮我画一只猫’”“Say 'draw a cat'”这类引文；
* 出现用法/讨论/否定标记就拒绝；
* 只匹配**消息开头**（可带有限的礼貌前缀/招呼）的直接请求，不在任意句子中
  搜索动词；这样“我计划周末，画一张小猫”“I can draw cats”不会被误判；
* 中文要求“开头礼貌前缀 + 动词 + 可选量词 + 对象”，英文区分 draw/paint/
  render 与 generate/create image 两类直接请求；
* 宁可漏判（要求用户手动发 `/文生图`），也不把隐式意图交给模型。
"""

from __future__ import annotations

import re

# 用法/能力询问：出现即拒绝，避免“生图怎么用”“how to draw”被当成请求。
_USAGE_RE = re.compile(
    r"(?:怎么|如何|怎样|用法|参数|教程|说明|介绍|支持哪些|有哪些|是什么|什么意思|"
    r"\bhow\b|\busage\b|\bguide\b|\bexplain\b|\bwhat\s+(?:is|does|do)\b|"
    r"\bcommands?\b|\boptions?\b|\bmeaning\b)",
    re.IGNORECASE,
)

# 讨论/引用/评价/回顾：不是当前消息的直接请求。
_DISCUSSION_RE = re.compile(
    r"(?:讨论|聊聊|说说|解释|了解|比如|例如|如果|假如|要是|"
    r"刚才|之前|你画的|他画的|她说|他说|"
    r"评价|觉得|欣赏|画风|画法|画家|画廊|画展|画笔|画质|画册|画报|笔画|"
    r"\bdiscuss\b|\btalk\s+about\b|\bfor\s+example\b|\bif\s+i\b|"
    r"\bhypothetical\b|\bhe\s+said\b|\bshe\s+said\b|\bthey\s+said\b|"
    r"\bi\s+(?:like|love|enjoy)\b)",
    re.IGNORECASE,
)

# 否定：中文否定词后紧跟（可隔少量词）生图动词；英文否定结构同理。
_NEGATION_RE = re.compile(
    r"(?:不要|别|不用|不想|无需|禁止|停止|取消)\s*"
    r"(?:帮我|给我|再|去|来)?\s*(?:画|绘制|生成|生图|出图|做图)|"
    r"\b(?:do\s+not|don't|dont|never|no\s+need\s+to|not)\b"
    r"[^.!?。！？]{0,24}\b(?:draw|paint|render|generate|create|make)\b",
    re.IGNORECASE,
)

# 中文直接请求必须从消息开头开始：只允许有限礼貌前缀/招呼，随后立刻是动词。
# 不允许在逗号、句号或任意后续分句里重新搜索动词。
_ZH_GREETING = r"(?:(?:你好|您好|嗨|哈喽|大家好)[\s，,。.!！~～]*)?"
_ZH_POLITE = (
    r"(?:(?:请问|请(?:你|您)?(?:帮我|帮忙|给我)?|帮我|帮忙|给我|"
    r"麻烦(?:你|您)?|劳驾|能(?:不能)?(?:帮我|给我)?|"
    r"可以(?:帮我|给我)?|能否(?:帮我|给我)?|"
    r"我想要请你|我想请你|我要请你|我要你|我想要|我想|我要|想要|需要)\s*)*"
)
_ZH_DIRECT_RE = re.compile(
    r"^" + _ZH_GREETING + _ZH_POLITE
    + r"(?P<verb>来一张|来张|绘制|生成|生图|出图|做图|画)"
    r"(?:\s*(?:一|两|几|这|那)?\s*(?:个|张|幅|只|位|副|组)?)?"
    r"\s*(?P<subject>[^\s，,。.!！?？；;：:]{1,120})",
    re.DOTALL,
)

# 英文同样锚定开头；只允许 please / can you / could you / I want you to 等
# 有限礼貌前缀，不搜索 "I can draw"、"Say draw" 这类陈述或引文。
_EN_PREFIX = (
    r"(?:(?:(?:please|pls)[\s,]+(?:kindly\s+)?(?:help\s+me\s+)?)|"
    r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:kindly\s+)?)|"
    r"(?:i\s+want\s+you\s+to|i'?d\s+like\s+you\s+to|"
    r"i\s+would\s+like\s+you\s+to|i\s+want\s+to|i'?d\s+like\s+to|"
    r"i\s+would\s+like\s+to)\s+|"
    r"help\s+me\s+)?"
)
# draw/paint/render 可以接具体对象；generate/create/make 要求出现图片名词。
_EN_DRAW_RE = re.compile(
    r"^" + _EN_PREFIX
    + r"(?:draw|paint|render)\s+"
    r"(?:me\s+|us\s+)?(?:an?\s+|the\s+|this\s+|that\s+|some\s+)?"
    r"[a-z0-9][\w' -]{0,120}",
    re.IGNORECASE,
)
_EN_IMAGE_RE = re.compile(
    r"^" + _EN_PREFIX
    + r"(?:generate|create|make|produce|render)\s+"
    r"(?:me\s+|us\s+)?(?:an?\s+|the\s+|this\s+|that\s+|some\s+)?"
    r"(?:image|picture|photo|illustration|art|artwork|drawing|portrait|"
    r"wallpaper|scene|graphic)\b",
    re.IGNORECASE,
)

_CODEX_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_BLOCKQUOTE_RE = re.compile(r"(?m)^\s*>.*$")
_QUOTED_RE = re.compile(
    r"“[^”]*”|\"[^\"\n]*\"|「[^」]*」|『[^』]*』",
    re.DOTALL,
)
# 单引号引文；用前后非字母数字边界避免把 don't / I'd / John's 当成引文。
_SINGLE_QUOTED_RE = re.compile(
    r"(?<![A-Za-z0-9])'[^'\n]{1,200}'(?![A-Za-z0-9])"
)


def _strip_quoted(text: str) -> str:
    """移除代码块、Markdown 引用行、行内代码和引号内容。"""

    text = _CODEX_BLOCK_RE.sub(" ", text)
    text = _INLINE_CODE_RE.sub(" ", text)
    text = _BLOCKQUOTE_RE.sub(" ", text)
    text = _QUOTED_RE.sub(" ", text)
    text = _SINGLE_QUOTED_RE.sub(" ", text)
    return text


def has_explicit_image_request(message_str: object) -> bool:
    """判断当前原始用户消息是否包含明确的直接生图请求。

    只做纯文本判断；不读取工具参数、不读取模型输出、不解析命令。斜杠命令
    交给手动入口，AI 工具不接管。
    """

    if not isinstance(message_str, str):
        return False
    text = message_str.strip()
    if not text or len(text) > 2000:
        return False
    if text.startswith(("/", "／")):
        return False

    cleaned = _strip_quoted(text).strip()
    if not cleaned:
        return False
    if _USAGE_RE.search(cleaned):
        return False
    if _DISCUSSION_RE.search(cleaned):
        return False
    if _NEGATION_RE.search(cleaned):
        return False

    match = _ZH_DIRECT_RE.match(cleaned)
    if match is not None:
        subject = match.group("subject").strip()
        # “画的是/画了/画过”是陈述，不是请求。
        if subject and subject[0] not in {"的", "了", "过", "得"}:
            return True
        return False

    return bool(
        _EN_DRAW_RE.match(cleaned) or _EN_IMAGE_RE.match(cleaned)
    )


__all__ = ["has_explicit_image_request"]
