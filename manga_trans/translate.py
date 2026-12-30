# Copyright (c) 2026 lcohvne. All rights reserved.
# This file is part of Manga-Trans.
# Dual-licensed under the GNU AGPL-3.0 (see LICENSE) and a Commercial License.
# For commercial licensing inquiries, contact: jamsonh@outlook.com

"""翻译：OpenAI 兼容接口，整话批处理 + 术语表。

两个关键设计：
1. 一批送进去的是「按页序编号的一组对白」，模型能看到前后文，代词和人名才不会各说各话。
2. 先跑一遍术语提取，把本话的人名/称谓/专有名词钉死，再带着这张表翻第二遍。
"""
from __future__ import annotations

import json
import re
import time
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
- 如果某条是无法翻译的拟声词/符号，原样返回原文。
- 输入里的 glossary（术语表）和 context（邻近对白）只是参考资料，不要翻译、不要出现在输出里。"""

GLOSSARY_PROMPT = """你是漫画汉化组的术语校对。下面是一话漫画里的全部对白（含前后顺序）。

请提取其中需要统一译法的人名、绰号、称谓、组织名、地名、招式/专有名词，给出建议中文译法。
只输出 JSON：{"terms":[{"src":"原文","zh":"中文","note":"可选说明"}]}
没有则输出 {"terms":[]}。不要输出任何其他内容。"""

# 一次提取最多送多少条对白。整本几百条全送会把提示词撑得太长，而术语分布本来
# 就偏前——人名、称谓几乎都在开头几页就出场了。
GLOSSARY_SAMPLE = 120


def filter_glossary(glossary: list[dict], text: str) -> list[dict]:
    """只保留真正出现在这段原文里的术语。

    单框重翻一次也就十几个字，把整本两百条术语全塞进请求体是白烧 token，
    还会稀释真正相关那几条的权重。实测命中通常 0~3 条。
    """
    if not glossary or not text:
        return []
    low = text.lower()
    return [g for g in glossary if g.get("src") and (g["src"] in text or g["src"].lower() in low)]


def _parse_id(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return -1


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
    # 以前用贪婪正则 \{[\s\S]*\}：模型在 JSON 后补一句「以上是翻译结果 {备注}」时，
    # 正则会把尾巴一起吞进去，json.loads 必然失败。改成从第一个 { / [ 起
    # raw_decode 出一个完整值就收手，后面的解释文字一概不管。
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch not in "{[":
            continue
        try:
            obj, _end = dec.raw_decode(text[i:])
            return obj
        except ValueError:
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
        with httpx.Client(timeout=self.timeout) as client:
            for attempt in range(3):
                try:
                    r = client.post(url, json=payload, headers=headers)
                    if r.status_code in (401, 403):
                        raise TranslateError(f"API {r.status_code}: {r.text[:300]}")
                    if r.status_code >= 400:
                        raise RuntimeError(f"API {r.status_code}: {r.text[:300]}")
                    data = r.json()
                    return data["choices"][0]["message"]["content"]
                except TranslateError as e:
                    last = e
                    break
                except Exception as e:
                    last = e
                    if attempt < 2:
                        time.sleep(min(4.0, 1.0 * (attempt + 1)))
        raise TranslateError(f"翻译请求失败：{last}")

    # ------------------------------------------------------------ 术语表
    def build_glossary(self, items: list[dict]) -> tuple[list[dict], list[str]]:
        """提取术语表，返回 (terms, warnings)。

        以前失败时是 `except: return []`——「本来就没有术语」和「提取挂了」在界面上
        长得一模一样，用户没法判断要不要重试，只能看到一句「术语 0 条」。
        """
        if not items:
            return [], ["没有可提取的原文，先把整本识别一遍"]
        sample = items if len(items) <= GLOSSARY_SAMPLE else items[:GLOSSARY_SAMPLE]
        lines = [f"[{i+1}] {it['text']}" for i, it in enumerate(sample)]
        try:
            raw = self._chat(GLOSSARY_PROMPT, "\n".join(lines))
            data = _extract_json(raw)
        except Exception as e:
            return [], [f"术语提取失败：{e}"]
        rows = data.get("terms", []) if isinstance(data, dict) else []
        terms: list[dict] = []
        seen: set[str] = set()
        for t in rows:
            if not isinstance(t, dict):
                continue
            src = str(t.get("src") or "").strip()
            zh = str(t.get("zh") or "").strip()
            if src and zh and src not in seen:
                seen.add(src)
                terms.append({"src": src, "zh": zh, "manual": False})
        warns: list[str] = []
        if len(sample) < len(items):
            warns.append(f"只按前 {GLOSSARY_SAMPLE} 条对白提取（全书共 {len(items)} 条）")
        if not terms:
            warns.append("模型没有给出任何术语（本书可能确实没有专有名词）")
        return terms, warns

    # ------------------------------------------------------------ 请求体
    @staticmethod
    def _user_message(rows: list[dict], glossary: list[dict], context: str) -> str:
        """一次请求的 user 消息：术语表和上下文都放进同一个 JSON。

        以前是把 `json.dumps({"items":...})` 后面再拼两段中文文本块。要求模型
        「只输出 JSON」，却先给它看非 JSON 的前缀/后缀——强模型扛得住，本地跑的
        7B 会把「【术语表】」也当成待翻内容。mock 服务靠 split("\\n\\n")[0] 绕开，
        恰好说明结构不干净。
        """
        body: dict[str, Any] = {"items": rows}
        if glossary:
            body["glossary"] = [{"src": g["src"], "zh": g["zh"]} for g in glossary]
        if context.strip():
            body["context"] = {
                "note": "同页邻近对白，仅供理解上下文、统一人名与语气；不要翻译、不要输出这些行",
                "lines": [ln.strip() for ln in context.strip().splitlines() if ln.strip()],
            }
        return json.dumps(body, ensure_ascii=False)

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
            user = self._user_message(payload, glossary, context)
            try:
                raw = self._chat(SYSTEM_PROMPT, user)
                data = _extract_json(raw)
                got = data.get("items") if isinstance(data, dict) else data
                if not isinstance(got, list):
                    raise TranslateError("返回结构里没有 items")
                for row in got:
                    if not isinstance(row, dict):
                        continue
                    bid = _parse_id(row.get("id", -1))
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
                            self._user_message([{"id": it["id"], "src": it["text"]}],
                                               glossary, context),
                        )
                        data = _extract_json(raw)
                        got = data.get("items") if isinstance(data, dict) else data
                        for row in got or []:
                            if not isinstance(row, dict):
                                continue
                            zh = (row.get("zh") or "").strip()
                            rid = _parse_id(row.get("id", -1))
                            if rid in want and zh:
                                result[rid] = zh
                    except Exception:
                        pass
        return result, warnings
