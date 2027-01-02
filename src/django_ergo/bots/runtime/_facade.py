"""Late access to the public runtime facade."""

import sys


def facade():
    return sys.modules["django_ergo.bots.runtime"]
