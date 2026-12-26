# 项目约束

> 这是开发期间给 AI 编程助手用的约束，随源码公开仅供参考。文中提到的多数 `docs/` 文档没有公开。

## 技能使用
- 未经用户事先明确同意，不得使用 `model-routing` skill，也不得依据该技能切换模型或委派子代理。默认由当前助手直接完成问题定位、代码修改、测试与复核。

## 仓库与发布
- **只提交纯文本的源码、测试、文档、配置样例与文本资源**。任何二进制文件（包括 `.exe`、`.dll`、`.pyd`、`.bin`、图像、音视频及压缩包）一律不入库，即使位于 `resources/`。开始工作前先检查工作区并拉取远端变更；保留其他对话的未提交改动，不得覆盖、回退或夹带提交。完成并通过相应检查后，只暂存本次对话的变更再提交、推送；同一文件已有其他对话改动时按差异选择暂存。不得向未获明确授权的远端推送。
- 仅用户明确要求时，按 README「源码归档发布」从白名单复制到新临时目录并做禁入检查；不得直接压缩或上传项目根目录。
- 根 `.gitignore` 是版控与发布前检查基线，非发布白名单；不得放宽对本地数据、敏感信息、运行时文件、本机依赖的排除。新增落盘位置时同步更新 `.gitignore`、README 禁入规则，并确认发布白名单覆盖新增源码与配置。

## 描述文件
- `README.md`、`AGENTS.md`、`.gitignore`、`docs/` 文档等描述文件可直接修改，无需逐次许可；plan mode 或明确只读/只出计划时不得改。
- `docs/` 不进发布白名单；文档分类与状态见 [`docs/README.md`](docs/README.md)。现有历史归档在 `docs/no-class-archive/`，该目录只读；若保留旧路径 `docs/archive/`，同样只读。历史计划、交接与测试记录仅代表当时状态，不能当作当前执行授权或验收结论。产品代码与测试代码不属描述文件。

## 兼容性标识
- 产品名 **VideoRepublishForge**：现行用户文档用该名，历史记录保持旧名。项目目录、仓库名、`Backup-LinguaForge.bat/.ps1`、既有下载目录及单实例身份继续兼容旧标识。
- 以下为兼容性契约，不得仅为品牌统一而改名或直接搜索替换：包 `subforge_app`、QSettings organization `SubForge`、术语格式 `subforge.terms`。
- GUI 固定 `PyQt5==5.15.11`、`PyQt-Fluent-Widgets==1.11.2`；主窗口 `QMainWindow` + Windows 标准标题栏，不用无边框或 Mica（仅限 Qt；WinUI 前端按 2026-11-01 外观计划可在窗口内容区使用系统 Mica/Acrylic，标题栏内容可延伸至窗口顶端，系统最小化/最大化/关闭按钮保留，不支持时回退标准标题栏）。
- 涉及 UI 设计、布局、样式、主题、交互或可视状态的工作，开始前必须阅读并遵循 [`docs/ui-design-guide.md`](docs/ui-design-guide.md)。
- 唯一入口 `main.py`；`api_server.py` 已归档 `docs/no-class-archive/api_server/`，不得重新引入、引用或恢复 `fastapi`/`uvicorn`。

## Qt 前端已废弃（2026-11-02）
- 用户决定：Qt 前端（`gui/` 中的主窗口与页面、`LinguaForge-Qt.bat`、`--frontend qt`）**归档并列为废弃**：冻结，不再新增功能、不再修界面问题，也**不再是 WinUI 的对齐标准**——此前“设置交互以 Qt 为准”“按 Qt 排版对齐”等条款自此作废，WinUI 以自身的 `docs/ui-design-guide.md` 与用户当前要求为准，不得再为“与 Qt 一致”而删减或保留设置项、控件。
- 废弃不等于删除：`gui/` 内的下载/上传队列、翻译与导出 worker、组件展示器、外观预设等模块仍被 WinUI 宿主（`subforge_app/application/`）直接导入，**不得整体移走或删除 `gui/`**，已被导入的模块按普通后端代码维护。仅属于 Qt 窗口的页面与控件（`gui/main_window.py`、`gui/pages/` 等）保持现状，只有在不影响 WinUI 时才可清理；清理前须先确认没有后端引用，并由用户决定。
- `--frontend qt` 仍可启动（启动时打印废弃提示），其 PyQt5/Fluent 固定版本、标准标题栏等约束只用于保持它能运行。Qt 相关测试不再作为 WinUI 的验收依据；是否删除 Qt 测试与窗口代码，另待用户决定。
- 单实例身份、`subforge_app`、QSettings `SubForge`、`subforge.terms` 等兼容性契约不变（WinUI 宿主仍依赖它们）。

