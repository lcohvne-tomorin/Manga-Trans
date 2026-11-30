"""翻译：OpenAI 兼容接口，整话批处理 + 术语表。

两个关键设计：
1. 一批送进去的是「按页序编号的一组对白」，模型能看到前后文，代词和人名才不会各说各话。
2. 先跑一遍术语提取，把本话的人名/称谓/专有名词钉死，再带着这张表翻第二遍。
"""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

SYSTEM_PROMPT = """你是资深的漫画汉化组翻译。把日文或英文漫画对白翻译成自然、口语化的简体中文。

硬性要求：
- 只输出 JSON，形如 {"items":[{"id":1,"zh":"译文"}]}，不要任何解释、不要 markdown 代码块。
- 每个输入 id 都必须出现且只出现一次，顺序保持一致。
- 译文要像真人说话，不要书面腔、不要「他/她」乱补；原文省略主语就保持省略。
- 保持人物语气：粗鲁的保持粗鲁，敬语保持礼貌，不要把所有角色翻成同一个腔调。
- 人名、绰号、招式名必须在整批里完全一致；不确定就音译并保持统一。
- 不添加原文没有的信息，不做解释性扩写。
- 标点用中文标点。原文里的「……」保留为「……」。
- 如果某条是无法翻译的拟声词/符号，原样返回原文。"""

GLOSSARY_PROMPT = """你是漫画汉化组的术语校对。下面是一话漫画里的全部对白（含前后顺序）。

请提取其中需要统一译法的人名、绰号、称谓、组织名、地名、招式/专有名词，给出建议中文译法。
只输出 JSON：{"terms":[{"src":"原文","zh":"中文","note":"可选说明"}]}
没有则输出 {"terms":[]}。不要输出任何其他内容。"""


class TranslateError(RuntimeError):
    pass


def _extract_json(text: str) -> Any:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    for pat in (r"\{[\s\S]*\}", r"\[[\s\S]*\]"):
        m = re.search(pat, text)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                continue
    raise TranslateError("模型返回的不是合法 JSON")


class Translator:
    def __init__(self, cfg: dict):
        api = cfg.get("api", {})
        self.base_url = (api.get("base_url") or "").rstrip("/")
        self.api_key = api.get("api_key") or ""
        self.model = api.get("model") or "gpt-4o-mini"
        self.temperature = float(api.get("temperature", 0.35))
        self.timeout = float(api.get("timeout", 120))
        self.chunk_size = int(api.get("chunk_size", 30))
        self.use_glossary = bool(api.get("use_glossary", True))

    # ------------------------------------------------------------ 底层
    def _chat(self, system: str, user: str) -> str:
        if not self.base_url:
            raise TranslateError("未配置 API base_url")
        if not self.api_key:
            raise TranslateError("未配置 API key")
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        last: Exception | None = None
        for attempt in range(3):
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    r = client.post(url, json=payload, headers=headers)
                if r.status_code >= 400:
                    raise TranslateError(f"API {r.status_code}: {r.text[:300]}")
                data = r.json()
                return data["choices"][0]["message"]["content"]
            except Exception as e:
                last = e
                if "401" in str(e) or "403" in str(e):
                    break
        raise TranslateError(f"翻译请求失败：{last}")

    # ------------------------------------------------------------ 术语表
    def build_glossary(self, items: list[dict]) -> list[dict]:
        if not items:
            return []
        sample = items if len(items) <= 120 else items[:120]
        lines = [f"[{i+1}] {it['text']}" for i, it in enumerate(sample)]
        try:
            raw = self._chat(GLOSSARY_PROMPT, "\n".join(lines))
            data = _extract_json(raw)
            terms = data.get("terms", []) if isinstance(data, dict) else []
            return [t for t in terms if isinstance(t, dict) and t.get("src") and t.get("zh")]
        except Exception:
            return []

    # ------------------------------------------------------------ 主入口
    def translate(self, items: list[dict], glossary: list[dict] | None = None,
                  should_stop: Any = None, context: str = "") -> tuple[dict[int, str], list[str]]:
        """items: [{id, text, page, vertical}] → ({id: 译文}, warnings)

        should_stop：可选回调，返回 True 时在批次之间停下，已完成的部分保留。
        context：同页邻框的原文/已有译文，只当提示，不参与输出。单框重翻译用。
        """
        result: dict[int, str] = {}
        warnings: list[str] = []
        if not items:
            return result, warnings
        if not self.api_key:
            raise TranslateError("未配置 API key，请点右上角「设置」填写")

        glossary = glossary or []
        # 只认自己送进去的 id：模型偶尔会把上下文行也编个号返回，
        # 批处理时那个号可能正好撞上另一个框，静默写错译文比丢掉更难查。
        want = {it["id"] for it in items}
        gtxt = ""
        if glossary:
            gtxt = "\n\n【已确定的术语表，必须严格沿用】\n" + "\n".join(
                f"{g['src']} → {g['zh']}" for g in glossary
            )
        ctxt = ""
        if context.strip():
            # 这些行没有 id，模型不会当成待翻条目；再明说一遍，防止它自作多情地补译
            ctxt = ("\n\n【本页邻近对白，仅供理解上下文、统一人名与语气】\n"
                    "不要翻译、不要输出这些行：\n" + context.strip())

        for start in range(0, len(items), self.chunk_size):
            if should_stop and should_stop():
                warnings.append("已取消：剩余批次未翻译")
                break
            chunk = items[start:start + self.chunk_size]
            payload = [
                {
                    "id": it["id"],
                    "src": it["text"],
                    **({"page": it["page"]} if it.get("page") else {}),
                    **({"layout": "竖排"} if it.get("vertical") else {}),
                }
                for it in chunk
            ]
            user = json.dumps({"items": payload}, ensure_ascii=False) + gtxt + ctxt
            try:
                raw = self._chat(SYSTEM_PROMPT, user)
                data = _extract_json(raw)
                got = data.get("items") if isinstance(data, dict) else data
                if not isinstance(got, list):
                    raise TranslateError("返回结构里没有 items")
                for row in got:
                    if not isinstance(row, dict):
                        continue
                    bid = int(row.get("id", -1))
                    zh = (row.get("zh") or row.get("text") or "").strip()
                    if bid in want and zh:
                        result[bid] = zh
            except Exception as e:
                # 单条请求（单框重翻译）没有「第几批」这回事，别让提示显得像批量失败
                msg = f"第 {start // self.chunk_size + 1} 批翻译失败：{e}" if len(items) > 1 else f"翻译失败：{e}"
                warnings.append(msg)
                # 兜底：逐条重试一次
                for it in chunk:
                    if it["id"] in result:
                        continue
                    if should_stop and should_stop():
                        break
                    try:
                        raw = self._chat(
                            SYSTEM_PROMPT,
                            json.dumps({"items": [{"id": it["id"], "src": it["text"]}]}, ensure_ascii=False) + gtxt + ctxt,
                        )
                        data = _extract_json(raw)
                        got = data.get("items") if isinstance(data, dict) else data
                        for row in got or []:
                            zh = (row.get("zh") or "").strip()
                            rid = int(row.get("id", -1))
                            if rid in want and zh:
                                result[rid] = zh
                    except Exception:
                        pass
        return result, warnings
