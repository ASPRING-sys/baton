[Baton](../../README.zh-CN.md) · [English](../en/multimodal.md)

# 生成与校验媒体文件

```bash
baton pool --modality all                            # 查看代码 + 多媒体供应商
baton generate --modality image --out cabin.png "黄昏时分的小木屋"
baton verify-asset cabin.png                         # 校验生成文件真的可用
```

每次生成先写入临时文件，格式和模态校验通过后才替换目标文件。离线占位素材需显式指定 `--provider mock`。内置图片生成遵守 `--disable-antigravity` 开关，并与 agy 共用额度冷却状态。

## 供应商

- **一个池子，四种模态：** 默认是代码；`baton pool --modality all` 会把图片、视频、音频供应商也一并列出。
- **生成 + 校验：** `baton generate --modality <image|video|audio> --out <path> "<提示词>"` 生成素材，`baton verify-asset <文件>` 检查真实的格式、大小和尺寸（PNG / JPEG / GIF / WebP / MP4 / WebM / WAV / MP3 / SVG），确认没问题再往下游用。
- **自带或自接供应商：** 在 `~/.baton/config.yaml` 的 `profiles` 里声明——支持 HTTP 接口（`http_openai_image`、`http_generic`）、本地 CLI（`cli`）以及内置的 `agy` 图像生成（`agy_image`，Nano-Banana）。旧配置里没有 `profiles` 也完全兼容。

内置 `agy` 图像适配器使用已登录的 CLI。接入自定义服务时，请在[注册表](registry.md)里添加独立条目，将 `modality` 设为 `image`、`video` 或 `audio`。输出参数见 `baton generate --help`。