## 前端迁移边界（WinUI 为默认前端）
- 以上 Qt、窗口与入口约束是**现行**约束，本节只追加适用范围，不改变它们。WinUI 迁移方案见 docs/frontend-migration-winui-plan-20261025.md（未公开），P0 基线见 docs/winui-migration-p0-baseline-20261025.md（未公开）；二者是计划与追踪记录，不是实施授权或验收结论。
- **2026-11-02 用户决定：默认前端改为 WinUI。** `main.py` 不带 `--frontend` 即启动 WinUI 真实模式（等同 `--frontend winui`，`--synthetic` 仍是显式实验）；Qt 主窗口降为兼容前端，仅用 `main.py --frontend qt` 或 `LinguaForge-Qt.bat` 启动，Qt 专有参数（如 `-style`）只在显式 `--frontend qt` 后生效。这是用户的明确决策，替代此前“默认切换须满足计划 G5 后独立提交”的限制；G5 所列的第二台电脑、输入法、真窗稳定性等验收仍未完成，不得因此宣称迁移验收通过。上述 Qt 约束对 Qt 兼容前端继续有效，Qt 不删除。
- WinUI 合成原型与 `--frontend winui --synthetic` 仅使用合成数据，不读取真实用户配置、凭据、组件载荷或本机 `local_data/` 用户数据。用户已明确授权 `main.py --frontend winui`（无 `--synthetic`）作为真实模式：它读写真实设置、API 配置和字幕文件，并把工作区快照写到 `local_data/translation/winui_workspace.json`；语音转字幕与在线视频页（阶段 2）另读写设置的 `whisper_transcribe`/`speech_backends`/`online_video` 分组、语音临时目录、在线视频任务记录 `local_data/online_video/tasks.json`（与 Qt 同格式、同一存储模块）、用户选择的媒体与输出目录，并启动语音子进程与下载线程；2026-10-28 补齐迁移后另写窗口位置/尺寸 `local_data/config/winui_window_state.json`（`window_domain.py`）与投稿会话 `local_data/video_submission/winui_submission_session.json`（含 `.bak`，与 Qt 的 `video_submission_session.json` 互不读写），语音页可按用户选择监听文件夹；它不改变默认前端，也不读写 Qt 的 `session.json`/`documents/`。单次启动只选择一个前端和一个业务宿主，新旧界面不得同时管理同一批任务或写同一份用户配置。
- 实际引入新前端的实施提交须同步更新本文件、`docs/ui-design-guide.md`、README 与 `tests/README.md` 中对新前端的适用范围和验收规则；不得把计划中的技术选择当作规范已改变。构建输出、NuGet/.NET 缓存和截图只落 `local_data/`，不入库。应用图标 ICO 是构建产物：`build.ps1` 先用项目 venv 运行 `frontend/winui/branding/make_icon.py`，从 `resources/branding/videorepublishforge.svg` 生成到 `local_data/build/winui/branding/`（路径常量 `FRONTEND_WINUI_APP_ICON_PATH`），再以 `-p:VrfAppIcon` 交给 MSBuild；`frontend/` 内不得出现任何 `.ico`，生成脚本是纯文本源码。

