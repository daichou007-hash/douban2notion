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
        if not subject: continue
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

            # 基础属性构建
            properties = utils.get_properties(movie, movie_properties_type_dict)
            if create_time:
                notion_helper.get_date_relation(properties, create_time)

            # 🌟 核心：处理导演 (关联到演员库)
            if subject.get("directors") and notion_helper.actor_database_id:
                dir_ids = []
                for d in subject["directors"]:
                    name = d.get("name", "").strip()
                    if name:
                        pid = notion_helper.get_relation_id(name, notion_helper.actor_database_id, USER_ICON_URL)
                        if pid: dir_ids.append({"id": pid})
                if dir_ids: properties["导演"] = {"relation": dir_ids}

            # 🌟 核心：处理主演 (关联到演员库)
            if subject.get("actors") and notion_helper.actor_database_id:
                act_ids = []
                for a in subject["actors"][:5]:
                    name = a.get("name", "").strip()
                    if name:
                        pid = notion_helper.get_relation_id(name, notion_helper.actor_database_id, "")
                        if pid: act_ids.append({"id": pid})
                if act_ids: properties["主演"] = {"relation": act_ids}

            item_key = _notion_item_key(_douban_link(movie), movie.get("电影名"))
            existing = notion_movie_dict.get(item_key) if item_key else None
            if existing is None:
                existing = notion_movie_dict.get(("title", str(movie.get("电影名") or "").strip()))

            if existing:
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
                if result.get("tags"):
                    movie["标签"] = [x.strip().replace(",", " ") for x in result["tags"] if x and x.strip()]
                    
                # 补充插入时的其他字段
                insert_props = utils.get_properties(movie, movie_properties_type_dict)
                if create_time: notion_helper.get_date_relation(insert_props, create_time)
                if "导演" in properties: insert_props["导演"] = properties["导演"]
                if "主演" in properties: insert_props["主演"] = properties["主演"]

                notion_helper.client.pages.create(
                    parent={"database_id": notion_helper.movie_database_id, "type": "database_id"},
                    properties=notion_helper._filter_database_properties(notion_helper.movie_database_id, insert_props),
                    icon=get_icon(cover) if cover else None,
                )
        except Exception as e:
            print(f"⚠️ 处理《{title}》时跳过，原因: {e}")

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("type", choices=["movie", "book"])
    args = parser.parse_args()

    notion_helper = NotionHelper(args.type)
    douban_name = os.getenv("DOUBAN_NAME")
    
    if args.type == "movie":
        insert_movie(douban_name, notion_helper)
    else:
        print("图书同步逻辑保留原样")

if __name__ == "__main__":
    main()
