"""Smoke test run against an installed wheel: its native core splits and types a CSV, and refuses a bad body."""

import msgspec

import flatread.next as fr
from flatread.errors import ReadError


class Row(msgspec.Struct):
    """A row of the smoke body."""

    name: str
    count: int
    share: float


reader = fr.Reader(Row, fr.Csv())
body = b'name,count,share\n"a, quoted",1,0.5\nb,2,1.25\n'
assert reader.rows(body) == [Row("a, quoted", 1, 0.5), Row("b", 2, 1.25)]
assert reader.frame(body).height == 2

try:
    reader.frame(b"name,count,share\nc,two,1\n")
except ReadError:
    pass
else:
    msg = "a cell its field does not read did not raise"
    raise AssertionError(msg)
print("smoke ok")
