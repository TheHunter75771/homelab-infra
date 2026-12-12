"""Tests for role family_map."""
import re
import unicodedata

USER_RE = re.compile(r"[a-z][a-z0-9]{0,31}")


def family_map_user(name):
    """A Recorder user name the role accepts: a lower-case letter, then letters or digits, at most 32."""
    return isinstance(name, str) and bool(USER_RE.fullmatch(name))


def _clean_text(s, limit):
    """Same rule as files/family_map_alerts.py clean_text (tests/test_alerts.py checks they agree)."""
    out = "".join(" " if c.isspace() else c for c in s
                  if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") or c in "\t\n\r")
    return " ".join(out.split())[:limit].strip()


def family_map_alert_name(name):
    """A name for an alert: 1-24 characters that the daemon's cleaning leaves unchanged (no controls, format
    characters, line breaks, double spaces or spaces at the ends)."""
    return isinstance(name, str) and 1 <= len(name) <= 24 and _clean_text(name, 24) == name


class TestModule:
    def tests(self):
        return {"family_map_user": family_map_user, "family_map_alert_name": family_map_alert_name}
