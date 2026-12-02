import argparse
import base64
import hashlib
import hmac
import os
import random
import re
import time
import urllib.parse
from typing import Any

import pendulum
import requests
from retrying import retry

from douban2notion.notion_helper import NotionHelper
from douban2notion import utils
from douban2notion.config import movie_properties_type_dict, book_properties_type_dict, USER_ICON_URL
from douban2notion.utils import get_icon
from dotenv import load_dotenv

load_dotenv()

# ========== Frodo API 配置 ==========
FRODO_HOST = "frodo.douban.com"
FRODO_BASE = f"https://{FRODO_HOST}"
API_KEY = "0dad551ec0f84ed02907ff5c42e8ec70"
HMAC_SECRET = b"bf7dddc7c9cfe6f7"

FRODO_HEADERS = {
    "User-Agent": (
        "api-client/1 com.douban.frodo/7.22.0.beta9(231) Android/23 "
        "product/Mate40 vendor/HUAWEI model/Mate40 rom/android"
    ),
    "Accept": "application/json",
    "X-Requested-With": "com.douban.frodo",
}

DOUBAN_REQUEST_TIMEOUT = (20, 60)
rating = {1: "⭐️", 2: "⭐️⭐️", 3: "⭐️⭐️⭐️", 4: "⭐️⭐️⭐️⭐️", 5: "⭐️⭐️⭐️⭐️⭐️"}
movie_status = {"mark": "想看", "doing": "在看", "done": "看过"}
book_status = {"mark": "想读", "doing": "在读", "done": "读过"}
SUBJECT_DETAIL_CACHE: dict[str, dict[str, Any]] = {}


class DoubanApiError(RuntimeError):
    pass


def _frodo_sign(path: str) -> tuple[str, str]:
    ts = str(int(time.time()))
    path_encoded = urllib.parse.quote(path, safe="")
    raw = f"GET&{path_encoded}&{ts}"
    sig = base64.b64encode(hmac.new(HMAC_SECRET, raw.encode(), hashlib.sha1).digest()).decode()
    return sig, ts


def _frodo_get(path: str, params: dict | None = None) -> dict[str, Any]:
    sig, ts = _frodo_sign(path)
    query = {"apiKey": API_KEY, "_ts": ts, "_sig": sig, "os_rom": "android"}
    if params:
        query.update(params)
    url = f"{FRODO_BASE}{path}"
    time.sleep(random.uniform(1.0, 2.5))
    resp = requests.get(url, headers=FRODO_HEADERS, params=query, timeout=DOUBAN_REQUEST_TIMEOUT)
    if not resp.ok:
        raise DoubanApiError(f"Frodo request failed: {path} | HTTP {resp.status_code}")
    return resp.json()


@retry(stop_max_attempt_number=3, wait_fixed=5000)
def fetch_subjects(user: str, type_: str, status: str) -> list[dict]:
    path = f"/api/v2/user/{user}/interests"
    offset = 0
    results = []
    while True:
        payload = _frodo_get(path, params={"type": type_, "status": status, "start": offset, "count": 50})
        interests = payload.get("interests") or []
        if not interests:
            break
        results.extend(interests)
        offset += len(interests)
    return results

@retry(stop_max_attempt_number=2, wait_fixed=5000)
def fetch_movie_detail(subject_id: str, subject_type: str = "movie") -> dict[str, Any]:
    """获取电影/剧集详情（含完整内容简介 intro）"""
    cache_key = f"{subject_type}_{subject_id}"
    if cache_key in SUBJECT_DETAIL_CACHE:
        return SUBJECT_DETAIL_CACHE[cache_key]
    
    # 区分电影和剧集
    path_type = "tv" if subject_type == "tv" else "movie"
    
    # 先尝试标准接口，失败则尝试 subject 接口
    paths_to_try = [
        f"/api/v2/{path_type}/{subject_id}",
        f"/api/v2/{path_type}/subject/{subject_id}"
    ]
    
    last_error = None
    for path in paths_to_try:
        try:
            payload = _frodo_get(path)
            if payload and "intro" in payload:
                SUBJECT_DETAIL_CACHE[cache_key] = payload
                return payload
        except Exception as e:
            last_error = e
            continue
            
    # 如果全都失败了，返回空字典，不让外层崩溃
    print(f"⚠️ 详情接口风控拦截或不存在: {subject_id}, 错误: {last_error}")
    return {}

