from __future__ import annotations

import unicodedata
from typing import Final


UNASSIGNED_LOCATION: Final[str] = "未設定"
HEADQUARTERS_AREA: Final[str] = "本社"
HEADQUARTERS_AREAS: Final[tuple[str, str]] = (HEADQUARTERS_AREA, "東京")


# Reporting regions from the operations workbook's branch jurisdiction sheet.
CANONICAL_AREAS: Final[tuple[str, ...]] = (
    "北海道東北",
    "関東A",
    "関東B",
    "首都圏A",
    "首都圏B",
    "東海北陸",
    "関西",
    "中四国",
    "九州",
    *HEADQUARTERS_AREAS,
    UNASSIGNED_LOCATION,
)
HEADQUARTERS_WORKPLACE: Final[str] = "虎ノ門"
HEADQUARTERS_AREA_KEY: Final[str] = "本社・虎ノ門"

# Branches in the 20261117 operations workbook. A branch is a workplace, not
# a prefecture: e.g. different branches handle parts of Tokyo and Shimane.
BRANCH_AREAS: Final[dict[str, str]] = {
    branch: area for area, branches in (
        ("北海道東北", ("札幌", "東北")),
        ("関東A", ("新潟", "宇都宮", "埼玉")),
        ("関東B", ("東関東",)),
        ("首都圏A", ("東京", "多摩", "松本")),
        ("首都圏B", ("横浜",)),
        ("東海北陸", ("静岡", "名古屋", "金沢")),
        ("関西", ("京都", "大阪", "神戸")),
        ("中四国", ("四国", "岡山", "広島")),
        ("九州", ("福岡", "沖縄")),
    ) for branch in branches
}


def branch_key(value: object) -> str:
    office = "".join(unicodedata.normalize("NFKC", str(value or "")).split())
    branch = office.removesuffix("支店")
    return branch if branch in BRANCH_AREAS else office


def display_workplace(value: object) -> str:
    office = branch_key(value)
    return office if office in BRANCH_AREAS else str(value or "").strip()