## 本地数据
- 产品自有数据落盘只有两个根，**不得再往项目根目录加运行时文件**：`resources/` 只读发布资源（入库），`local_data/` 本机用户与运行时数据（不入库）。路径常量集中在 `subforge_app/local_data_paths.py`，产品代码不得自行推算。
- 用户配置现行位置 `local_data/config/`（`api_config.json`、`ui_settings.json`、`terms.json`），旧版 `local_data/legacy_json/`；根目录旧位置由 `user_data_migration.py` 启动时一次性搬迁，产品代码不得再读旧位置，`ROOT_*` 常量仅迁移模块可引用。
- 组件权威副本在 `local_data/components/`；`tools/`、`Cpp/`、`CppCuBlas/` 是首次手工放置的旧根，由 `components/legacy_migration.py` 启动时收编并删旧副本，只处理清单声明文件，清单不认识的原样保留。
- 组件、语音模型和运行时仅在下载/安装（含首次旧组件收编）时读取负载计算哈希；日常启动、组件页检查、任务预检与运行时解析只检查文件清单和大小，保留路径安全、收据与配置结构检查，不重复读取负载计算哈希。
- 用户设置由 `UserSettingsStore`（`QSettings("SubForge","UserSettings")`）管理；`ui_settings.json` 既是旧版迁移源，也是完整归一化 `settings` 组的同步/恢复快照。
- `load()`/`save()`/`update_section()` 成功后 QSettings 与快照必须一致，且写完整结构，不得用单个 section 或部分字段覆盖。以非空 QSettings 为权威，仅丢失或事务恢复时从快照重建；窗口状态、API 配置、术语数据不在快照内。
- 本地配置、密钥、Cookie、浏览器状态、词典、组件等运行时数据按 `.gitignore` 排除；不得全局忽略 `*.json`，可复用示例用 `*.example.json`。
- 组件兜底清单（`fallback_manifest.py` 生成、`BundledFallbackManifestProvider` 读取）不得内置远端 URL，也不得在官方来源失败后自动启用，始终需用户逐次明确同意。镜像只允许改制品 URL，sha256/大小须与官方或本机核对的制品一致，不得重算或放松校验。

## 运行环境
- 程序与测试必须用项目 venv（以 `requirements*.txt` 为准），不得使用或修改全局 Python；重建命令见 README。
- 当前 venv 是 **Python 3.12**；README 的 3.11 是支持下限（`datetime.UTC`），不是重建版本。
- 日常启动双击 `LinguaForge-WinUI.bat`（默认 WinUI 前端，固定项目 venv）；Qt 兼容前端双击 `LinguaForge-Qt.bat`（2026-11-02 由 `LinguaForge.bat` 改名，不再保留旧名，内部为 `main.py --frontend qt`，默认 UAC 提权）。两个 `.bat` 均保持纯 ASCII；中文用户提示写入 `main.py`。

