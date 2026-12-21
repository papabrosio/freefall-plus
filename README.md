# Freefall+ — the Linux desktop agent

![Freefall+ logo](assets-logo/freefall-plus-512.png)

**Freefall+** is a Linux-native alternative to OpenAI Skydive: it sees your
screen, plans in plain language, and — only with your consent — clicks and
types for you on KDE Wayland. Built for Kubuntu, free models first.

## Why the **+**?

The orange **+** means Plus: everything stock Freefall does, plus what Linux
users were missing —

- **KDE Wayland desktop control** via xdg-desktop-portal (ScreenCast +
  RemoteDesktop consent), AT-SPI awareness, dry-run / guide / drive modes
- **Free brains built in** — Kilo, OpenRouter, NVIDIA, Google AI Studio and
  local Ollama presets with live model selectors, ↻ refresh, free models
  first and labeled Free · vision · tools
- **Safety you can see** — in-app Drive consent, KDE's own dialog second,
  Approve/Reject on risky actions, Esc stops everything, no orphan brains
- **Wallet never required** — your key lives in memory only, never on disk
- **One .deb** — install, open from the app menu, paste key, connected

## Install (Kubuntu 26.04 / Ubuntu, x86_64)

```bash
sudo apt install ./freefall-plus-0.4.0-amd64.deb
```

Then launch **Freefall+** from the app menu, pick Kilo, paste your
`kilo_pat_` key, tap **validate**, then **start brain**. Try a dry-run task:
`open the Downloads folder` — you get a plan, nothing moves. Switch to
**drive** when you want it to act; it asks your consent first.

## Privacy

Prompts and screenshots go only to the provider you pick. NVIDIA and Google
free tiers may log prompts — no private data. Ollama stays on your computer.
Your API key is kept in memory and passed only to the local brain process.

## Limits (honest)

- Release candidate until live-tested on real KDE Wayland hardware
- Wayland cannot report global mouse takeover; Esc/Stop + approvals cover it
- Voice is text-first; push-to-talk depends on a configured speech model
- Single monitor

## Credit & license

Freefall+ builds on [Freefall](https://github.com/walidboulanouar/freefall)
(MIT) — brain, providers and safety gate reused with thanks; the Linux GUI,
portal dispatch, provider presets and packaging are new. MIT licensed; see
[LICENSE](LICENSE).
