import argparse
from email import feedparser
import json
import os
import re
import random
import time
from bs4 import BeautifulSoup
import pendulum
from retrying import retry
import requests
from douban2notion.notion_helper import NotionHelper
from douban2notion import utils

DOUBAN_API_HOST = os.getenv("DOUBAN_API_HOST", "://douban.com")
DOUBAN_API_KEY = os.getenv("DOUBAN_API_KEY", "0ac44ae016490db2204ce0a042db2916")

from douban2notion.config import movie_properties_type_dict, book_properties_type_dict, TAG_ICON_URL, USER_ICON_URL
from douban2notion.utils import get_icon
from dotenv import load_dotenv

load_dotenv()
rating = {
    1: "⭐️",
    2: "⭐️⭐️",
    3: "⭐️⭐️⭐️",
    4: "⭐️⭐️⭐️⭐️",
    5: "⭐️⭐️⭐️⭐️⭐️",
}
movie_status = {
    "mark": "想看",
    "doing": "在看",
    "done": "看过",
}
book_status = {
    "mark": "想读",
    "doing": "在读",
    "done": "读过",
}
AUTH_TOKEN = os.getenv("AUTH_TOKEN")
DOUBAN_REQUEST_TIMEOUT = (20, 60)

headers = {
    "host": DOUBAN_API_HOST,
    "user-agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 15_3 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.16(0x18001023) NetType/WIFI Language/zh_CN",
    "referer": "https://servicewechat.com",
}
INVALID_TOKEN_CODES = {103, 106, 109, 111, 112}


class DoubanApiError(RuntimeError):
    pass


def _request_headers(use_token):
    request_headers = dict(headers)
    if use_token and AUTH_TOKEN:
        request_headers["authorization"] = f"Bearer {AUTH_TOKEN}"
    return request_headers


def _response_error_code(response):
    try:
        payload = response.json()
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    code = payload.get("code")
    if isinstance(code, bool):
        return None
    if isinstance(code, int):
        return code
    if isinstance(code, str) and code.isdigit() and len(code) <= 6:
        return int(code)
    return None


def _fetch_interest_page(user, type_, status, offset):
    url = f"https://{DOUBAN_API_HOST}/api/v2/user/{user}/interests"
    params = {
        "type": type_,
        "count": 50,
        "status": status,
        "start": offset,
        "apikey": DOUBAN_API_KEY,
    }
    time.sleep(random.uniform(1.5, 3.5))
    response = requests.get(
        url,
        headers=_request_headers(True),
        params=params,
        timeout=DOUBAN_REQUEST_TIMEOUT,
    )
    error_code = None if response.ok else _response_error_code(response)
    if (
        not response.ok
        and AUTH_TOKEN
        and (
            response.status_code == 401
            or error_code in INVALID_TOKEN_CODES
        )
    ):
        response = requests.get(
            url,
            headers=_request_headers(False),
            params=params,
            timeout=DOUBAN_REQUEST_TIMEOUT,
        )
        error_code = None if response.ok else _response_error_code(response)
    if not response.ok:
        code_detail = f", code={error_code}" if error_code is not None else ""
        raise DoubanApiError(
            f"Douban interests request failed with HTTP {response.status_code}{code_detail}"
        )
    payload = response.json()
    interests = payload.get("interests") if isinstance(payload, dict) else None
    if not isinstance(interests, list):
        raise DoubanApiError("Douban interests response is missing a list")
    return interests


@retry(stop_max_attempt_number=3, wait_fixed=5000)
def fetch_subjects(user, type_, status):
    offset = 0
    page = 0
    results = []
    while True:
        interests = _fetch_interest_page(user, type_, status, offset)
        if not interests:
            break
        results.extend(interests)
        print(f"size = {len(results)}")
        page += 1
        offset = page * 50
    return results

@retry(stop_max_attempt_number=3, wait_fixed=5000)
def fetch_subjects(user, type_, status):
    offset = 0
    page = 0
    results = []
    while True:
        interests = _fetch_interest_page(user, type_, status, offset)
        if not interests:
            break
        results.extend(interests)
        print(f"size = {len(results)}")
        page += 1
        offset = page * 50
    return results


