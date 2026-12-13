# Design decisions

This skill applies only to the owner's macOS fork. The launcher authenticates inside a long-lived process, so its exit cannot indicate when authentication completed. A separate `sudo -v` in the same visible terminal gives a direct exit status before starting the launcher without modifying the launcher. The launcher's own authentication remains authoritative and may prompt again under a different sudo policy or after expiration.

The callback sends an authentication result, not permission to control the desktop. A recipient must independently check its task and the actual HID client readiness: the client emits `READY` only after its pointing device is ready, and keyboard readiness has separate behavior. A running daemon or GUI alone cannot establish that state.

A private one-hour request and an atomic claim prevent accidental repeat sends, while explicit cancellation and a request identifier allow stale results to be rejected. The expiration is checked after authentication as well, so a delayed password entry beyond the earlier 43-second wait is supported, but an hour-old request is not. A failed or ambiguous delivery is not automatically retried: Orca's receipt governs safe recovery. The request directory remains available for inspection and may be removed by its owner once no longer needed.

Exact chat, terminal, and dispatch addresses use Orca's supported routing. A dispatch can reopen an eligible settled worker. No bot Home fallback is acceptable because it can wake the wrong conversation. A fresh shell terminal acts as sender; the requesting session validates the address before preparing the request. CLI routing or an unavailable shell sender can still refuse delivery, which is surfaced rather than hidden.
