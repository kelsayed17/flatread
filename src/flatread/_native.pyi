# flatread's native core (rust/): the kernels a read spends its time in.
from typing import Any

# A body csv refuses: args are the message, the row (from 1) and whether it was cut inside a quoted cell.
class SplitError(ValueError): ...

# One Arrow record batch, read once through the PyCapsule interface (pl.DataFrame(stream)).
class Stream:
    def __arrow_c_stream__(self, requested_schema: object | None = None) -> Any: ...  # noqa: ANN401 (a capsule)

def split_csv(body: bytes, separator: str, quote: str | None, strict: bool) -> Stream: ...