@retry(stop_max_attempt_number=3, wait_fixed=5000)
def fetch_reviews(user, type_):
    offset = 0
    reviews_dict = {}
    while True:
        url = f"https://{DOUBAN_API_HOST}/api/v2/user/{user}/reviews"
        params = {
            "type": type_,
            "count": 50,
            "start": offset,
            "apikey": DOUBAN_API_KEY,
        }
        time.sleep(random.uniform(1.5, 3.5))
        response = requests.get(
            url,
            headers=_request_headers(True),
            params=params,
            timeout=DOUBAN_REQUEST_TIMEOUT,
        )
        if not response.ok and AUTH_TOKEN:
            response = requests.get(
                url,
                headers=_request_headers(False),
                params=params,
                timeout=DOUBAN_REQUEST_TIMEOUT,
            )
        if not response.ok:
            break
        payload = response.json()
        reviews = payload.get("reviews") if isinstance(payload, dict) else None
        if not reviews:
            break
        for rev in reviews:
            subject = rev.get("subject") or {}
            subject_url = str(subject.get("url") or "").strip()
            full_text = rev.get("content") or rev.get("abstract") or ""
            full_text = re.sub(r'<br\s*/?>', '\n', full_text)
            full_text = re.sub(r'<[^>]+>', '', full_text).strip()
            if subject_url and full_text:
                reviews_dict.setdefault(subject_url, []).append({
                    "title": (rev.get("title") or "无标题长评").strip(),
                    "content": full_text,
                    "url": rev.get("url") or "",
                })
        offset += 50
    print(f"共抓取到 {len(reviews_dict)} 个条目的长评")
    return reviews_dict


def _build_review_blocks(review_list):
    blocks = [
        {
            "object": "block",
            "type": "heading_2",
            "heading_2": {
                "rich_text": [{"type": "text", "text": {"content": "我的长评"}}]
            }
        }
    ]
    for rev in review_list:
        blocks.append({
            "object": "block",
            "type": "heading_3",
            "heading_3": {
                "rich_text": [{"type": "text", "text": {"content": rev["title"][:200]}}]
            }
        })
        for para in rev["content"].split("\n"):
            para = para.strip()
            if not para:
                continue
            for i in range(0, len(para), 1900):
                blocks.append({
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [{"type": "text", "text": {"content": para[i:i+1900]}}]
                    }
                })
    return blocks


def _notion_item_key(link, title):
    for kind, value in (("url", link), ("title", title)):
        normalized = str(value or "").strip()
        if normalized:
            return kind, normalized
    return None


