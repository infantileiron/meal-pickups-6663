from app.domain.relocation import RECOMMEND_COMMANDS


PROFILE = {
    "title": "邻炉共享·面包余量预约到点",
    "summary": "社区 5 家面包房的志愿者按品类、距离和领取班次发布余量。停电闭店和临时志愿者缺岗会撤销窗口，接线员需即时迁移已预约的领取人。",
    "direction": "品类、地理与时段多路召回",
    "object": "面包房当班领取窗口",
    "outcome": "可达候选、预约编号与保留件数的换窗结果",
    "workflow": [
        "15:30 读取合作门店口径，确认日末面包按批次领用。",
        "16:00 以位置、面包类型和可到时段查询，查看三路召回来源。",
        "16:05 为家庭 HN-18 预约两份当天面包并返回窗口编号。",
        "16:15 收到西街站 18:00 前临时闭店通知，在线检索立即隐藏该窗口。",
        "16:18 在附近窗口有效空量内迁移已预约件数，原预约号码保留。",
        "16:30 志愿者把新窗口、地址与预约号一次发给领取人。",
    ],
}


def slot(identity, shop, category, x, y, start, end, capacity, reserved=()):
    return {"id": identity, "shop": shop, "category": category, "x_km": x, "y_km": y, "start": start,
            "end": end, "capacity": capacity, "bookings": list(reserved)}


RECORDS = [
    slot("MP-01", "west-oven", "bread", 0.3, .2, 1020, 1060, 5,
         [{"ticket": "HN-18", "quantity": 2}]),
    slot("MP-02", "loop-oven", "bread", 1.0, 0.5, 1030, 1075, 4),
    slot("MP-03", "north-oven", "pastry", .15, .1, 1025, 1080, 4),
    slot("MP-04", "east-oven", "bread", 2.8, .5, 1020, 1060, 5),
    slot("MP-05", "loop-oven", "wholegrain", .9, .5, 1070, 1110, 6),
]
POLICY = {"category_aliases": {"loaf": ["bread"], "bakery": ["bread", "pastry", "wholegrain"]},
          "recall_limit": 20, "blackouts": []}
OTHER_POLICY = {**POLICY, "blackouts": [{"shop": "west-oven", "start": 1015, "end": 1080, "reason": "停电"}]}
QUERY = {"text": "bread", "x_km": 0, "y_km": 0, "radius_km": 2, "start": 1020, "end": 1070,
         "quantity": 2, "minute": 960}
DEMOS = [
    (QUERY, "MP-01"),
    ({**QUERY, "text": "loaf", "quantity": 4}, "MP-02"),
    ({**QUERY, "text": "pastry"}, "MP-03"),
    ({**QUERY, "start": 1120, "end": 1150}, None),
]
COMMANDS = {
    "reserve_pickup": "在有效窗口中为预约号保留份数。",
    "blackout_shop": "新增闭店时间段，保护预约同时即时阻断检索和新预约。",
    "transfer_pickup": "从受影响窗口原子迁移已预约份数到相邻有效窗口。",
    "recommend_relocations": "停电后把全部受影响预约放在一起求批量替代窗口：整单换、品类份数与原距离时段限制照旧；先最多换窗、再总距离最短；只读不占余量。",
    "confirm_relocations": "接线员确认推荐方案后整批原子迁移；余量或闭店变化导致方案改变时返回冲突与新推荐，重试不重复迁移。",
    "batch_relocation": "批量换窗统一入口，payload.action 为 recommend 或 confirm。",
}
# Read-only recommendation commands are available to the viewer role; the
# confirm/apply commands still require editor (or publisher) permission.
VIEWER_COMMANDS = frozenset(RECOMMEND_COMMANDS) | {"recommend_relocations"}
