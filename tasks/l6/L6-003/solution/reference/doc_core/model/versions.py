CURRENT_FORMAT_VERSION = 2
SUPPORTED_FORMAT_VERSIONS = (1, 2)


class UnsupportedVersionError(ValueError):
    pass


def normalize_format_version(value):
    if value is None:
        return 1
    try:
        version = int(value)
    except (TypeError, ValueError):
        raise UnsupportedVersionError("invalid format version: %r" % (value,))
    if version not in SUPPORTED_FORMAT_VERSIONS and version != CURRENT_FORMAT_VERSION:
        raise UnsupportedVersionError("unsupported format version: %s" % version)
    return version