## 测试
- 测试优先后台运行，启动后短时返回任务标识，按实际测试范围安排后续等待；不要在中途反复报告。前台单次等待与测试进程的总超时分开，整 lane 挂起兜底由 `tests/run_tests.py` 管理。
- 仅修改描述文件时检查差异、链接和说明与源码的一致性，无需启动产品、模型或运行全量测试；涉及产品或测试代码时按改动风险运行相应测试。
- 简单控件、控制器和数据逻辑测试优先使用独立对象或小型宿主；翻译控制器可复用 `tests/translation_harness.py` 的函数级夹具。整窗构建、页面接线、跨页生命周期、真实布局/主题和持久化恢复等保留 `MainWindow` 集成覆盖；不得通过删减断言、参数组合或扩大夹具作用域提速。
- 耗时预估须区分定向样本与完整门禁，不把局部提速比例外推到整套测试；可比测量见 2026-10-24 测试夹具优化记录（未公开）。
- 优先 `.\.venv\Scripts\python.exe tests\run_tests.py`：先 `not network and not serial`（仅此 lane 用 `pytest-xdist -n 2`），再单进程 `serial and not network`；不得 `-n auto` 或增加 worker。
- 显式 `--network` 且两个默认 lane 均成功时，才追加单进程 network lane；其余门禁见 `tests/README.md`。
- `serial` lane 必须独占单个测试进程，不能与其他测试 lane 或重负载任务并发；已有空闲的 VideoRepublishForge 桌面实例可以保持打开。真实 `QThread`/`QThreadPool`、子进程、窗口曝光或本机时序、全局主题切换、短超时竞态必须标 `@pytest.mark.serial`，不得靠加 timeout 或自动重跑掩盖。普通 Qt 控件逻辑在充分隔离且不依赖真实窗口时序时可进 parallel lane；访问真实外网必须标 `@pytest.mark.network`。
- 不把关闭已有实例作为测试的默认前置条件。实例持续写回任务记录等用户文件时，在包含全部待验证源码改动的独立 Git 检出中运行同一 `tests/run_tests.py`，使用原项目 venv 解释器的绝对路径，不复制 `local_data/`、组件或用户配置。
- `tests/conftest.py` 用户文件变化探针只能发现变化，不能判定写入进程；同目录实例写回也会触发告警，且 controller 的快照恢复可能覆盖实例的新状态。先区分带调用堆栈的测试进程写入拦截与仅文件签名变化的告警；后者在实例持续写回时改用隔离检出验证，仍复现则排查污染。不得关闭守卫、删除快照恢复或用自动重跑掩盖失败。
- xdist 安全依赖 `conftest.py` 的每进程 QSettings/日志/组件/词典隔离、每测试 API/术语/UI/旧版 JSON/在线视频临时路径隔离、默认组件页 stub、仅 controller 的用户文件快照恢复；不得删除这些保护后扩大并行。
- 测试不得遍历、读取本机组件载荷或计算其哈希；真实组件树用访问审计阻断，不纳入递归用户文件探针。安装校验仅使用临时合成组件，保留产品下载/安装时的哈希校验。

## 可选 WinUI 合成宿主
- `main.py --frontend winui --synthetic` 是显式实验入口；选择发生在旧 GUI 导入之前，宿主使用 `QCoreApplication`，保持现有单实例身份与 Windows Job 进程树管理。未指定前端等同 `--frontend winui`（真实模式）；`--frontend qt` 启动 Qt 兼容前端。
- 该入口仅操作内存合成文档、合成任务与完整结构的内存设置；不运行生产启动维护，不加载用户会话、凭据、组件或真实配置。
- 真实模式 `main.py --frontend winui` 同样在旧 GUI 导入前选择、只用 `QCoreApplication`；顺序为单实例所有权、`subforge_app/startup_maintenance.py`（与 Qt 共用）、应用服务与工作区恢复。业务域通过 `subforge_app/application/routing.py` 的 `DomainRegistration` 注册；设置只经 `UserSettingsStore` 完整事务，API 密钥不进入普通视图、事件或日志。语音（`speech_domain.py`）、在线视频（`online_domain.py`）以及阶段 3 的视频投稿（`submission_domain.py`）、术语（`terms_domain.py`）、组件（`components_domain.py`）、API 检查（`api_tools_domain.py`）同样只经该注册点接入：投稿域读写 `local_data/bili_upload/` 的凭据与草稿（与 Qt 共用）、启动上传线程与登录/扫码线程，Cookie 与二维码链接不进入视图、事件或日志，真正投稿须经一次性决策；术语域保存含常用词的规则须经一次性决策，仅对本次有效；组件域日常只查清单与大小、不读负载哈希，兜底来源须逐次明确同意、不得缓存；后台线程与子进程读线程只往队列放结果，权威状态只在 `tick()` 中改；`stop()` 须等语音子进程退出并释放组件租约、下载线程停止并保留断点数据后才返回 `True`；Cookie 内容不进入视图、事件或日志。真实模式测试须注入替身，不得调用真实翻译 API、语音模型、yt-dlp 下载、B 站接口或真实上传，也不得读取真实组件、凭据或安装组件（组件测试只用临时合成组件）。`--winui-executable` 只指定已构建的开发 EXE，不代表组件安装或生产分发已完成。
- `tests/frontend_bridge/run_checks.py` 是本轮定向检查入口，复用既有 lane 超时与清理；它不替代全量门禁。Python serial 与 C# 构建、进程测试仍分时运行。人工输入法、真窗稳定性及第二台电脑部署集中到最终总体验收，不以阶段代码存在宣称通过。
- WinUI 分页使用宿主返回的游标与全量计数，不按固定请求数量跳过字节预算短页；异步编辑响应须核对对象与输入版本，取消/退出后的账号作业结果不得写凭据。在线视频默认输出目录属于完整 `online_video` 设置事务，Qt 保存其他选项时也须保留；减少动态效果须应用已保存值并能结束当前装饰过渡。
- WinUI 外观预览不写设置，离页恢复已保存值；图片解码成功后才报告已生效。图片毛玻璃半径对背景图片真实生效（一次性有界解码与模糊，无逐帧处理、无磁盘缓存），菜单模糊半径只保存，Acrylic 使用系统模糊；心跳诊断不通过强制启用窗口来恢复输入，保留原生模态状态。在线视频封面经宿主有界内存代理，不向封面服务发送 Cookie、PO Token 或 URL 凭据。WinUI 设置不显示自动标题建议开关（Qt 没有该设置项）：`bili_recommendations.auto_title` 默认 `false` 并保留在完整设置事务中，投稿推荐选项保存只发送分区、标签与压缩提示词三项，不覆盖已保存的该值；该值为开时标题建议仍须逐项采用，Qt 原有自动标题行为不受影响。
- WinUI 界面结构（界面对齐 W1–W9）：对话框只经 `HostUi.CreateDialog` 创建；页内标签用 `SelectorBar`（不再用 Pivot），Page 根背景透明；`speech.handoff`/`online.notice` 交接通知只由壳层顶部 `NoticeHost` 显示；停止、取消走 `PageKit.RunImmediate`，不受忙碌门禁约束；真实模式文案不得出现“宿主”“WinUI”“原型”；有未保存的术语表草稿（管理视图的“确定/取消”相当于 Qt 的模态对话框，退出前须拦截）时关闭须拦截；其余设置没有“草稿”，见下条。投稿 `submission.task_to_entry` 只把失败/已取消任务载回表单、不排队重投；取消进行中的推荐留下 `suggestion.state="cancelled"`。线条图标由 `frontend/winui/branding/line_outlines.py` 从 `gui/line_icons.py` 生成，改动后须 `--check` 一致。

