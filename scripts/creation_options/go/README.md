# Go (`go`)

Official user-owned Go toolchain ([install](install), [option.json](option.json)).

- **Egress exception:** The Go module proxy and checksum database fetch any module path from its origin on the client's behalf, so data in a module path can reach any origin. This is an [accepted channel](../../../docs/security.md#where-data-can-leave) for this opt-in module.
- **Update:** `go env -w GOTOOLCHAIN=go1.N.P+auto` (or a module's `toolchain` directive).
