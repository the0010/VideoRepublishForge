# 第三方许可证与声明汇总

这里集中索引仓库中随源码分发的第三方内容及代码里声明的可选下载组件许可证。VideoRepublishForge 项目整体按 GNU General Public License v3.0（仅第 3 版，SPDX：`GPL-3.0-only`）发布，全文见根目录 [LICENSE](../LICENSE)；下列第三方内容保留各自的版权与许可声明。

## 随源码分发的第三方内容

| 内容 | 仓库位置 | 声明 | 本目录文件 |
| --- | --- | --- | --- |
| biliup 投稿代码移植 | media_sink/bili/、media_sink/cover_builder.py | MIT；Copyright (c) 2019 ForgQi | [biliup-MIT.txt](biliup-MIT.txt) |
| FluentYTDL 部分实现的改写 | media_source/auth/、media_source/format_selector.py、media_source/download_service.py | GPL-3.0；上游维护者 SakuraForgot | [FluentYTDL-notice.md](FluentYTDL-notice.md)；全文见 [LICENSE](../LICENSE) |
| Subtitle Edit 检查规则的复刻 | core/subtitle_checks/checker.py、core/subtitle_checks/subtitle_edit_tokenizer.py | MIT；Copyright (c) 2026 Nikolaj Olsson | [subtitleedit-MIT.txt](subtitleedit-MIT.txt) |
| Hunspell en_US 词典 | resources/hunspell/en_US.aff、resources/hunspell/en_US.dic | 词典头声明 latest LGPL；.aff 内嵌 PHONEtic 规则另有 LGPL 2.1 声明 | [hunspell-en_US-notice.txt](hunspell-en_US-notice.txt)、[LGPL-3.0.txt](LGPL-3.0.txt)、[LGPL-2.1.txt](LGPL-2.1.txt)；资源旁的原始说明仍保留在 resources/hunspell/README_en_US.txt |

biliup-MIT.txt 与 subtitleedit-MIT.txt 收录各自的 MIT 全文。hunspell-en_US-notice.txt 汇总了词典来源、版本、贡献者，以及 .aff 文件中分别出现的许可声明；对应声明仍以随附的 .aff 和上游项目说明为准。

## 只参考了设计的项目

[VideoCaptioner](https://github.com/WEIFENG2333/VideoCaptioner)（GPL-3.0）：gui/subtitle_table.py 的字幕预览表参考了它的四列布局、行号表头和 50 像素默认行高。2026-12-25 比对了两边的代码行、类名、常量、提示词和函数结构，未发现复制的代码；比对不能完全排除遗漏。

[bilibili-subtile-uploader](https://github.com/FXTD-ODYSSEY/bilibili-subtile-uploader)（MIT，Copyright (c) 2020 智伤帝）：media_sink/bili/subtitles.py 的 CC 字幕接口参数写法参考了它，来源说明在该文件开头。

## 主要 Python 依赖

由用户通过 pip 自行安装，不随源码分发。许可证取自各包元数据。

| 依赖 | 许可证 |
| --- | --- |
| PyQt5 | GPL-3.0 |
| PyQt-Fluent-Widgets | GPL-3.0（上游 README 另注明商业用途需向其购买商业许可） |
| requests | Apache-2.0 |
| aiohttp | Apache-2.0 AND MIT |
| rookiepy | MIT |
| spylls | MPL-2.0（以随包 LICENSE 与上游 README 为准；PyPI 分类标签写的是 MIT） |
| darkdetect | BSD-3-Clause |
| chardet | 0BSD |

## 可选下载组件的许可证元数据

下列名称和链接来自 subforge_app/components/providers.py 与组件清单。它们是组件下载信息，不代表这些程序文件已随源码仓库分发。对应组件的完整许可文本应以实际下载版本所附文件及其上游为准。

| 组件 | 代码中声明的许可证 | 上游许可证链接 |
| --- | --- | --- |
| yt-dlp | The Unlicense | <https://github.com/yt-dlp/yt-dlp/blob/master/LICENSE> |
| BtbN FFmpeg Builds | GNU General Public License v3.0（指 FFmpeg 二进制；构建脚本仓库本身是 MIT） | 以下载包内附的许可证文件为准；<https://github.com/BtbN/FFmpeg-Builds> |
| Deno | MIT License | <https://github.com/denoland/deno/blob/main/LICENSE.md> |
| bgutil-ytdlp-pot-provider-rs | GNU General Public License v3.0 | <https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/blob/master/LICENSE> |
| whisper.cpp（CPU/CUDA） | MIT License | <https://github.com/ggml-org/whisper.cpp/blob/master/LICENSE> |
| LibreOffice dictionaries 下载源 | See upstream dictionary license | [LibreOffice dictionaries](https://github.com/LibreOffice/dictionaries)（按下载版本定位目录） |

## 仓库内的项目自有内容

新增的可选语音模型、官方推理实现与隔离运行时见 [语音后端声明](speech-backends-notice.md)。权重、wheels 和第三方二进制均不随源码分发。

WinUI 合成原型的直接 NuGet 构建与测试依赖见 [WinUI 依赖声明](winui-dependencies-notice.md)。该说明区分上游 MIT 源码与微软 NuGet 发行包的实际许可，不包含第三方二进制。

core/terms/common_words_en.py 声明其英语常用词表由 LinguaForge 独立编选，并非复制第三方词频排名。该模块与项目其余自有源码一样按 GPL-3.0-only 发布，没有单独列出第三方许可证。
