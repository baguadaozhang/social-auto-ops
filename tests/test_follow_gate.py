"""关注闸门单元测试：同行/地区/中文名过滤，以及 commented_before 的豁免。

不连浏览器，只喂 info 字典，验证 _quality_pass 的判定。
跑法： .venv\\Scripts\\python.exe data\\_test_gate.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.tasks.follower import Follower  # noqa: E402


class FakeConfig:
    def __init__(self, **over):
        self.data = {
            "follow.allow_company": True,
            "follow.exclude_peers": True,
            "follow.exclude_cn": True,
        }
        self.data.update(over)

    def get(self, path: str, default=None):
        return self.data.get(path, default)


class FakeDB:
    def __init__(self, lead_urls=()):
        self.lead_urls = set(lead_urls)

    def has_lead_url(self, url: str) -> bool:
        return url in self.lead_urls


def make(**over) -> Follower:
    return Follower(None, None, None, FakeDB(over.pop("lead_urls", ())), FakeConfig(**over))


CASES = [
    (
        "中国工厂（职位带 OEM）",
        {"ok": True, "kind": "person", "target": "Kristen", "url": "u1", "degree": 3,
         "card_text": "Manager | 20 Years+ OEM/ODM Partner for Toilets | Helping Bathroom Buyers"},
        "Why do hotel bathrooms cost more than they should?",
        False, "peer_identity",
    ),
    (
        "中国工厂（地区在卡片里）",
        {"ok": True, "kind": "person", "target": "Amy", "url": "u2", "degree": 3,
         "card_text": "Sanitary ware sales | 广东省 佛山市 | 10 年"},
        "New shower series for the EU market",
        False, "cn_region",
    ),
    (
        "中文名兜底（卡片无地区无身份词）",
        {"ok": True, "kind": "person", "target": "朱薇", "url": "u3", "degree": 3,
         "card_text": "Sanitary Ware Trading Manager"},
        "新品上市：智能马桶",
        False, "cn_name",
    ),
    (
        "海外买家（沙特酒店用品，帖子命中行业词）",
        {"ok": True, "kind": "person", "target": "Feroz Ahmed", "url": "u4", "degree": 3,
         "card_text": "Founder & Owner of Quick Hospitality Trading Company | 15+ Years in Hospitality"},
        "Hotel bathroom refits are getting more expensive every year",
        True, "industry_match",
    ),
    (
        "海外买家（二度人脉，帖子与行业无关也要放行）",
        {"ok": True, "kind": "person", "target": "Rajesh Kagathara", "url": "u7", "degree": 2,
         "card_text": "Managing Director at RESA Sanitaryware"},
        "Hiring is the real constraint in our area",
        True, "2nd_degree",
    ),
    (
        "评论过的人即使是对手也要放行",
        {"ok": True, "kind": "person", "target": "Livia Huang", "url": "u5", "degree": 3,
         "card_text": "YOUNGS SANITARY WARE GROUP OEM bathroom supplier"},
        "Any post",
        True, "commented_before",
    ),
    (
        "开关关掉后不再过滤",
        {"ok": True, "kind": "person", "target": "Kristen", "url": "u6", "degree": 3,
         "card_text": "OEM/ODM Partner for Toilets"},
        "New sanitary ware collection",
        True, "industry_match",
    ),
]


def main() -> int:
    failed = 0
    for idx, (label, info, post_text, want_ok, want_why) in enumerate(CASES, 1):
        over = {}
        if label.startswith("开关关掉"):
            over = {"follow.exclude_peers": False, "follow.exclude_cn": False}
        lead_urls = ["u5"] if info["url"] == "u5" else []
        f = make(lead_urls=lead_urls, **over)
        ok, why = f._quality_pass(info, post_text)
        mark = "OK  " if (ok == want_ok and why == want_why) else "FAIL"
        if mark == "FAIL":
            failed += 1
        print(f"[{mark}] {idx}. {label}: got ({ok}, {why}) want ({want_ok}, {want_why})")
    print(f"\n{len(CASES) - failed}/{len(CASES)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
