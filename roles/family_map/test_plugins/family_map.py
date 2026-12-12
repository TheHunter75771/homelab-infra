"""Tests for role family_map."""
import re

USER_RE = re.compile(r"[a-z][a-z0-9]{0,31}")


def family_map_user(name):
    """A Recorder user name the role accepts: a lower-case letter, then letters or digits, at most 32."""
    return isinstance(name, str) and bool(USER_RE.fullmatch(name))


class TestModule:
    def tests(self):
        return {"family_map_user": family_map_user}
