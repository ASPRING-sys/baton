[Baton](../../README.md) · [简体中文](../zh-CN/multimodal.md)

# Media generation and verification

```bash
baton pool --modality all                            # show code + media providers
baton generate --modality image --out cabin.png "a cozy cabin at dusk"
baton verify-asset cabin.png                         # check the real file is valid
```

Each attempt writes to a temporary file. Baton checks its format and modality before replacing the destination. Offline placeholders require an explicit `--provider mock`. Built-in image generation respects `--disable-antigravity` and shares the agy cooldown.

## Providers

- **One pool, four modalities:** code is the default; `baton pool --modality all` also lists image, video and audio providers.
- **Generate and check:** `baton generate --modality <image|video|audio> --out <path> "<prompt>"` creates an asset, and `baton verify-asset <file>` checks its real format, size and dimensions (PNG / JPEG / GIF / WebP / MP4 / WebM / WAV / MP3 / SVG) before anything downstream relies on it.
- **Bring your own providers:** declare them under `profiles` in `~/.baton/config.yaml` — HTTP endpoints (`http_openai_image`, `http_generic`), local CLIs (`cli`), or built-in `agy` image generation (`agy_image`, Nano-Banana). Older configs without `profiles` keep working unchanged.

The `agy` image adapter uses the signed-in CLI. For a custom provider, add a separate entry to the [registry](registry.md) and choose `image`, `video` or `audio` as its `modality`. Inspect `baton generate --help` for output options.
