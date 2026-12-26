"""迷你仓库的验收测试：add 必须做加法。"""

from calc import add, mul


def test_add():
    assert add(2, 3) == 5


def test_mul():
    assert mul(2, 3) == 6
