# TileCloud-chain host limit configuration

*The configuration of the concurrent request limit on a host*

## Properties

- <a id="properties/default"></a>**`default`** *(object)*
  - <a id="properties/default/properties/concurrent"></a>**`concurrent`** *(integer)*: Default limit of concurrent request on the same host (can be set with the `TILECLOUD_CHAIN__HOST_CONCURRENT` environment variable).
  - <a id="properties/default/properties/retry"></a>**`retry`** *(object)*: Default configuration of the automatic retry of the meta tiles that failed with a transient error (timeout, connection error or transient HTTP status, 429 or server error).
    - <a id="properties/default/properties/retry/properties/attempts"></a>**`attempts`** *(integer)*: Number of times a meta tile that failed with a transient error is queued again before being reported in error (default: no automatic retry).
    - <a id="properties/default/properties/retry/properties/concurrent"></a>**`concurrent`** *(integer)*: Default limit of concurrent request on the same host for the automatically retried meta tiles (default: the concurrent limit).
- <a id="properties/hosts"></a>**`hosts`** *(object)*: Can contain additional properties.
  - <a id="properties/hosts/additionalProperties"></a>**Additional properties** *(object)*
    - <a id="properties/hosts/additionalProperties/properties/concurrent"></a>**`concurrent`** *(integer)*: Limit of concurrent request on the host.
    - <a id="properties/hosts/additionalProperties/properties/retry"></a>**`retry`** *(object)*: Configuration of the automatic retry of the meta tiles that failed with a transient error (timeout, connection error or transient HTTP status, 429 or server error).
      - <a id="properties/hosts/additionalProperties/properties/retry/properties/attempts"></a>**`attempts`** *(integer)*: Number of times a meta tile that failed with a transient error is queued again before being reported in error (default: no automatic retry).
      - <a id="properties/hosts/additionalProperties/properties/retry/properties/concurrent"></a>**`concurrent`** *(integer)*: Limit of concurrent request on the host for the automatically retried meta tiles (default: the concurrent limit).
## Definitions

