"""Built-in Bilibili archive category catalog used before any network refresh.

The live ``archive/pre`` catalog is authoritative; this offline tree only exists
so the submission form can always present partition names instead of raw TIDs.
"""

from __future__ import annotations

from .categories import ArchiveCategory


def _node(tid: int, name: str, children: tuple[ArchiveCategory, ...] = ()) -> ArchiveCategory:
    return ArchiveCategory(tid=tid, name=name, children=children)


DEFAULT_ARCHIVE_CATEGORIES: tuple[ArchiveCategory, ...] = (
    _node(1, "动画", (
        _node(24, "MAD·AMV"),
        _node(25, "MMD·3D"),
        _node(47, "短片·手书·配音"),
        _node(210, "手办·模玩"),
        _node(86, "特摄"),
        _node(253, "动漫杂谈"),
        _node(27, "综合"),
    )),
    _node(13, "番剧", (
        _node(51, "资讯"),
        _node(152, "官方延伸"),
        _node(32, "完结动画"),
        _node(33, "连载动画"),
    )),
    _node(167, "国创", (
        _node(153, "国产动画"),
        _node(168, "国产原创相关"),
        _node(169, "布袋戏"),
        _node(195, "动态漫·广播剧"),
        _node(170, "资讯"),
    )),
    _node(3, "音乐", (
        _node(28, "原创音乐"),
        _node(31, "翻唱"),
        _node(30, "VOCALOID·UTAU"),
        _node(59, "演奏"),
        _node(193, "MV"),
        _node(29, "音乐现场"),
        _node(130, "音乐综合"),
        _node(243, "乐评盘点"),
        _node(244, "音乐教学"),
    )),
    _node(129, "舞蹈", (
        _node(20, "宅舞"),
        _node(198, "街舞"),
        _node(199, "明星舞蹈"),
        _node(200, "国风舞蹈"),
        _node(154, "舞蹈综合"),
        _node(156, "舞蹈教程"),
    )),
    _node(4, "游戏", (
        _node(17, "单机游戏"),
        _node(171, "电子竞技"),
        _node(172, "手机游戏"),
        _node(65, "网络游戏"),
        _node(173, "桌游棋牌"),
        _node(121, "GMV"),
        _node(136, "音游"),
        _node(19, "Mugen"),
    )),
    _node(36, "知识", (
        _node(201, "科学科普"),
        _node(124, "社科·法律·心理"),
        _node(228, "人文历史"),
        _node(207, "财经商业"),
        _node(208, "校园学习"),
        _node(209, "职业职场"),
        _node(229, "设计·创意"),
        _node(122, "野生技能协会"),
    )),
    _node(188, "科技", (
        _node(95, "数码"),
        _node(230, "软件应用"),
        _node(231, "计算机技术"),
        _node(232, "科工机械"),
        _node(233, "极客DIY"),
    )),
    _node(234, "运动", (
        _node(235, "篮球"),
        _node(249, "足球"),
        _node(164, "健身"),
        _node(236, "竞技体育"),
        _node(237, "运动文化"),
        _node(238, "运动综合"),
    )),
    _node(223, "汽车", (
        _node(245, "赛车"),
        _node(246, "改装玩车"),
        _node(247, "新能源车"),
        _node(248, "房车"),
        _node(240, "摩托车"),
        _node(227, "购车攻略"),
        _node(176, "汽车生活"),
    )),
    _node(160, "生活", (
        _node(138, "搞笑"),
        _node(250, "出行"),
        _node(251, "三农"),
        _node(239, "家居房产"),
        _node(161, "手工"),
        _node(162, "绘画"),
        _node(21, "日常"),
    )),
    _node(211, "美食", (
        _node(76, "美食制作"),
        _node(212, "美食侦探"),
        _node(213, "美食测评"),
        _node(214, "田园美食"),
        _node(215, "美食记录"),
    )),
    _node(217, "动物圈", (
        _node(218, "喵星人"),
        _node(219, "汪星人"),
        _node(222, "小宠异宠"),
        _node(221, "野生动物"),
        _node(220, "爬宠"),
        _node(75, "动物综合"),
    )),
    _node(119, "鬼畜", (
        _node(22, "鬼畜调教"),
        _node(26, "音MAD"),
        _node(126, "人力VOCALOID"),
        _node(216, "鬼畜剧场"),
        _node(127, "教程演示"),
    )),
    _node(155, "时尚", (
        _node(157, "美妆护肤"),
        _node(252, "仿妆cos"),
        _node(158, "穿搭"),
    )),
    _node(202, "资讯", (
        _node(203, "热点"),
        _node(204, "环球"),
        _node(205, "社会"),
        _node(206, "综合"),
    )),
    _node(5, "娱乐", (
        _node(71, "综艺"),
        _node(241, "娱乐杂谈"),
        _node(242, "粉丝创作"),
        _node(137, "明星综合"),
    )),
    _node(181, "影视", (
        _node(182, "影视杂谈"),
        _node(183, "影视剪辑"),
        _node(85, "短片"),
        _node(184, "预告·资讯"),
    )),
    _node(177, "纪录片", (
        _node(37, "人文·历史"),
        _node(178, "科学·探索·自然"),
        _node(179, "军事"),
        _node(180, "社会·美食·旅行"),
    )),
    _node(23, "电影", (
        _node(147, "华语电影"),
        _node(145, "欧美电影"),
        _node(146, "日本电影"),
        _node(83, "其他国家"),
    )),
    _node(11, "电视剧", (
        _node(185, "国产剧"),
        _node(187, "海外剧"),
    )),
)


def category_display_name(tid: int) -> str:
    """Return ``一级 / 二级`` for a known TID, or a neutral label for others."""
    for parent in DEFAULT_ARCHIVE_CATEGORIES:
        if parent.tid == tid and not parent.children:
            return parent.name
        for child in parent.children:
            if child.tid == tid:
                return f"{parent.name} / {child.name}"
    return f"未收录分区（TID {tid}）"


__all__ = ["DEFAULT_ARCHIVE_CATEGORIES", "category_display_name"]