def _douban_link(item):
    if not isinstance(item, dict):
        return None
    for key in ("豆瓣", "豆瓣链接"):
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return None
def insert_movie(douban_name, notion_helper):
    notion_movies = notion_helper.query_all(database_id=notion_helper.movie_database_id)
    notion_movie_dict = {}
    for i in notion_movies:
        movie = {}
        for key, value in i.get("properties").items():
            movie[key] = utils.get_property_value(value)
        item_key = _notion_item_key(_douban_link(movie), movie.get("电影名"))
        if item_key:
            notion_movie_dict[item_key] = {
                "状态": movie.get("状态"),
                "日期": movie.get("日期"),
                "评分": movie.get("评分"),
                "主演": movie.get("主演"),
                "年份": movie.get("年份"),
                "制片国家/地区": movie.get("制片国家/地区"),
                "page_id": i.get("id")
            }
    results = []
    for i in movie_status.keys():
        results.extend(fetch_subjects(douban_name, "movie", i))
    movie_reviews_dict = fetch_reviews(douban_name, "movie")

    for result in results:
        if not result or not result.get("subject"):
            continue
        subject = result.get("subject")
        title = subject.get("title") or "未知电影"
        try:
            movie = {}
            movie["电影名"] = title
            create_time = result.get("create_time")
            if create_time:
                create_time = pendulum.parse(create_time, tz=utils.tz)
                create_time = create_time.replace(second=0)
                movie["日期"] = create_time.int_timestamp
            else:
                create_time = None

            movie["豆瓣链接"] = subject.get("url")
            movie["状态"] = movie_status.get(result.get("status"))
            if result.get("rating"):
                movie["评分"] = rating.get(result.get("rating").get("value"))

            if subject.get("year"):
                movie["年份"] = str(subject.get("year")).strip()

            countries = subject.get("countries")
            if not countries and subject.get("card_subtitle"):
                parts = [p.strip() for p in subject.get("card_subtitle").split("/")]
                if len(parts) >= 2 and parts[1]:
                    if not parts[1].isdigit():
                        countries = parts[1].split()


            if countries:
                movie["制片国家/地区"] = [
                    x.strip().replace(",", " ")
                    for x in countries
                    if x and x.strip()
                ]

            item_key = _notion_item_key(_douban_link(movie), movie.get("电影名"))
            notion_movive = notion_movie_dict.get(item_key) if item_key else None
            if notion_movive is None:
                notion_movive = notion_movie_dict.get(("title", str(movie.get("电影名") or "").strip()))

            if item_key and notion_movive:
                if (
                    notion_movive.get("日期") != movie.get("日期")
                    or notion_movive.get("状态") != movie.get("状态")
                    or notion_movive.get("评分") != movie.get("评分")
                    or not notion_movive.get("主演")
                    or (movie.get("年份") and not notion_movive.get("年份"))
                    or (movie.get("制片国家/地区") and not notion_movive.get("制片国家/地区"))
                ):
                    if not notion_movive.get("主演") and subject.get("actors"):
                        movie["主演"] = [
                            x.get("name").strip().replace(",", " ")
                            for x in subject.get("actors")[0:5]
                            if x and x.get("name") and x.get("name").strip()
                        ]
                    properties = utils.get_properties(movie, movie_properties_type_dict)
                    print(f"更新{movie.get('电影名')}")
                    if create_time:
                        notion_helper.get_date_relation(properties, create_time)
                    notion_helper.update_page(
                        page_id=notion_movive.get("page_id"),
                        properties=properties
                    )
            else:
                print(f"插入{movie.get('电影名')}")
                pic_info = subject.get("pic") or {}
                cover = pic_info.get("normal") if isinstance(pic_info, dict) else None
                if cover and not cover.endswith('.webp'):
                    cover = cover.rsplit('.', 1)[0] + '.webp'

                if subject.get("genres"):
                    movie["类型"] = [x.strip().replace(",", " ") for x in subject.get("genres") if x and x.strip()]

                if subject.get("actors"):
                    movie["主演"] = [
                        x.get("name").strip().replace(",", " ")
                        for x in subject.get("actors")[0:5]
                        if x and x.get("name") and x.get("name").strip()
                    ]

                if subject.get("directors"):
                    movie["导演"] = [
                        x.get("name").strip().replace(",", " ")
                        for x in subject.get("directors")[0:5]
                        if x and x.get("name") and x.get("name").strip()
                    ]

                if result.get("tags"):
                    movie["标签"] = [x.strip().replace(",", " ") for x in result.get("tags") if x and x.strip()]

                properties = utils.get_properties(movie, movie_properties_type_dict)
                if create_time:
                    notion_helper.get_date_relation(properties, create_time)
                parent = {
                    "database_id": notion_helper.movie_database_id,
                    "type": "database_id",
                }

                children = []
                if result.get("comment"):
                    children.extend([
                        {
                            "object": "block",
                            "type": "heading_2",
                            "heading_2": {
                                "rich_text": [{"type": "text", "text": {"content": "我的短评"}}]
                            }
                        },
                        {
                            "object": "block",
                            "type": "quote",
                            "quote": {
                                "rich_text": [{"type": "text", "text": {"content": str(result.get("comment"))[:2000]}}]
                            }
                        }
                    ])

                item_reviews = movie_reviews_dict.get(str(movie.get("豆瓣链接") or "").strip())
                if item_reviews:
                    children.extend(_build_review_blocks(item_reviews))

                if subject.get("intro"):
                    children.extend([
                        {
                            "object": "block",
                            "type": "heading_2",
                            "heading_2": {
                                "rich_text": [{"type": "text", "text": {"content": "剧情简介"}}]
                            }
                        },
                        {
                            "object": "block",
                            "type": "paragraph",
                            "paragraph": {
                                "rich_text": [{"type": "text", "text": {"content": str(subject.get("intro"))[:2000]}}]
                            }
                        }
                    ])

                notion_helper.client.pages.create(
                    parent=parent,
                    properties=notion_helper._filter_database_properties(
                        notion_helper.movie_database_id, properties
                    ),
                    icon=get_icon(cover) if cover else None,
                    children=children,
                )
        except Exception as e:
            print(f"⚠️ 处理电影《{title}》时跳过，原因: {e}")
            continue
def get_first_publish_year(title, douban_url=""):
    search_title = str(title).strip()
    is_en = False
    try:
        if douban_url:
            cookie = os.getenv("DOUBAN_COOKIE", "")
            req_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Cookie": cookie
            }
            page_resp = requests.get(douban_url, headers=req_headers, timeout=10)
            if page_resp.ok:
                match = re.search(r'原作名:</span>\s*([^<\n]+)', page_resp.text)
                if match:
                    search_title = match.group(1).strip()
                    is_en = True
        wiki_domain = "en.wikipedia.org" if is_en else "zh.wikipedia.org"
        wiki_headers = {"User-Agent": "DoubanToNotionBot/1.0 (https://github.com)"}
        wiki_resp = requests.get(
            f"https://{wiki_domain}/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": f"{search_title} book",
                "format": "json",
                "srlimit": 3
            },
            headers=wiki_headers,
            timeout=10
        )
        if wiki_resp.ok and wiki_resp.text.strip():
            results = wiki_resp.json().get("query", {}).get("search", [])
            for item in results:
                snippet = re.sub(r'<[^>]+>', '', item.get("snippet", ""))
                year_match = re.search(r'\b(1\d{3}|20[0-2]\d)\b', snippet)
                if year_match:
                    return year_match.group(1)
    except Exception:
        pass
    return ""


