# FluentYTDL 来源声明

- 上游项目：[FluentYTDL](https://github.com/SakuraForgot/FluentYTDL)，维护者 SakuraForgot
- 许可证：GNU General Public License v3.0（GPL-3.0），全文见仓库根目录的 [LICENSE](../LICENSE)
- 对照的本机副本版本：3.1.5、3.6.9、3.7.6

本项目的在线视频下载部分参考并改写了 FluentYTDL 的部分实现。以下文件相对上游均有修改，由 the0010 于 2026 年 9 月至 12 月期间改写；公开版不附带开发期的 Git 历史。

## 含改写内容的文件

| 本项目文件 | 上游文件（3.1.5） | 内容 |
| --- | --- | --- |
| media_source/auth/cookie_cleaner.py | src/fluentytdl/auth/cookie_cleaner.py | YouTube Cookie 名单与清洗流程 |
| media_source/auth/cookie_sentinel.py | src/fluentytdl/auth/cookie_sentinel.py | Cookie 文件状态管理与来源元数据字段 |
| media_source/auth/auth_service.py | src/fluentytdl/auth/auth_service.py | Cookie 来源（浏览器）枚举 |
| media_source/format_selector.py | src/fluentytdl/utils/format_scorer.py | 音轨语言别名表与匹配步骤 |
| media_source/download_service.py | src/fluentytdl/download/executor.py | yt-dlp 报错但文件完整时的大小判断 |

## 只参考了设计或交互的部分

- gui/online_video_queue.py：下载任务暂停后仍占用名额的规则，以及暂停/取消的线程写法。
- gui/components/component_update_card.py：组件更新卡片的布局与操作节奏。
- subforge_app/components/fallback_manifest.py：离线生成组件清单的用法。

以上依据 2026-12-25 对两边源码的比对整理，可能有遗漏。发现遗漏请补充到本文件。

本项目与 FluentYTDL 及其维护者没有隶属关系，也未获其背书。
