"""PEP 517 backend: bundle the SPA before Poetry determines distribution contents."""

from poetry.core.masonry import api
from poetry.core.masonry.api import (  # noqa: F401 - PEP 517/660 hooks
    build_editable,
    get_requires_for_build_editable,
    get_requires_for_build_sdist,
    get_requires_for_build_wheel,
    prepare_metadata_for_build_editable,
    prepare_metadata_for_build_wheel,
)

from build_frontend import build


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    build()
    return api.build_wheel(wheel_directory, config_settings, metadata_directory)


def build_sdist(sdist_directory, config_settings=None):
    build()
    return api.build_sdist(sdist_directory, config_settings)