- 2026-10-31 用户要求 WinUI 按当前 Qt 组件归属与排版对齐：四个工作流主导航，术语/组件及各业务参数统一归设置；业务页通过同一实例交接设置内容，保留事件生命周期与停止优先。布局以 `docs/ui-design-guide.md` 的“当前 Qt 排版对齐”节为准，早期 WinUI 专项排版不再要求保留差异。默认入口与数据边界不变。
- 2026-11-01 用户决定：WinUI 设置页的**交互以 Qt 为准，与本文件、`docs/ui-design-guide.md` 中的旧条款冲突时照 Qt 做**。据此：设置没有底部“未保存”保存条，也没有术语页“保存提示词设置”、投稿页“保存模板与标签组”这类 Qt 没有的保存按钮；控件变化后即时生效并写入（选择/开关/数字约 150 ms，键入的文字停止输入约 0.6–0.8 s 或离开输入框时，API 密钥在离开输入框时），写入失败时修改留在控件里并提示，下次编辑、离开页面或关闭窗口时重试。数据完整性要求不变：每次写入仍经 `UserSettingsStore` 完整设置事务（前端只发改过的值，宿主合并进完整归一化结构后整体写出，不得部分覆盖）。语音各子项像 Qt 一样在内容头有“保存设置”按钮（立即写入待写参数，不改变即时写入）；“长音视频定位 · Qwen ASR”镜像组与 Qt 一样与 Qwen ASR 参数共用同一值；Qt 的收起/展开按钮只在会话内记忆，不落盘。组件卡按钮、术语预设“删除”（普通样式）等同样照 Qt。API 密钥、Cookie、PO Token 仍不回显到视图、事件或日志，清除已保存密钥/PO Token 的按钮保留。
