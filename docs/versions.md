# Versions

What a package contains, and what each piece is pinned at. Every one of these
is fixed at build time: a release is a fixed set of these versions, not
whatever was current when it was built.

| Component | Pinned at |
|---|---|
| Stock FlashForge base | `1.9.7-1.2.9-20260810`, fetched from [ghzserg/FF](https://github.com/ghzserg/FF) at build time |
| [Klipper](https://github.com/Klipper4FlashForge/klipper/tree/creator5) | [`33c8184a`](https://github.com/Klipper4FlashForge/klipper/commit/33c8184a229134f1d40c067d61d22b451854731e) on branch `creator5`, with the `ff_*` toolchanger extras |
| [AFC](https://github.com/AFCProject/AFC-Klipper-Add-On) | [`8ba0f7bf`](https://github.com/AFCProject/AFC-Klipper-Add-On/commit/8ba0f7bf667d79079c6c5490d4fd05342e74b1a8) |
| [Mainsail](https://github.com/mainsail-crew/mainsail) | [`v2.19.0`](https://github.com/mainsail-crew/mainsail/releases/tag/v2.19.0) |
| [Fluidd](https://github.com/fluidd-core/fluidd) | [`v1.37.5`](https://github.com/fluidd-core/fluidd/releases/tag/v1.37.5) |
| [Moonraker](https://github.com/Arksine/moonraker) | [`v0.11.0`](https://github.com/Arksine/moonraker/releases/tag/v0.11.0) |
| [HelixScreen](https://github.com/Klipper4FlashForge/helixscreen) | [`v1.2.0-beta.2-creator5.1`](https://github.com/Klipper4FlashForge/helixscreen/releases/tag/v1.2.0-beta.2-creator5.1) |

How the pieces fit together on the printer — which of them is a service, what
starts what, and what stays stock — is [How it works](how-it-works.md).
