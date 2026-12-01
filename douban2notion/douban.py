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

rating = {
    1: "⭐️",
    2: "⭐️⭐️",
    3: "⭐️⭐️⭐️",
    4: "⭐️⭐️⭐️⭐️",
    5: "⭐️⭐️⭐️⭐️⭐️",
}
movie_status = {"mark": "想看", "doing": "在看", "done": "看过"}
book_status = {"mark": "想读", "doing": "在读", "done": "读过"}


class DoubanApiError(RuntimeError):
    pass

def _frodo_sign(path: str) -> tuple[str, str]:
    ts = str(int(time.time()))
    path_encoded = urllib.parse.quote(path, safe="")
    raw = f"GET&{path_encoded}&{ts}"
    sig = base64.b64encode(
        hmac.new(HMAC_SECRET, raw.encode(), hashlib.sha1).digest()
    ).decode()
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
        try:
            code = resp.json().get("code")
        except Exception:
            code = None
        raise DoubanApiError(f"Frodo request failed: {path} | HTTP {resp.status_code} | code={code}")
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
        print(f"[{type_}/{status}] fetched {len(results)}")
        offset += len(interests)
    return results

@retry(stop_max_attempt_number=3, wait_fixed=5000)
def fetch_reviews(user: str, type_: str) -> dict[str, list[dict]]:
    path = f"/api/v2/user/{user}/reviews"
    offset = 0
    reviews_dict: dict[str, list[dict]] = {}
    while True:
        try:
            payload = _frodo_get(path, params={"type": type_, "start": offset, "count": 50})
        except DoubanApiError:
            break
        reviews = payload.get("reviews") or []
        if not reviews:
            break
        for rev in reviews:
            subject = rev.get("subject") or {}
            subject_url = str(subject.get("url") or "").strip()
            full_text = rev.get("content") or rev.get("abstract") or ""
            full_text = re.sub(r"<br\s*/?>", "\n", full_text)
            full_text = re.sub(r"<[^>]+>", "", full_text).strip()
            if subject_url and full_text:
                reviews_dict.setdefault(subject_url, []).append({
                    "title": (rev.get("title") or "无标题长评").strip(),
                    "content": full_text,
                    "url": rev.get("url") or "",
                })
        offset += len(reviews)
    return reviews_dict