def insert_book(douban_name, notion_helper):
    notion_books = notion_helper.query_all(database_id=notion_helper.book_database_id)
    notion_book_dict = {}
    for i in notion_books:
        book = {}
        for key, value in i.get("properties").items():
            book[key] = utils.get_property_value(value)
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
    print(f"notion {len(notion_book_dict)}")
    results = []
    for i in book_status.keys():
        results.extend(fetch_subjects(douban_name, "book", i))
    book_reviews_dict = fetch_reviews(douban_name, "book")

    for result in results:
        book = {}
        if not result:
            continue
        subject = result.get("subject")
        book["书名"] = subject.get("title")
        create_time = result.get("create_time")
        create_time = pendulum.parse(create_time, tz=utils.tz)
        create_time = create_time.replace(second=0)
        book["日期"] = create_time.int_timestamp
        book["豆瓣链接"] = subject.get("url")
        book["状态"] = book_status.get(result.get("status"))
        cover = subject.get("pic").get("large")
        if cover and not cover.endswith('.webp'):
            cover = cover.rsplit('.', 1)[0] + '.webp'
        book["封面"] = cover
        if result.get("rating"):
            book["评分"] = rating.get(result.get("rating").get("value"))
        if result.get("tags"):
            book["标签"] = result.get("tags")
        item_key = _notion_item_key(_douban_link(book), book.get("书名"))
        notion_movive = notion_book_dict.get(item_key) if item_key else None
        if notion_movive is None:
            notion_movive = notion_book_dict.get(("title", str(book.get("书名") or "").strip()))
        if item_key and notion_movive:
            if (
                notion_movive.get("封面") is None
                or notion_movive.get("封面") != book.get("封面")
                or notion_movive.get("日期") != book.get("日期")
                or notion_movive.get("状态") != book.get("状态")
                or notion_movive.get("评分") != book.get("评分")
            ):
                print(f"更新{book.get('书名')}")
                properties = utils.get_properties(book, book_properties_type_dict)
                notion_helper.update_page(
                    page_id=notion_movive.get("page_id"),
                    properties=properties
                )
        else:
            print(f"插入{book.get('书名')}")
            press = []
            for i in subject.get("press"):
                press.extend(i.split(","))
            book["出版社"] = press
            if result.get("tags"):
                book["标签"] = result.get("tags")
            if subject.get("author"):
                book["作者"] = subject.get("author")[0:100]
            pubdate = subject.get("pubdate")
            if pubdate:
                book["出版年"] = pubdate[0] if isinstance(pubdate, list) else str(pubdate)
            first_year = get_first_publish_year(book["书名"], book["豆瓣链接"])
            if first_year:
                book["初版时间"] = first_year
            properties = utils.get_properties(book, book_properties_type_dict)
            parent = {
                "database_id": notion_helper.book_database_id,
                "type": "database_id",
            }
            children = []
            if result.get("comment"):
                children.extend([
                    {
                        "object": "block",
                        "type": "heading_2",
                        "heading_2": {
                            "rich_text": [{"type": "text", "text": {"content": "我的短评"}}]
                        }
                    },
                    {
                        "object": "block",
                        "type": "quote",
                        "quote": {
                            "rich_text": [{"type": "text", "text": {"content": result.get("comment")[:2000]}}]
                        }
                    }
                ])

            item_reviews = book_reviews_dict.get(str(book.get("豆瓣链接") or "").strip())
            if item_reviews:
                children.extend(_build_review_blocks(item_reviews))

            if subject.get("intro"):
                children.extend([
                    {
                        "object": "block",
                        "type": "heading_2",
                        "heading_2": {
                            "rich_text": [{"type": "text", "text": {"content": "内容简介"}}]
                        }
                    },
                    {
                        "object": "block",
                        "type": "paragraph",
                        "paragraph": {
                            "rich_text": [{"type": "text", "text": {"content": subject.get("intro")[:2000]}}]
                        }
                    }
                ])
            notion_helper.client.pages.create(
                parent=parent, properties=properties, icon=get_icon(cover), children=children
            )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("type")
    options = parser.parse_args()
    type = options.type
    notion_helper = NotionHelper(type)
    is_movie = True if type == "movie" else False
    douban_name = os.getenv("DOUBAN_NAME", None)
    if is_movie:
        insert_movie(douban_name, notion_helper)
    else:
        insert_book(douban_name, notion_helper)


if __name__ == "__main__":
    main()
