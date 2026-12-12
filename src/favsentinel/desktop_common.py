"""桌面端共享的常量与文案。"""

from enum import IntEnum


class Page(IntEnum):
    VIDEOS = 0
    FOLDERS = 1
    CHANGES = 2
    BACKUP = 3
    SETTINGS = 4


APP_TITLE = "收藏夹守望"
PAGE_TITLES = {
    Page.VIDEOS: "全部视频", Page.FOLDERS: "管理收藏夹",
    Page.CHANGES: "最近变化", Page.BACKUP: "备份任务", Page.SETTINGS: "设置",
}
BACKUP_LABELS = {
    "backed_up": "已备份", "offline": "无法访问",
    "none": "未备份", "verify": "待核对", "incomplete": "不完整",
}
VIDEO_PAGE_SIZE = 48
