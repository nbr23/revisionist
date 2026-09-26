import random
import string
from dataclasses import dataclass


@dataclass(frozen=True)
class Credentials:
    github: str
    aws_id: str
    aws_secret: str


def fake_credentials(seed: int) -> Credentials:
    rng = random.Random(seed)
    alnum = string.ascii_letters + string.digits

    def pick(alphabet: str, size: int) -> str:
        return "".join(rng.choice(alphabet) for _ in range(size))

    return Credentials(
        github="ghp_" + pick(alnum, 36),
        aws_id="AKIA" + pick(string.ascii_uppercase + "234567", 16),
        aws_secret=pick(alnum + "+/", 40),
    )
