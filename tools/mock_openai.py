"""一个假的 OpenAI 兼容服务，只用来端到端验证翻译链路。

不联网、不花钱：把收到的 items 原样映射成一句假中文返回。
用法：python tools/mock_openai.py [端口]
"""
from __future__ import annotations

import json
import re
import sys

from fastapi import FastAPI, Request
import uvicorn

app = FastAPI()

# 少量"看起来像真的"的译文，方便肉眼检查排版
KNOWN = {
    "おまえは本当に人間なの": "你真的是人类吗",
    "ああ、そうだ": "啊啊，没错",
    "信じられ": "难以置信",
    "その夜、街は静かに眠っていた": "那一夜，街道安静地沉睡着",
    "明日また会おうぜ": "明天再见吧",
}


def fake_zh(src: str) -> str:
    if src in KNOWN:
        return KNOWN[src]
    # 造一句长度接近的中文，方便检查换行
    n = max(3, min(18, len(re.sub(r"\s", "", src))))
    return "这是一句用来测试排版的中文台词" [:n]


@app.post("/v1/chat/completions")
async def chat(req: Request):
    body = await req.json()
    user = body["messages"][-1]["content"]
    sysmsg = body["messages"][0]["content"]

    if "术语校对" in sysmsg:
        content = json.dumps({"terms": [{"src": "おまえ", "zh": "你"}]}, ensure_ascii=False)
    else:
        try:
            payload = json.loads(user.split("\n\n")[0])
            items = payload.get("items", [])
        except Exception:
            items = []
        out = [{"id": it["id"], "zh": fake_zh(it.get("src", ""))} for it in items]
        content = json.dumps({"items": out}, ensure_ascii=False)

    return {
        "id": "mock",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 7899
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
