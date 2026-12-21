# Vendored browser files

| File | What | Version | Licence | Source |
|------|------|---------|---------|--------|
| `hls-1.7.5.light.min.js` | hls.js, light build (HLS playback through Media Source Extensions) | 1.7.5 | Apache-2.0 (`hls.js-LICENSE.txt`) | npm `hls.js@1.7.5`, `dist/hls.light.min.js`; tarball checked against the registry's sha512 integrity |

sha256 `f7e2119b620b9e46b765e9fb85c4ef8a6295b07cf29b87907425103d76518a7f`. Served by the console at
`static/<file>` with a long cache lifetime, so a new version gets a new file name. The console page loads it
only when a clip plays in a browser without native HLS (Safari and iOS play HLS themselves).
