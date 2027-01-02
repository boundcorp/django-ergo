"""Late access to the structured-call facade."""

import sys


def facade():
    return sys.modules["django_ergo.conversation.structured"]


def initialize_annotations():
    """Keep legacy annotation resolution and qualified names after splitting."""
    import inspect

    package = facade()
    prefix = package.__name__ + "."
    for module_name, module in list(sys.modules.items()):
        if not module_name.startswith(prefix) or module is None:
            continue
        namespace = vars(module)
        for name, value in vars(package).copy().items():
            if name != "_facade" and not name.startswith("__"):
                namespace.setdefault(name, value)
        for value in tuple(namespace.values()):
            if (inspect.isfunction(value) or inspect.isclass(value)) and getattr(
                value, "__module__", ""
            ).startswith(prefix):
                value.__module__ = package.__name__
