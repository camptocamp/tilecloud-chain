"""
Automatically generated file from a JSON schema.
"""


from typing import TypedDict


class AutomaticRetry(TypedDict, total=False):
    r"""
    Automatic retry.

    Configuration of the automatic retry of the meta tiles that failed with a transient error (timeout, connection error or transient HTTP status, 429 or server error)
    """

    attempts: int
    r"""
    Retry attempts.

    Number of times a meta tile that failed with a transient error is queued again before being reported in error (default: no automatic retry)
    """

    concurrent: int
    r"""
    Retry concurrent limit.

    Limit of concurrent request on the host for the automatically retried meta tiles (default: the concurrent limit)
    """



class DefaultAutomaticRetry(TypedDict, total=False):
    r"""
    Default automatic retry.

    Default configuration of the automatic retry of the meta tiles that failed with a transient error (timeout, connection error or transient HTTP status, 429 or server error)
    """

    attempts: int
    r"""
    Retry attempts.

    Number of times a meta tile that failed with a transient error is queued again before being reported in error (default: no automatic retry)
    """

    concurrent: int
    r"""
    Default retry concurrent limit.

    Default limit of concurrent request on the same host for the automatically retried meta tiles (default: the concurrent limit)
    """



class DefaultValues(TypedDict, total=False):
    r""" Default values. """

    concurrent: int
    r"""
    Default concurrent limit.

    Default limit of concurrent request on the same host (can be set with the `TILECLOUD_CHAIN__HOST_CONCURRENT` environment variable)
    """

    retry: "DefaultAutomaticRetry"
    r"""
    Default automatic retry.

    Default configuration of the automatic retry of the meta tiles that failed with a transient error (timeout, connection error or transient HTTP status, 429 or server error)
    """



class Host(TypedDict, total=False):
    r""" Host. """

    concurrent: int
    r"""
    Concurrent limit.

    Limit of concurrent request on the host
    """

    retry: "AutomaticRetry"
    r"""
    Automatic retry.

    Configuration of the automatic retry of the meta tiles that failed with a transient error (timeout, connection error or transient HTTP status, 429 or server error)
    """



class HostLimit(TypedDict, total=False):
    r"""
    TileCloud-chain host limit configuration.

    The configuration of the concurrent request limit on a host
    """

    default: "DefaultValues"
    r""" Default values. """

    hosts: dict[str, "Host"]
    r""" Hosts. """

