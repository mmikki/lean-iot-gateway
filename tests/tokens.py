"""Makes tokens for the tests: python tests/tokens.py DIRECTORY. `everything` has all rights but `node`, which goes alone."""

import hashlib
import secrets
import sys
from pathlib import Path

RIGHTS = ["observe", "read", "register", "configure", "command", "firmware", "maintain", "restrict", "release", "audit"]


def line(name, token, *rights):
    return f"{name} {hashlib.sha256(token.encode()).hexdigest()} {','.join(rights)}\n"


def make(home: Path) -> dict[str, str]:
    """A caller for each right, by its name. The gateway's two files are home/tokens and home/node."""
    tokens = {name: secrets.token_urlsafe(32) for name in [*RIGHTS, "node", "everything"]}
    lines = [line(name, token, *(RIGHTS if name == "everything" else [name])) for name, token in tokens.items()]
    (home / "tokens").write_text("# name, hash, rights\n\n" + "".join(lines))
    for name in ("node", "firmware", "observe", "configure", "everything"):
        (home / name).write_text(tokens[name] + "\n")
    return tokens


if __name__ == "__main__":
    Path(sys.argv[1]).mkdir(exist_ok=True)
    make(Path(sys.argv[1]))
