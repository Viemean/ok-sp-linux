"""活动共享的单笔领取预算检查；每个玩法仍自行核验页面和费用。"""


def claim_allowed(config, budget, cost):
    """只认本轮领取次数或「刷到空闲行程用完」，禁止旧开关、非整笔余额或超出次数的金额触发消费。"""
    if config.get('刷到空闲行程用完') is True:
        cap = (300 // cost) * cost
        return type(budget) is int and 0 < budget <= cap and budget % cost == 0
    count = config.get('领取次数', 0)
    return (type(count) is int and 1 <= count <= 10
            and type(budget) is int and 0 < budget <= count * cost and budget % cost == 0)