def _build_review_blocks(review_list: list[dict]) -> list[dict]:
    blocks = [{"object": "block", "type": "heading_2", "heading_2": {"rich_text": [{"type": "text", "text": {"content": "我的长评"}}]}}]
    for rev in review_list:
        blocks.append({"object": "block", "type": "heading_3", "heading_3": {"rich_text": [{"type": "text", "text": {"content": rev["title"][:200]}}]}})
        for para in rev["content"].split("\n"):
            para = para.strip()
            if not para:
                continue
            for i in range(0, len(para), 1900):
                blocks.append({"object": "block", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": para[i:i + 1900]}}]}})
    return blocks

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
            notion_movie_dict[item_key] = {
                "状态": movie.get("状态"), "日期": movie.get("日期"), "评分": movie.get("评分"),
                "主演": movie.get("主演"), "年份": movie.get("年份"),
                "制片国家/地区": movie.get("制片国家/地区"), "page_id": i.get("id"),
            }

    results = []
    for status in movie_status:
        results.extend(fetch_subjects(douban_name, "movie", status))
    movie_reviews = fetch_reviews(douban_name, "movie")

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
            else:
                create_time = None

            movie["豆瓣链接"] = subject.get("url")
            movie["状态"] = movie_status.get(result.get("status"))
            if result.get("rating"):
                movie["评分"] = rating.get(result["rating"].get("value"))
            if subject.get("year"):
                movie["年份"] = str(subject["year"]).strip()

            # 🌟 修复：增强国家/地区的抓取逻辑 (Frodo 接口经常放在 card_subtitle)
            countries = subject.get("countries") or []
            if not countries and subject.get("card_subtitle"):
                # 匹配 "1994 / 美国 / 犯罪 剧情"
                parts = [p.strip() for p in subject.get("card_subtitle").split("/")]
                if len(parts) >= 2 and parts[1]:
                    if not parts[1].isdigit():
                        countries = [c.strip() for c in parts[1].split(",") if c.strip()]
            
            if countries:
                movie["制片国家/地区"] = [
                    str(x).strip().replace(",", " ") for x in countries if x and str(x).strip()
                ]

            item_key = _notion_item_key(_douban_link(movie), movie.get("电影名"))
            existing = notion_movie_dict.get(item_key) if item_key else None
            if existing is None:
                existing = notion_movie_dict.get(("title", str(movie.get("电影名") or "").strip()))

            if item_key and existing:
                # 如果已经存在，根据字段是否缺失决定是否更新
                if (
                    existing.get("日期") != movie.get("日期")
                    or existing.get("状态") != movie.get("状态")
                    or existing.get("评分") != movie.get("评分")
                    or not existing.get("主演")
                    or (movie.get("年份") and not existing.get("年份"))
                    or (movie.get("制片国家/地区") and not existing.get("制片国家/地区"))
                ):
                    if subject.get("actors"):
                        movie["主演"] = [a["name"].strip() for a in subject["actors"][:5] if a and a.get("name")]
                    
                    properties = utils.get_properties(movie, movie_properties_type_dict)
                    if create_time:
                        notion_helper.get_date_relation(properties, create_time)
                    
                    # 🌟 修复：将演员名字转为关联页面 ID
                    if "主演" in movie and movie["主演"]:
                        actor_ids = []
                        for actor_name in movie["主演"]:
                            actor_id = notion_helper.get_relation_id(actor_name, notion_helper.actor_database_id, USER_ICON_URL)
                            if actor_id:
                                actor_ids.append({"id": actor_id})
                        if actor_ids:
                            properties["主演"] = {"relation": actor_ids}

                    print(f"更新{movie['电影名']}")
                    notion_helper.update_page(page_id=existing["page_id"], properties=properties)
            else:
                print(f"插入{movie['电影名']}")
                pic = subject.get("pic") or {}
                cover = pic.get("normal") if isinstance(pic, dict) else None
                if cover and not cover.endswith(".webp"):
                    cover = cover.rsplit(".", 1)[0] + ".webp"

                if subject.get("genres"):
                    movie["类型"] = [x.strip().replace(",", " ") for x in subject["genres"] if x and x.strip()]
            # 处理导演
               if subject.get("directors") and notion_helper.actor_database_id:
                  dir_ids = []
                  for d in subject["directors"]:
                      name = d.get("name", "").strip()
                      if name:
                         pid = notion_helper.get_relation_id(name, notion_helper.actor_database_id, "")
                         if pid: dir_ids.append({"id": pid})
                  if dir_ids: properties["导演"] = {"relation": dir_ids}

            # 处理主演
           if subject.get("actors") and notion_helper.actor_database_id:
                act_ids = []
                for a in subject["actors"][:5]:
                    name = a.get("name", "").strip()
                    if name:
                        pid = notion_helper.get_relation_id(name, notion_helper.actor_database_id, "")
                        if pid: act_ids.append({"id": pid})
                if act_ids: properties["主演"] = {"relation": act_ids}
                if result.get("tags"):
                    movie["标签"] = [x.strip().replace(",", " ") for x in result["tags"] if x and x.strip()]

                properties = utils.get_properties(movie, movie_properties_type_dict)
                if create_time:
                    notion_helper.get_date_relation(properties, create_time)

                # 🌟 修复：将演员名字转为关联页面 ID
                if "主演" in movie and movie["主演"]:
                    actor_ids = []
                    for actor_name in movie["主演"]:
                        actor_id = notion_helper.get_relation_id(actor_name, notion_helper.actor_database_id, USER_ICON_URL)
                        if actor_id:
                            actor_ids.append({"id": actor_id})
                    if actor_ids:
                        properties["主演"] = {"relation": actor_ids}

                children = []
                if result.get("comment"):
                    children.extend([
                        {"object": "block", "type": "heading_2", "heading_2": {"rich_text": [{"type": "text", "text": {"content": "我的短评"}}]}},
                        {"object": "block", "type": "quote", "quote": {"rich_text": [{"type": "text", "text": {"content": str(result["comment"])[:2000]}}]}},
                    ])
                item_reviews = movie_reviews.get(str(movie.get("豆瓣链接") or "").strip())
                if item_reviews:
                    children.extend(_build_review_blocks(item_reviews))
                if subject.get("intro"):
                    children.extend([
                        {"object": "block", "type": "heading_2", "heading_2": {"rich_text": [{"type": "text", "text": {"content": "剧情简介"}}]}},
                        {"object": "block", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": str(subject["intro"])[:2000]}}]}},
                    ])

                notion_helper.client.pages.create(
                    parent={"database_id": notion_helper.movie_database_id, "type": "database_id"},
                    properties=notion_helper._filter_database_properties(notion_helper.movie_database_id, properties),
                    icon=get_icon(cover) if cover else None,
                    children=children,
                )
        except Exception as e:
            print(f"⚠️ 处理电影《{title}》时跳过，原因: {e}")
            continue

# ========== 图书同步（保持不变，略作精简） ==========
def insert_book(douban_name: str, notion_helper: NotionHelper) -> None:
    # 此处保持你原来的图书逻辑不变，直接复制上一版即可
    pass

# ========== 入口 ==========
def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("type", choices=["movie", "book"])
    args = parser.parse_args()

    notion_helper = NotionHelper(args.type)
    douban_name = os.getenv("DOUBAN_NAME")
    if not douban_name:
        raise ValueError("环境变量 DOUBAN_NAME 未设置")

    if args.type == "movie":
        insert_movie(douban_name, notion_helper)
    else:
        # insert_book(douban_name, notion_helper)
        print("请补齐 book 逻辑")

if __name__ == "__main__":
    main()
