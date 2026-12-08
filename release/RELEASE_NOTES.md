cvkit-detect watches your IP cameras and reports people, vehicles and animals as events on a local NATS
JetStream server. Download the file for your machine, run it, and it finds your cameras, asks for their
login and starts. Each one also has `demo` mode, which runs a sample video so you can see detections
first.

| Machine | Download | Start |
|---|---|---|
| Mac, Apple silicon (macOS 15+) | `cvkit-detect-<version>-macos-arm64.tar.gz` | `tar xzf …` then `./cvkit` |
| Windows 10/11 x64 | `cvkit-detect-<version>-windows-x64.zip` | Extract All, double-click `cvkit.cmd` |
| Linux x86-64 / arm64, Docker | `cvkit-detect-<version>-docker-<arch>.tar.gz` + `compose.yaml` | `docker load -i …`, `docker compose run --rm cvkit setup`, `docker compose up -d` |
| Raspberry Pi 5 + Hailo AI HAT | `cvkit-detect_<version>_arm64.deb` | `sudo apt install ./…deb`, `sudo cvkit setup` |

Check downloads against `SHA256SUMS`. The macOS and Windows builds aren't signed yet: see
[INSTALL.md](https://github.com/cvkitio/edge/blob/main/components/detect/INSTALL.md) for how to open them,
and for every option.

Licences: cvkit-detect is MIT. Bundled third-party software is listed in `THIRD_PARTY_NOTICES.md`
inside each download; none of it is GPL.
