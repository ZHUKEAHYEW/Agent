import concurrent.futures
import json
import os
from typing import Dict, List, Optional

import requests
from bs4 import BeautifulSoup

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
DEFAULT_TAVILY_API_KEY = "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"


def _get_tavily_api_key() -> str:
    return (
        os.getenv("TAVILY_API_KEY")
        or os.getenv("TAVILY_KEY")
        or os.getenv("TAVILY_API_TOKEN")
        or DEFAULT_TAVILY_API_KEY
        or ""
    ).strip()


def _json_response(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _extract_text_from_html(html: str, max_chars: int) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form", "iframe", "noscript", "svg"]):
        tag.decompose()

    main_block = soup.find("article") or soup.find("main") or soup.body or soup
    text = main_block.get_text(separator=" ", strip=True)
    compact = " ".join(text.split())
    return compact[:max_chars]


def _http_extract(url: str, max_chars: int) -> Dict[str, str]:
    try:
        resp = requests.get(
            url,
            timeout=12,
            allow_redirects=True,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            },
        )
    except requests.RequestException as e:
        return {"status": "error", "url": url, "message": f"网页请求失败: {e}"}

    if resp.status_code != 200:
        return {"status": "error", "url": url, "message": f"网页返回非 200 状态码: {resp.status_code}"}

    resp.encoding = resp.apparent_encoding
    title = ""
    try:
        title = BeautifulSoup(resp.text, "html.parser").title.get_text(strip=True)
    except Exception:
        pass

    return {
        "status": "ok",
        "url": resp.url,
        "title": title,
        "content": _extract_text_from_html(resp.text, max_chars=max_chars),
    }


def _tavily_extract(url: str, max_chars: int) -> Dict[str, str]:
    api_key = _get_tavily_api_key()
    if not api_key:
        return _http_extract(url, max_chars=max_chars)

    payload = {
        "api_key": api_key,
        "urls": [url],
        "extract_depth": "advanced",
        "format": "markdown",
    }
    try:
        resp = requests.post(TAVILY_EXTRACT_URL, json=payload, timeout=20)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        return {"status": "error", "url": url, "message": f"Tavily extract 请求失败: {e}"}
    except ValueError as e:
        return {"status": "error", "url": url, "message": f"Tavily extract 返回非 JSON: {e}"}

    results = data.get("results") or []
    if not results:
        return {"status": "error", "url": url, "message": "Tavily extract 未返回正文结果。"}

    item = results[0]
    content = (item.get("raw_content") or item.get("content") or "")[:max_chars]
    return {
        "status": "ok",
        "url": item.get("url", url),
        "title": item.get("title", ""),
        "content": content,
    }


def read_page_content(url: str, max_chars: int = 2600) -> str:
    """读取单个网页正文，优先走 Tavily extract。"""
    max_chars = max(800, min(max_chars, 5000))
    url = (url or "").strip()
    if not url.startswith("http"):
        return _json_response(
            {"status": "error", "url": url, "message": "链接格式非法，必须以 http/https 开头。"}
        )

    return _json_response(_tavily_extract(url, max_chars=max_chars))


def _deep_read_results(results: List[Dict[str, str]], max_chars: int) -> None:
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(results))) as executor:
        future_to_index = {
            executor.submit(_tavily_extract, item["url"], max_chars): idx
            for idx, item in enumerate(results)
            if item.get("url", "").startswith("http")
        }
        for future in concurrent.futures.as_completed(future_to_index, timeout=30):
            idx = future_to_index[future]
            try:
                page_data = future.result()
                if page_data.get("status") == "ok":
                    results[idx]["content_preview"] = page_data.get("content", "")
                else:
                    results[idx]["read_error"] = page_data.get("message", "读取失败")
            except Exception as exc:
                results[idx]["read_error"] = f"读取异常: {exc}"


def web_search(
    query: str,
    max_results: int = 5,
    deep_read: bool = False,
    max_chars: int = 2000,
    engine: str = "auto",
) -> str:
    """
    使用 Tavily API 联网检索。
    保留 engine 参数仅为兼容旧调用；实际搜索由 Tavily 执行。
    """
    query = (query or "").strip()
    if not query:
        return _json_response({"status": "error", "message": "query 不能为空。"})

    api_key = _get_tavily_api_key()
    if not api_key:
        return _json_response(
            {
                "status": "error",
                "query": query,
                "message": "未配置 TAVILY_API_KEY，无法使用 Tavily 搜索。",
            }
        )

    max_results = max(1, min(max_results, 10))
    max_chars = max(800, min(max_chars, 5000))

    payload = {
        "api_key": api_key,
        "query": query,
        "max_results": max_results,
        "search_depth": "advanced" if deep_read else "basic",
        "include_answer": True,
        "include_raw_content": bool(deep_read),
        "include_images": False,
        "topic": "general",
    }

    try:
        resp = requests.post(TAVILY_SEARCH_URL, json=payload, timeout=25)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        return _json_response(
            {
                "status": "error",
                "query": query,
                "message": f"Tavily 搜索请求失败: {e}",
            }
        )
    except ValueError as e:
        return _json_response(
            {
                "status": "error",
                "query": query,
                "message": f"Tavily 返回非 JSON: {e}",
            }
        )

    raw_results = data.get("results") or []
    results: List[Dict[str, str]] = []
    for item in raw_results[:max_results]:
        row = {
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            "snippet": item.get("content", "")[:280],
            "score": item.get("score"),
            "engine": "tavily",
        }
        raw_content = (item.get("raw_content") or "")[:max_chars]
        if deep_read and raw_content:
            row["content_preview"] = raw_content
        results.append(row)

    if deep_read:
        missing_preview = [r for r in results if not r.get("content_preview") and r.get("url")]
        if missing_preview:
            _deep_read_results(results, max_chars=max_chars)

    return _json_response(
        {
            "status": "ok",
            "engine": "tavily",
            "requested_engine": engine,
            "query": query,
            "count": len(results),
            "answer": data.get("answer", ""),
            "results": results,
        }
    )


SKILL_MANIFEST = {
    "tools": [
        {
            "func": web_search,
            "name": "web_search",
            "spec": {
                "type": "function",
                "function": {
                    "name": "web_search",
                    "description": "使用 Tavily API 进行联网搜索，返回候选结果，并可选读取正文摘要。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "搜索关键词"},
                            "max_results": {
                                "type": "integer",
                                "description": "最多返回多少条结果，范围 1-10，默认 5。",
                            },
                            "deep_read": {
                                "type": "boolean",
                                "description": "是否尽量补充每条结果的正文预览，默认 false。",
                            },
                            "max_chars": {
                                "type": "integer",
                                "description": "正文预览最大字数，范围 800-5000，默认 2000。",
                            },
                            "engine": {
                                "type": "string",
                                "description": "兼容旧参数，当前会被忽略，实际统一使用 Tavily。",
                            },
                        },
                        "required": ["query"],
                    },
                },
            },
        },
        {
            "func": read_page_content,
            "name": "read_page_content",
            "spec": {
                "type": "function",
                "function": {
                    "name": "read_page_content",
                    "description": "深读单个网页正文，优先使用 Tavily extract。",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string", "description": "目标网页链接，必须是 http/https。"},
                            "max_chars": {
                                "type": "integer",
                                "description": "返回的正文字符上限，范围 800-5000，默认 2600。",
                            },
                        },
                        "required": ["url"],
                    },
                },
            },
        },
    ]
}
