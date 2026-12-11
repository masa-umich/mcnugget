import os

import synnax as sy


def connect(prefix):
    secure = os.getenv(f"{prefix}_SECURE", "true").lower()
    if secure not in ("true", "false"):
        raise ValueError(f"{prefix}_SECURE must be true or false")
    return sy.Synnax(
        host=os.environ[f"{prefix}_HOST"],
        port=int(os.getenv(f"{prefix}_PORT", "9090")),
        username=os.environ[f"{prefix}_USERNAME"],
        password=os.environ[f"{prefix}_PASSWORD"],
        secure=secure == "true",
    )
