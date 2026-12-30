"""Backward-compatible alias for the EPUB parser module."""

import sys

from django_ergo.epub import parser

sys.modules[__name__] = parser