def _split_text_chunks(text: str, max_len: int = 1900) -> list[str]:
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    chunks: list[str] = []
    for para in cleaned.splitlines():
        para = para.strip()
        if not para:
            continue
        for i in range(0, len(para), max_len):
            chunks.append(para[i : i + max_len])
    return chunks


def _build_heading_block(title: str) -> dict[str, Any]:
    return {
        "object": "block",
        "type": "heading_2",
        "heading_2": {"rich_text": [{"type": "text", "text": {"content": title}}]},
    }


def _build_paragraph_blocks(text: str) -> list[dict[str, Any]]:
    return [
        {
            "object": "block",
            "type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "text": {"content": chunk}}]},
        }
        for chunk in _split_text_chunks(text)
    ]


def _build_movie_body_blocks(comment: str, intro: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    comment_blocks = _build_paragraph_blocks(comment)
    if comment_blocks:
        blocks.append(_build_heading_block("我的短评"))
        blocks.extend(comment_blocks)

    intro_blocks = _build_paragraph_blocks(intro)
    if intro_blocks:
        blocks.append(_build_heading_block("内容简介"))
        blocks.extend(intro_blocks)

    return blocks


def _extract_heading_text(block: dict[str, Any]) -> str:
    btype = block.get("type")
    if btype in ("heading_1", "heading_2", "heading_3"):
        rich_text = block.get(btype, {}).get("rich_text", [])
        return "".join(t.get("plain_text", "") for t in rich_text).strip()
    return ""


def _sync_movie_body_blocks(notion_helper: NotionHelper, page_id: str, comment: str, intro: str) -> None:
    existing_blocks = notion_helper.get_block_children(page_id) or []
    existing_headings = {_extract_heading_text(b) for b in existing_blocks}

    has_comment_section = any(h in existing_headings for h in ("我的短评", "短评"))
    has_intro_section = "内容简介" in existing_headings

    if not has_comment_section and not has_intro_section:
        blocks = _build_movie_body_blocks(comment, intro)
        if blocks:
            notion_helper.append_blocks(block_id=page_id, children=blocks)
        return

    if not has_intro_section:
        intro_blocks = _build_paragraph_blocks(intro)
        if intro_blocks:
            blocks = [_build_heading_block("内容简介"), *intro_blocks]
            notion_helper.append_blocks(block_id=page_id, children=blocks)


def _has_intro_block(notion_helper: NotionHelper, page_id: str) -> bool:
    existing_blocks = notion_helper.get_block_children(page_id) or []
    return any(_extract_heading_text(b) == "内容简介" for b in existing_blocks)


def _notion_item_key(link: str | None, title: str | None):
    for kind, value in (("url", link), ("title", title)):
        normalized = str(value or "").strip()
        if normalized:
            return kind, normalized
    return None


def _douban_link(item: dict) -> str | None:
    for key in ("豆瓣", "豆瓣链接"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return None


# ========== 电影同步 ==========
def insert_movie(douban_name: str, notion_helper: NotionHelper) -> None:
    notion_movies = notion_helper.query_all(database_id=notion_helper.movie_database_id)
    notion_movie_dict = {}
    for i in notion_movies:
        movie = {k: utils.get_property_value(v) for k, v in i.get("properties", {}).items()}
        item_key = _notion_item_key(_douban_link(movie), movie.get("电影名"))
        if item_key:
            notion_movie_dict[item_key] = {"page_id": i.get("id")}

    results = []
    for status in movie_status:
        results.extend(fetch_subjects(douban_name, "movie", status))

    for result in results:
        subject = result.get("subject")
        if not subject:
            continue
        title = subject.get("title") or "未知电影"

        try:
            movie: dict[str, Any] = {"电影名": title}
            create_time = result.get("create_time")
            if create_time:
                create_time = pendulum.parse(create_time, tz=utils.tz).replace(second=0)
                movie["日期"] = create_time.int_timestamp

            movie["豆瓣链接"] = subject.get("url")
            movie["状态"] = movie_status.get(result.get("status"))
            if result.get("rating"):
                movie["评分"] = rating.get(result["rating"].get("value"))
            if subject.get("year"):
                movie["年份"] = str(subject["year"]).strip()

            countries = subject.get("countries") or []
            if not countries and subject.get("card_subtitle"):
                parts = [p.strip() for p in subject.get("card_subtitle").split("/")]
                if len(parts) >= 2 and not parts[1].isdigit():
                    countries = [c.strip() for c in parts[1].split(",") if c.strip()]
            if countries:
                movie["制片国家/地区"] = [str(x).strip().replace(",", " ") for x in countries if x]

            properties = utils.get_properties(movie, movie_properties_type_dict)
            if create_time:
                notion_helper.get_date_relation(properties, create_time)

            if subject.get("directors") and notion_helper.actor_database_id:
                dir_ids = []
                for d in subject["directors"]:
                    name = d.get("name", "").strip()
                    if name:
                        pid = notion_helper.get_relation_id(name, notion_helper.actor_database_id, USER_ICON_URL)
                        if pid:
                            dir_ids.append({"id": pid})
                if dir_ids:
                    properties["导演"] = {"relation": dir_ids}

            if subject.get("actors") and notion_helper.actor_database_id:
                act_ids = []
                for a in subject["actors"][:5]:
                    name = a.get("name", "").strip()
                    if name:
                        pid = notion_helper.get_relation_id(name, notion_helper.actor_database_id, "")
                        if pid:
                            act_ids.append({"id": pid})
                if act_ids:
                    properties["主演"] = {"relation": act_ids}

            item_key = _notion_item_key(_douban_link(movie), movie.get("电影名"))
            existing = notion_movie_dict.get(item_key) if item_key else None
            if existing is None:
                existing = notion_movie_dict.get(("title", str(movie.get("电影名") or "").strip()))

            comment = (result.get("comment") or "").strip()
            intro = (subject.get("intro") or "").strip()
            subject_id = str(subject.get("id") or "").strip()

            need_intro = (existing is None) or (not _has_intro_block(notion_helper, existing["page_id"]))
            if not intro and need_intro and subject_id:
                subject_type = subject.get("type", "movie")
                detail = fetch_movie_detail(subject_id, subject_type)
                intro = (detail.get("intro") or "").strip() if detail else ""
                if not intro:
                    print(f"⚠️ 未能获取《{title}》的剧情简介（接口风控），但继续同步基础信息")

            if existing:
                print(f"更新{movie['电影名']}")
                notion_helper.update_page(page_id=existing["page_id"], properties=properties)
                _sync_movie_body_blocks(notion_helper, existing["page_id"], comment, intro)
            else:
                print(f"插入{movie['电影名']}")
                pic = subject.get("pic") or {}
                cover = pic.get("normal") if isinstance(pic, dict) else None
                if cover and not cover.endswith(".webp"):
                    cover = cover.rsplit(".", 1)[0] + ".webp"

                if subject.get("genres"):
                    movie["类型"] = [x.strip().replace(",", " ") for x in subject["genres"] if x and x.strip()]
                if result.get("tags"):
                    movie["标签"] = [x.strip().replace(",", " ") for x in result["tags"] if x and x.strip()]

                insert_props = utils.get_properties(movie, movie_properties_type_dict)
                if create_time:
                    notion_helper.get_date_relation(insert_props, create_time)
                if "导演" in properties:
                    insert_props["导演"] = properties["导演"]
                if "主演" in properties:
                    insert_props["主演"] = properties["主演"]

                create_kwargs: dict[str, Any] = {
                    "parent": {"database_id": notion_helper.movie_database_id, "type": "database_id"},
                    "properties": notion_helper._filter_database_properties(notion_helper.movie_database_id, insert_props),
                    "icon": get_icon(cover) if cover else None,
                }
                body_blocks = _build_movie_body_blocks(comment, intro)
                if body_blocks:
                    create_kwargs["children"] = body_blocks

                notion_helper.client.pages.create(**create_kwargs)
        except Exception as e:
            print(f"⚠️ 处理《{title}》时跳过，原因: {e}")


# ========== 图书同步 ==========
def insert_book(douban_name: str, notion_helper: NotionHelper) -> None:
    notion_books = notion_helper.query_all(database_id=notion_helper.book_database_id)
    notion_book_dict = {}
    for i in notion_books:
        book = {k: utils.get_property_value(v) for k, v in i.get("properties", {}).items()}
        item_key = _notion_item_key(_douban_link(book), book.get("书名"))
        if item_key:
            notion_book_dict[item_key] = {
                "短评": book.get("短评"),
                "状态": book.get("状态"),
                "日期": book.get("日期"),
                "评分": book.get("评分"),
                "封面": book.get("封面"),
                "page_id": i.get("id"),
            }

    print(f"Notion 已有图书数量: {len(notion_book_dict)}")
    results = []
    for status in book_status:
        results.extend(fetch_subjects(douban_name, "book", status))
    print(f"从豆瓣抓取到图书数量: {len(results)}")

    for result in results:
        if not result:
            continue
        subject = result.get("subject")
        if not subject:
            continue
            
        book: dict[str, Any] = {"书名": subject.get("title") or "未知图书"}
        create_time = result.get("create_time")
        if create_time:
            create_time = pendulum.parse(create_time, tz=utils.tz).replace(second=0)
            book["日期"] = create_time.int_timestamp
        else:
            create_time = None

        book["豆瓣链接"] = subject.get("url")
        book["状态"] = book_status.get(result.get("status"))
        
        pic = subject.get("pic") or {}
        cover = pic.get("large") or pic.get("normal") if isinstance(pic, dict) else None
        if cover and not cover.endswith(".webp"):
            cover = cover.rsplit(".", 1)[0] + ".webp"
        book["封面"] = cover

        if result.get("rating"):
            book["评分"] = rating.get(result["rating"].get("value"))
        if result.get("tags"):
            book["标签"] = [x.strip().replace(",", " ") for x in result["tags"] if x and x.strip()]
        if result.get("comment"):
            book["短评"] = str(result.get("comment"))[:2000]

        item_key = _notion_item_key(_douban_link(book), book.get("书名"))
        existing = notion_book_dict.get(item_key) if item_key else None
        if existing is None:
            existing = notion_book_dict.get(("title", str(book.get("书名") or "").strip()))

        if item_key and existing:
            if (
                existing.get("封面") is None
                or existing.get("封面") != book.get("封面")
                or existing.get("日期") != book.get("日期")
                or existing.get("状态") != book.get("状态")
                or existing.get("评分") != book.get("评分")
            ):
                print(f"更新{book.get('书名')}")
                properties = utils.get_properties(book, book_properties_type_dict)
                if create_time:
                    notion_helper.get_date_relation(properties, create_time)
                notion_helper.update_page(page_id=existing["page_id"], properties=properties)

                # 补充：如果已存在的图书缺少内容简介，则追加
                intro = (subject.get("intro") or "").strip()
                if intro and not _has_intro_block(notion_helper, existing["page_id"]):
                    intro_blocks = _build_paragraph_blocks(intro)
                    if intro_blocks:
                        blocks = [_build_heading_block("内容简介"), *intro_blocks]
                        notion_helper.append_blocks(block_id=existing["page_id"], children=blocks)
        else:
            print(f"插入{book.get('书名')}")
            
            # 处理出版社
            press = []
            for p in subject.get("press") or []:
                press.extend(p.split(","))
            book["出版社"] = [p.strip() for p in press if p.strip()]
            
            # 处理作者
            if subject.get("author"):
                book["作者"] = [a.strip().replace(",", " ") for a in subject.get("author")[:100] if a.strip()]
            
            # 处理出版年
            pubdate = subject.get("pubdate")
            if pubdate:
                book["出版年"] = pubdate[0] if isinstance(pubdate, list) else str(pubdate)

            properties = utils.get_properties(book, book_properties_type_dict)
            if create_time:
                notion_helper.get_date_relation(properties, create_time)

            # 修复：构建正文块时使用分段逻辑，彻底解决 2000 字符超限报错
            children = []
            if result.get("comment"):
                children.append(_build_heading_block("我的短评"))
                for chunk in _split_text_chunks(str(result["comment"]), 1900):
                    children.append({
                        "object": "block",
                        "type": "quote",
                        "quote": {"rich_text": [{"type": "text", "text": {"content": chunk}}]},
                    })
                    
            if subject.get("intro"):
                children.append(_build_heading_block("内容简介"))
                children.extend(_build_paragraph_blocks(str(subject["intro"])))

            notion_helper.client.pages.create(
                parent={"database_id": notion_helper.book_database_id, "type": "database_id"},
                properties=notion_helper._filter_database_properties(notion_helper.book_database_id, properties),
                icon=get_icon(cover) if cover else None,
                children=children,
            )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("type", choices=["movie", "book"])
    args = parser.parse_args()

    notion_helper = NotionHelper(args.type)
    douban_name = os.getenv("DOUBAN_NAME")

    if args.type == "movie":
        insert_movie(douban_name, notion_helper)
    else:
        insert_book(douban_name, notion_helper)


if __name__ == "__main__":
    main()
