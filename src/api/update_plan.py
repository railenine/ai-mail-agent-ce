"""The only schema transition supported by this generation of the panel and local helper.

Versions select the confirmation to display. The host independently verifies
the signed layout, running installation and actual database before any DDL.
"""
import re

OLD = "a6c881f20ed3"
NEW = "f4e3b2ca1100"


def expected(version):
    if not isinstance(version, str):
        return None
    if re.fullmatch(r"0\.(9|10)\.0", version):
        return OLD
    if re.fullmatch(r"0\.(11|12)\.(0|[1-9][0-9]*)(-rc\.[1-9][0-9]*)?", version):
        return NEW
    return None


def migration(current, target):
    before, after = expected(current), expected(target)
    if before and after and before != after:
        return dict(from_revision=before, to_revision=after,
                    direction="upgrade" if after == NEW else "downgrade")
    return None
