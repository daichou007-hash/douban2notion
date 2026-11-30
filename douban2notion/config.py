
RICH_TEXT = "rich_text"
URL = "url"
RELATION = "relation"
NUMBER = "number"
DATE = "date"
FILES = "files"
STATUS = "status"
TITLE = "title"
SELECT = "select"
MULTI_SELECT = "multi_select"

book_properties_type_dict = {
    "书名":TITLE,
    "短评":RICH_TEXT,
    "ISBN":RICH_TEXT,
    "出版年":RICH_TEXT,
    "初版时间":RICH_TEXT,
    "标签":MULTI_SELECT,
    "豆瓣链接":URL,
    "作者":MULTI_SELECT,
    "评分":SELECT,
    "封面":FILES,
    "分类":RELATION,
    "状态":STATUS,
    "日期":DATE,
    "简介":RICH_TEXT,
    "豆瓣":URL,
    "出版社":MULTI_SELECT,
}


TAG_ICON_URL = "https://www.notion.so/icons/tag_gray.svg"
USER_ICON_URL = "https://www.notion.so/icons/user-circle-filled_gray.svg"
BOOK_ICON_URL = "https://www.notion.so/icons/book_gray.svg"


movie_properties_type_dict = {
    "电影名":TITLE,
    "导演":MULTI_SELECT,
    "编剧":MULTI_SELECT,
    "主演":MULTI_SELECT,
    "制片国家/地区":MULTI_SELECT,
    "年份":RICH_TEXT,
    "标签":MULTI_SELECT,
    "类型":MULTI_SELECT,
    "评分":SELECT,
    "状态":SELECT,
    "日期":DATE,
    "豆瓣链接":URL,
}
