# 测试说明

## 文件结构

- `tests/conftest.py`：pytest 公共配置。把项目根目录加入 `sys.path`，把磁盘日志改指临时目录。
  autouse 夹具 `isolated_persistent_storage` 让 `QSettings` 使用按 pytest 进程唯一的测试
  organization 注册表命名空间，并在每个测试前清空；API 配置、术语及 UI/旧版 JSON 文件才
  重定向到该测试的 `tmp_path`。
- `tests/test_all.py`：早期把 `test_gui_smoke.py`（GUI 冒烟）与 `test_timestamp_repair.py`
  （时间戳修复）合并后的文件。GUI 用例用 `pytest-qt` 的 `qtbot` 夹具，时间戳用例保留
  `unittest.TestCase` 风格。它**不再是唯一入口**——后续功能各有独立的 `test_*.py`。
  其中普通控件/队列测试隔离转录页启动清扫和 FFprobe 元数据探测，避免隐式启动真实线程或依赖本机工具；`serial` 用例保留真实后台任务。
- `tests/translation_harness.py`：供 `test_all.py` 的控制器逻辑用例使用的小型宿主。
  `translation_workspace` 每个用例独立构建真实翻译页、控制器和会话管理器，借用
  `MainWindow` 的真实配置/日志方法，设置输入使用小型 Qt 控件；禁止构造完整主窗口。
  `translation_with_producers` 仅补入字幕交接需要的转录偏好/警告访问器和在线视频设置。
  不承担页面接线、启动恢复、主题、布局或真实后台任务的验收；这些仍用整窗集成测试。
  纯字幕数据、模型和快捷键信号用例直接构建文档、模型或表格，配置单位检查只构建真实翻译请求分栏。
  公共持久化隔离、用户文件/组件访问守卫和普通 lane 的受控会话调度器均保留。
  逐项迁移审查、可比测量与门禁结果见 2026-10-24 测试夹具优化记录（未公开）。
- `tests/test_*.py`：其余按功能拆分的测试模块（组件管理、术语、字幕检查、在线视频、
  翻译流水线、窗口状态持久化等）。
- `tests/test_short_term_request_admission.py`：使用临时合成的字段替换和专名表，拦截字幕初译/续译/选中重译/上下文重译、文件名与旧标题入口、投稿标题/组合请求/分区/标签请求的实际发送内容；验证完整出现的短词不被模糊匹配字数门槛过滤，并检查续译契约随匹配算法升级失效。不连接真实模型或读取本机配置。
- `tests/test_translation_document_list.py` 与 `tests/test_translation_workspace_model.py`：翻译页统一文件列表（同名文件区分、刷新保留行与选中、保存数在提示中）及 `build_page_state()` 页面状态。`test_translation_workspace_ui.py` 检查资源管理器式布局、窄窗文件抽屉与快捷键，以及浅暗主题和 800×620／1200×850 布局，可通过 `VRF_UI_CAPTURE_DIR` 保存合成截图；真实窗口与键盘鼠标交互使用 `serial`。
- `tests/test_progress_reducer.py` 与 `tests/test_translation_workspace_execution_ui.py`：翻译进度聚合、断点与已有译文去重、选中重译、动态追加、暂停与异常终态、失败恢复及百分比取整；逻辑检查使用受控 worker，不依赖真实线程或窗口时序。
- `tests/test_workflow_layout_ui.py`：浅深主题下 1200×850／800×620 的翻译、转录、解析、下载队列与投稿操作可达性；包括转录日志默认收起、展开后限高与主按钮保留，队列滚动时命令固定，以及投稿错误字段跳转。真实窗口检查使用 `serial`，可通过 `VRF_UI_CAPTURE_DIR` 保存合成数据截图。选择数量、按范围运行、折叠日志继续记录及拖入过滤另见 `test_whisper_selected_transcription.py`，翻译阶段主命令见 `test_translation_workspace_ui.py`，队列视图状态和投稿字段校验见各页面控件用例。
  同一文件还检查默认预览字号与密度下的表头加四行完整字幕，以及设置页 19 个导航子项（四个可折叠分类）的顺序、窄窗口下选中项所在分类自动展开并露出，以及页面无横向溢出。设置卡／表单的宽窄重排、输入与焦点保持由 `test_settings_layout.py` 覆盖。
- `tests/test_ui_sync_integration.py`：四个工作区页面共用的主题规则——表面内分割条统一样式、左侧行列表不再叠加外层焦点框、深色任务行描边，以及视频投稿内容头的标题与视频文件状态；不曝光窗口，在普通 lane 运行。设置页导航、标题去重与键盘见 `tests/test_settings_navigation.py`。
- `tests/test_settings_navigation.py`：设置页两级可折叠导航。普通 lane 用不曝光的独立控件检查分组与路由信号、标题不可选、展开状态与 `move_route` 跨折叠分类、方向键／Home／End／Enter／Space、折叠含焦点分类后焦点回到标题、一级字号字重高于二级（含字体加粗开关）、浅暗主题绘制和被禁用行的跳过；`serial` 用例暂停 Qt 动画并设置时钟，检查展开中途高度与从当前帧反向、选中指示器滑动的中间位置与最终位置、上方分类折叠时指示器始终贴住所在行、折叠选中分类时指示器移到标题、减少动态效果即时结束、选中折叠分类中的子项自动展开并滚入视口、窗口缩小后保持可见，以及键盘焦点环；整窗用例覆盖内容头、重复标题隐藏、Tab 进入内容、Ctrl+PgUp/PgDn 换子项、800×620 宽度，以及从其他页面跳入（设置页尚隐藏时选中）后子项仍滚入视口、落定后手动滚动不被分类收起拉回。内容区切换沿用 `DirectionalStackedWidget` 的快照过渡，其行为见 `test_directional_navigation.py`，设置页相关断言在读取页面可见性前调用 `SettingsPage.finish_transitions()`。
- `tests/test_swiss_theme.py`、`tests/test_swiss_pages.py`、`tests/test_swiss_brand.py`：浅暗主题、字幕各交互状态、五个页面的基础控件、品牌镂空透明与标准窗口检查，以及主题刷新期间循环垃圾回收触发控件注销的回归检查；全局主题切换和真实窗口绘制均在 `serial` lane 中运行。页面检查可通过 `VRF_UI_CAPTURE_DIR` 指定绝对路径保存合成数据截图，默认不产生截图，PNG 不进入 Git 或源码发布。
- `tests/test_accent_colors.py`、`tests/test_accent_theme_ui.py`：浅深主题共用原浅色强调色、统一预设和基本色块、自定义颜色的原值显示、按钮文字对比度、旧单色与双模式配置的一次性迁移、完整设置快照与恢复，以及即时换色、隐藏控件首次绘制、固定危险操作颜色、侧栏标志和固定窗口图标。`tests/test_font_weight.py` 检查字体加粗的即时开关、Fluent 子标签与新建控件/弹层、主题切换、原字号与字重恢复、字幕编辑状态以及完整快照/重启恢复。全局强调色、字重或浅暗主题变化的 GUI 用例均在 `serial` lane 中运行；可选截图使用 `VRF_UI_CAPTURE_DIR`。
- `tests/test_background_surfaces.py`：局部前景表面的 0–100% 不透明度、独立背景遮罩、主题刷新、编辑状态保留和纯色恢复；`tests/test_accent_controls.py`：通过公开 API 检查浅深双主题下控件强调色及状态刷新。
- `tests/test_control_opacity.py`：浅深主题下下拉框、输入框、数值框、普通按钮与顶部标签的共用透明度实际像素合成、禁用状态、动态刷新、新控件首次绘制、对话框的独立不透明边界、临时菜单继承所属窗口控件透明度及弹层选项和子菜单的主题刷新。`tests/test_window_background_ui.py` 同时验证合并设置的单次提交、旧字段迁移、背景总开关与图片恢复及完整快照/重启恢复；真实绘制检查均在 `serial` lane 中运行。
- `tests/test_subtitle_preview_grid.py`：行号与四列字幕的横线逐像素连续性，覆盖浅暗主题、字体/字号/密度/字重、选中悬停和按像素滚动；同时验证重复显示不重设表格样式。真实绘制使用 `serial`。`tests/test_deferred_startup.py` 还覆盖隐藏准备、首次显示完整性、延迟会话恢复、失败降级、安全关闭、最大化及图片只解码一次。`tests/test_speech_settings_navigation.py` 覆盖浅暗主题、分段与同步启动后的语音设置首次访问、Whisper / Qwen ASR / Qwen 对齐分栏的当前子页独占显示、分栏切换不改任务引擎或参数、上次小节保留及独立转录页导航，均使用 `serial`。
- `tests/test_theme_surface_refresh.py`：隐藏滚动区在首次 viewport 绘制前完成双色主题刷新、转录列表空态的单层透明表面、菜单与对话框透明度边界、重复背景刷新不重建样式。`tests/test_settings_layout.py`：FFmpeg 卡在多种宽度下的按钮对齐、边距、说明换行及键盘顺序；均在 `serial` lane 运行。
- `tests/test_animated_visibility.py`：展开和收起的中间高度、连续操作反向接续、减少动态效果即时结束与原尺寸恢复；420×260 下单独交付倒数帧和最终帧，再处理父布局请求，检查浅暗主题的换行内容及高度约束恢复；另覆盖 800×620／1200×850 的语音设置对齐、滚动可达性、键盘顺序和切换引擎后保留任务文本语义。均在 `serial` lane，可通过 `VRF_UI_CAPTURE_DIR` 保存合成截图。全项目显隐检索与分类见 `docs/ui-motion-audit.md`。
- `tests/test_startup_component_io.py`：真实主窗口启动与隐藏组件页不读取组件载荷、偏好回填后只校验当前选项、首次访问逐项校验与离页暂停、慢速联网检查不阻挡本地校验、官方版本结果保留及延后判断、失败继续与关闭清理；含线程与真实窗口，用 `serial` lane。
- `tests/test_wallpaper_frost.py`：背景图片毛玻璃去除高频细节、重复绘制缓存、半径与尺寸变化重建、边缘延展及透明 PNG 实底；同时覆盖超大横图、竖图与方图的解码请求、真实 JPEG 缩放、小图原尺寸、高位深转显示像素及旧缓存释放，均不曝光窗口。背景 GUI 用例还覆盖半径输入单次提交与重建恢复，表面测试校验低遮罩下次要文字的对比度。
- `tests/test_popup_frost.py`：浅深主题下原生菜单、Fluent 与原生下拉菜单的局部毛玻璃、完整面板的底色单次合成、Fluent 外层阴影留白、全透明控件下的独立菜单底色、重复绘制缓存及关闭释放、完整设置快照与窗口重建，以及翻译清理只作用于可见已完成任务；真实绘制在 `serial` lane 运行。
- `tests/test_directional_navigation.py`：页面顺序与双向短距离淡入淡出、透明快照、连续切页从当前帧接续、同页点击、禁用动画、非法目标，以及调整大小/隐藏/移除页面后的缓存释放与输入可用性；真实动画和窗口曝光检查均在 `serial` lane 中运行。
- `tests/test_glass_hybrid_ui.py`：外观方案的完整快照与重建、原透明度保留、图片选择取消与损坏提示、材质不可用时的纯色回退、浅暗主题及 1200×850／800×620 整窗背景与透明表面、窄窗口设置分类滚动、键盘导航与常驻材质细调焦点、减少动态效果即时中断及恢复，以及队列状态徽标的实际绘制与对比度。全部在 `serial` lane 中运行，可通过 `VRF_UI_CAPTURE_DIR` 保存合成界面截图。减少动态效果偏好的严格归一化、旧阅读区保护字段清理与完整快照另见 `tests/test_user_settings.py`。
- WinUI 背景样式 `winui_background_mode` 的默认、拒绝非法值与完整事务见 `tests/frontend_bridge/test_parity_settings_api.py`；四态循环与材质回退顺序见 C# `AppearanceMathTests`。真实 Mica/Acrylic 视觉未自动验收。
- `tests/test_window_backdrop.py`、`tests/test_window_backdrop_ui.py`、`tests/test_window_background_ui.py`：原生 Acrylic 的版本门禁、DWM 调用、暂挂偏好和失败回退，背景与前景不透明度独立调节、0–100% 预设与 1% 精调、输入提交仅刷新保存一次及完整设置恢复，原路径图片读取/重读/取消/缺失损坏回退、内存缓存、居中裁切和透明 PNG 实底，浅暗主题刷新、重建恢复、控件与弹窗清晰度及标准标题栏。原生调用通过替身隔离，涉及全局主题或真实窗口时序的用例使用 `serial` marker；设置字段边界与完整快照另见 `tests/test_user_settings.py`。
- `tests/archive/`：目标代码已删除、不再收集的历史用例，说明见该目录下的 `README.md`。

## 语音链路回归

`test_online_video_ui.py` 验证下载完成后，在调用元数据接收端、转录或字幕导入前就已保存完成状态与输出路径；无需等待定时器即可重建队列，后续导入被拒也保留下载终态。

`test_speech_preflight.py` 使用临时合成目录与受控慢校验，验证语音预检在后台执行、GUI 事件继续处理、冻结参数不变、GPU 槽位保留，以及成功、失败、停止、关闭和控件销毁后的组件锁释放。真实线程和事件循环用例标为 `serial`，不读取本机组件载荷；原 SRT 与请求组装另由普通 lane 验证。

`test_speech_workflows.py` 覆盖旧模式与已移除后端的迁移、Qwen 参数和独立语言的保存／推理传递、逐媒体文本冻结、SRT 直接输出及源文件保护。`test_speech_workflow_layout_ui.py` 使用 `serial` 验证视频转录／文本生成字幕顶部切换、浅暗主题与 800×620／1200×850 主操作可达性；合成截图可写入 `VRF_UI_CAPTURE_DIR`。其他语音协议、组件和运行时用例只保留 Qwen 支持链路。

`test_speech_long_alignment.py` 覆盖完整长音轨遍历、原文分段与长静音、ASR 少量误差、重复和低覆盖拒绝、错误旧 SRT 时间彻底丢弃、跨窗口 cue 恢复、原文不替换、媒体偏移与取消。受控模型测试不等同于真实模型准确率验收。

`test_speech_worker.py` 用合成生成序列验证 token 上限截断会在解码、对齐和导出前失败，覆盖仅有语言头、多片段批次、正常 EOS、静音和默认/自定义生成方法恢复，不加载本机 Qwen 模型或运行时。

`test_qwen_pipeline.py` 新增纯合成的完整采样覆盖、极短／长音轨规划、静音保留、混合批次逐行 EOS、只细分失败段、重试预算、显存批次递减、迟到结果取消、识别文本／对齐片段复用、缓存身份拒绝、真实单位分 cue 及偏移还原。`test_speech_ui.py` 补充当前批次计数、外部生产者下一批隔离、全失败及部分成功交付、采样进度和停止优先；设置与布局用例接入新的高级参数。

`test_speech_preflight.py` 补充后台线程无法启动、worker 启动异常、取消后整棵进程树退出才释放租约，以及锁在获取线程释放的回归源码。涉及真实线程、进程、窗口与主题的验证必须保留 `serial`，只使用合成临时组件，不读取本机组件载荷。

**2026-10-23 验证状态：**语音改动与翻译页重构合并后，在独立 Git 检出中用原项目 venv 运行统一入口：普通 lane 4322 passed、1 skipped；serial lane 中两处语音设置布局用例仍按旧布局断言（推理批大小已移入默认收起的「Qwen 分段与高级参数」），修正后这两个文件 22 项通过，其余 574 项通过、1 项跳过，用时约 13 分钟。不代表真实模型准确率或性能验收。

## 运行测试

所有命令都从项目根目录执行，并显式使用项目 venv：

```powershell
.\.venv\Scripts\python.exe tests\run_tests.py
```

该入口默认只顺序运行两个非网络 lane：普通测试（`not network and not serial`）固定使用
`pytest-xdist -n 2`，随后在单进程中运行 `serial and not network`。parallel 和 serial 各有 20 分钟
整 lane 墙钟；超时会清理 pytest 进程树、返回 124，并停止后续 lane。任一 lane 失败都会立即停止并返回
非零退出码。向该入口显式追加 `--network`，才会在最后追加具有 30 分钟墙钟的单进程网络 lane：

```powershell
.\.venv\Scripts\python.exe tests\run_tests.py --network
```

不经过编排入口的原始非网络串行门禁是：

```powershell
.\.venv\Scripts\python.exe -m pytest tests\ -q -m "not network"
```

原始全量串行兼容门禁会收集包括 `network` marker 在内的测试：

```powershell
.\.venv\Scripts\python.exe -m pytest tests\ -q
```

或只运行合并后的文件：

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_all.py -q
```

## WinUI 迁移期的测试边界

现行完整门禁覆盖 Qt 产品前端与 Python 后台。WinUI 迁移（计划（未公开）、P0 基线（未公开））已有合成原型及桥接定向测试；下列边界不表示完整迁移通过：

- Python 业务回归、`tests/run_tests.py` 的两个默认 lane、`serial` 独占与 `-n 2` 上限、用户文件探针和组件访问审计不变；迁移期间不得删减有效断言或扩大夹具作用域来提速。
- Python 通过不能代替新前端验收。协议、应用层与子进程测试使用下文定向入口；C# 测试由构建脚本执行，输入法、可访问性、真窗稳定性和部署另记未验证项。
- 真实 WinUI 测试、构建压力测试与 Python `serial` lane 不得并发运行；前端进程测试同样串行独占，并有超时、退出码、日志目录与进程清理。
- WinUI 测试一律使用合成数据与注入的替身：生产服务测试用内存设置、临时 API/工作区文件和脚本化翻译器，不读取真实配置、凭据、本机组件载荷或其哈希，不调用真实翻译 API，不为界面验收发布真实稿件。截图与原始诊断保存在 `local_data/` 的受管目录，不入库；Git 仅提交脱敏文本结论。
- 性能数字须记录机器、Windows/缩放、提交、依赖、数据种子与冷/热启动；Qt 基线尚未测量，不得把局部提速外推到整套测试或整套迁移。

## 依赖

安装开发依赖：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

`requirements-dev.txt` 会通过 `-r requirements.txt` 同时安装运行时依赖；当前 Qt 绑定固定为
`PyQt5==5.15.11` 与 `PyQt-Fluent-Widgets==1.11.2`。

主要依赖：

- `pytest>=8.0`
- `pytest-qt>=4.4`（用于 GUI 测试）
- `pytest-xdist>=3.8`（仅用于普通 lane 的固定双 worker 执行）

## 注意事项

- 测试不遍历、读取或计算本机 `local_data/components/` 载荷哈希。组件根及其子路径在收集前重定向到每进程临时目录；审计守卫拒绝真实组件目录的枚举、文件读写、增删及重命名。用户文件变化探针不再递归扫描组件树，其余配置快照、词典与任务状态保护保留。组件安装/完整性测试只用临时合成文件验证哈希规则。

- GUI 测试需要可用的 Qt/图形环境，无头环境（如未配置显示服务的 CI）可能无法运行。
- 只允许普通 lane 使用 `-n 2`；不要使用 `-n auto`，也不要提高 worker 数量。
- `serial` lane（包括依赖 `QThread` 的用例）必须独占单个测试进程，不能与普通 lane、其他测试
  或重负载任务并发；已有空闲的 VideoRepublishForge 桌面实例可以保持打开。
- 实例持续写回任务记录等用户文件时，在包含全部待验证源码改动的独立 Git 检出中运行同一
  `tests/run_tests.py`；从该检出目录使用原项目 venv 解释器的绝对路径，无需复制或重建 venv，
  不复制 `local_data/`、组件或用户配置。不要把关闭实例当作默认前置条件。
- 用户文件签名探针只发现变化，不能判断写入进程；同目录实例写回也会触发告警，controller
  的快照恢复还可能覆盖实例的新状态。带调用堆栈的测试进程写入拦截仍按真实隔离问题排查；
  仅签名变化时可用隔离检出区分外部写回与测试污染，不得关闭守卫或删除快照恢复。
- 使用编排入口时，网络测试必须通过 `tests/run_tests.py --network` 追加，并在独立 lane 中运行；
  原始全量 pytest 门禁不排除 `network` marker。
- 整 lane watchdog 是永久挂起兜底，不改变单测 timeout，也不会自动重跑；退出码 124 的 stderr 会区分
  `origin=lane-watchdog` 与 `origin=pytest`。
- 不要使用全局 Python；PyQt5/PySide6 的同名模块可能相互覆盖，使测试环境失真。
- `QSettings` 使用按 pytest 进程唯一且每测试前清空的测试 organization 注册表命名空间；API
  配置、术语及 UI/旧版 JSON 文件重定向到每个测试独立的 `tmp_path`，不会读写项目根目录中的用户配置。

## OpenCode CLI 验证

`tests/test_opencode_cli.py` 覆盖中文多行 stdin、独立环境、deny-all 工具策略、JSON 事件、
原生错误、非零退出、输出上限、取消/超时/子进程清理、主备配置、Zen HTTP 配置保留和组件卡片。
同时覆盖真实 Git 在嵌套请求目录中的仓库边界、旧登录数据库不被复用、逐请求会话清理，
以及插件初始化与 `provider.quota` 错误的安全提示；仅使用临时合成数据，不读取本机 CLI 数据库。
`tests/test_opencode_cli_install.py` 验证官方 SHA-512、版本/包身份、镜像拒绝、解包白名单、
取消及失败保留旧文件；安装按钮的后台线程用例使用 `serial`。
`tests/test_opencode_cli_card_ui.py` 验证外部工具归组、480/700/1100 宽度的横向操作、
检查成功与失败后的重复操作，以及右上角结果提示；全部使用 `serial`。
真实子进程及其时序用例均使用 `serial`。默认测试不调用外网。

真实 Free 模型矩阵须显式设置 `VRF_OPENCODE_CLI` 为本机 v2 可执行文件绝对路径，
然后运行 `tests/run_tests.py --network`；默认两 lane 成功后才会执行 network lane。
可通过 `VRF_OPENCODE_REPORT` 指定结果 JSON 的本机绝对路径（建议在 `local_data/logs/`）。
矩阵合并无鉴权官方目录与 CLI 目录中的 `-free` 模型及官方免费模型 `big-pickle`，逐一提交同一组
合成的中文目标、多行字幕与应用 JSON schema，不用密钥，不调用付费 ID。
逐模型记录耗时、译文和错误，断言至少一个能完成程序翻译；部分候选失败会保留在报告中，
不能把整个矩阵测试通过解释为全部模型可用。另测实际官方自动安装、真实工具写文件被拒绝、错误模型报错。

## 独占性能测量

`tests/performance/measure_desktop.py` 不属于普通 pytest 收集。使用项目 venv，停止其他测试及重负载任务后运行：

```powershell
.\.venv\Scripts\python.exe tests/performance/measure_desktop.py --scenario all --repeat 10
.\.venv\Scripts\python.exe tests/performance/measure_desktop.py --scenario S0 --repeat 10 --diagnostics off
```

每个场景预热一次，再以全新子进程重复测量。每个子进程从当前工作区复制纯文本源码和只读文本资源到临时应用根，不复制 `local_data/`、组件或用户配置，使用独立 QSettings 身份，并拒绝越界写入、真实网络和工具进程。退出时清理该身份；原用户文件不会被读取或恢复覆盖。S0–S6 使用合成字幕、规则、任务及慢检测/磁盘替身；S7 测量无图片 Acrylic 下三组不透明度的调用与绘制耗时、最小化还原及双色主题切换。所有场景均不翻译或投稿。

汇总和固定阶段的诊断保存在 `local_data/logs/performance/`，禁止入库和发布。报告区分操作回调时长、20ms 心跳的实际间隔、进程至首个绘制事件及首页解锁；心跳间隔不能当作单次回调时长。`--diagnostics off` 关闭产品诊断，测量入口自身仍保留相同的响应探针。结果是同机文件缓存已预热的受控启动，不能称作系统冷启动或真实用户数据下的性能。

## WinUI 桥接定向检查

本轮异常长任务恢复回归另外发现共享脱敏正则的重复扫描，`test_credential_redaction.py` 增加旧规则对照及长文本回归。修复指引分别保留首次 serial 超时与后续修复后的执行结果，未放宽超时或缩减原始异常输入。元数据命令回归显式注入临时应用根，避免可选工具解析访问真实组件；访问审计继续生效。

2026-10-27 修复回归：`test_workspace_export_regressions.py` 覆盖同批重名、已有副本、覆盖确认变化与部分失败；`test_workspace_paging_regressions.py` 覆盖 UTF-8 短页、过滤游标和超大单行。投稿、语音与在线领域的既有测试文件追加取消后迟到登录、模板跟随、上传参数冻结、所有确认摘要、只入列不执行、301 项分页、批量重解析及关闭返回等行为用例；真实线程及时序组合保留 `serial`。`test_user_settings.py`、`test_online_video_ui.py` 另验证完整设置保存与 Qt 对话框保留 WinUI 默认目录。C# `EditingStateTests.cs` 直接复用前端的草稿、选择/编辑版本与过渡状态代码；不替代真窗控件接线、焦点和输入法验收。本轮执行结果见 修复与调整指引（未公开）。

```powershell
.\.venv\Scripts\python.exe tests/frontend_bridge/run_checks.py
powershell.exe -NoProfile -ExecutionPolicy Bypass -File frontend/winui/build.ps1 -Task Build -SelfContained
```

`test_production_service.py`（真实模式应用服务：文档、编辑、设置/API 掩码、运行/停止/终态、决策、导出、关闭与恢复、领域注册契约）属普通 lane；`test_speech_domain.py`（语音领域：队列、参数事务、结构化预检、脚本化 Whisper/Qwen worker 进程、停止与关闭、租约释放、重复字幕自动导入保护、翻译交接；进程、预检与组件均为注入替身）属普通 lane；`test_online_domain.py`（在线视频领域：脚本化解析/下载服务，真实 `DownloadQueueManager` 的 QThread 调度、暂停/停止/取消/续传/恢复、任务存储、Cookie 状态不含密钥、跨领域交接）与 `test_translation_runner_adapter.py`（真实 `BatchTranslateWorker` 线程，仅替换模型调用）以及 `test_host_process.py` 中的生产握手用例标 `serial`。`test_frontend_sources.py` 还核对页面发送的每个方法名都存在于宿主且列入 `BridgeClient.ClientCapabilities`，并以源码结构断言守住外观基线（页面根不得铺不透明背景、`ContentDialog` 只能由 `HostUi.CreateDialog` 创建、真实模式文案不含“宿主/WinUI/原型”、产品元数据与最小窗口尺寸、关闭窗口时的术语草稿确认），以及共享部件基线（无 Pivot、七个真实页面都用 `PageHeader` 且说明不超过 60 字、`PageKit.Row` 返回换行面板、停止与取消走立即路径、纯逻辑类不含 UI 类型并已链入 C# 测试工程）。`visual_fixture.py` 是手动截图入口（不被 pytest 收集；只用合成数据，经 UIA 切页与主题，把 PNG 与 `manifest.json` 写到 `local_data/temp/ui-reference/winui/`，不入库；已有真实实例运行时拒绝以宿主模式启动，详见脚本文档字符串），其规划与拒绝规则由 `test_visual_fixture.py` 覆盖。须从 UTF-8 控制台（Windows PowerShell 代码页 65001）运行：在 GBK 控制台中 UIA 的中文名称会乱码，脚本报告“页面未找到”。两条命令顺序运行。Python 定向入口复用 `tests/run_tests.py` 的 lane watchdog 与进程树清理，限时每 lane 300 秒，普通 lane 固定 `-n 2`，serial 单进程独占；可用 `--lane parallel|serial` 单独选择。覆盖协议分帧、双方共享样例、流控、身份去重、应用事务、合成翻译、设置完整结构、真实 QProcess 管道与入口隔离，并选择已有启动/单实例/Job/下载清理回归。C# 构建入口执行无窗口契约、客户端和真实 ViewModel 源码测试，再构建自包含前端。

阶段 3 新增：`test_submission_domain.py`（投稿域：表单与校验、手动编辑不被模板/来源覆盖、LLM 建议只作候选且迟到结果被丢弃、一次性确认绑定内容、未知结果“待核对”不自动重投、取消与关闭、草稿往返、账号视图不含凭据、扫码登录、下载登记；注入替身服务/凭据/草稿，真实 `UploadQueueManager` 线程，`serial`）、`test_terms_domain.py`（临时预设目录；常用词一次性决策、导入导出、预设、翻译运行中禁止修改；用内置常用词表，不读取组件）、`test_components_domain.py`（真实 `ComponentService` + 临时目录 + 脚本化提供者/下载器，合成 `yt-dlp.exe`；兜底逐次同意、取消与停止；解析器是替身，不遍历或哈希真实组件）、`test_api_tools_domain.py`、`test_qr_matrix.py`（二维码编码器用独立读取器回读并校验 Reed-Solomon）。运行这些测试时若本机有已打开的实例持续写回 `local_data/online_video/tasks.json`，用户文件探针会在收尾报告变化；按上文改在独立检出中运行（不复制 `local_data/`、根目录旧用户文件与 `state/`）。

2026-10-28 补齐迁移新增：`test_parity_translation.py`（文件夹导入、合并/删除行、字幕检查与入表、任务管理、动态追加与优先、自动/打包导出、译名、源文件变化核对、视频关联、批量输出目录）、`test_parity_settings_api.py`（自定义模型、CLI 路径、备用端点、自动检查、推理强度、外观与窗口状态）、`test_speech_parity.py`（参数表、VAD/质量/Qwen 参数、监听、时间重试、多组对齐、直接输出、音轨、逐文件日志）、`test_online_parity.py`（访问策略、解析前刷新、筛选排序、遗留断点与孤儿目录、详情、无 Cookie 重试、重新解析）、`test_submission_session.py`（投稿会话落盘、损坏保留与恢复，路径由 `conftest.py` 重定向到临时目录）；`test_terms_domain.py`、`test_components_domain.py` 追加整表草稿、逐行风险、全局 FFmpeg、检查全部、自动检查、版本历史与 OpenCode CLI 用例。C# 新增 `AppearanceMathTests.cs`。均使用替身，不访问网络、真实组件或用户数据。

2026-10-29 接续：桥接同进程测试统一复用 `qapp`，不得临时创建并销毁 `QCoreApplication`（会连带销毁 qfluentwidgets 的全局主题 QObject），也不得向共享应用安排未清理的 `app.exit` 定时器。C# 新增 `UiHeartbeatMonitorTests.cs` 验证卡顿发生/恢复各一次上报，外观测试覆盖图片读取中及 Acrylic 回退状态；`test_submission_session.py` 覆盖自动标题建议默认关闭、显式开启后合并请求且只作候选、手工/恢复不自动请求，`test_user_settings.py` 验证该开关完整事务同步与恢复。Qt 保存其他投稿选项须保留 WinUI 的 `auto_title` 值，`test_bili_settings_integration.py` 用真实主窗口覆盖开关开启/关闭两种保存语义。新增 `test_workflow_parity_followup.py` 18 项覆盖操作绑定/中断恢复/旧结果拒绝/终态失败重试不覆新、精确字幕路径与手动保护/搬迁失效、合成流估算与真实下载命令容器一致、封面代理的显式请求/取消/地址/代理/字节与像素限制。`test_production_service.py` 的工作线程独立测试禁用无关视频发现，视频异步路径由上述专门用例覆盖。真窗图片/Acrylic、输入法、模态输入、多屏与 800×620 仍由最终体验验收。2026-11-01：`test_frontend_sources.py` 的 `test_settings_contain_only_what_the_qt_settings_page_has` 断言 WinUI 设置不再含 Qt 没有的控件（扫码/退出登录、投稿默认值、自动标题开关、在线对话框的默认输出目录与“在线字幕”、两个转录字幕时间开关），保存推荐选项不发送 `auto_title`；这些宿主命令与 Python 域测试保持不变。

2026-10-31 图标与壳层：`test_frontend_icons.py` 守住线条图标逐字移植（`Icons.xaml` 与 `gui/line_icons.py` 一致，`branding/line_outlines.py` 的轮廓经子进程与 Qt 自己的 SVG 渲染做光栅对比）、页面不写 `Symbol`/裸码位且每个图标名都在 `IconMap`、命令图标去重、应用图标管线（路径常量在受管构建目录、csproj 的条件 `ApplicationIcon`、`build.ps1` 在 MSBuild 之前生成、窗口缺文件时静默跳过、ICO 容器与八种尺寸、发布白名单带生成脚本而不带 ICO）以及导航品牌路径与 SVG 的 `d` 一致；`test_frontend_sources.py` 追加导航每个 Tag 都由唯一的 `PageFor` 映射、窗格 184/760/640 与汉堡按钮、Ctrl+1…6、主题循环经 `HostSettings.UpdateAsync` 保存、页面不再订阅两类交接事件、页面过渡为自下滑入（减少动态效果时不过渡）；`test_handoff_notices.py` 与 `test_speech_domain.py`/`test_online_domain.py` 的新增断言覆盖 `severity/page/id/cost`（全部替身，不调用真实 API、模型或下载）。C# 新增 `IconMapTests.cs`（码位均在 E700–F8FF、导航每项有图标）与 `HostNoticesTests.cs`（字段缺失时回退）。其中需要 Qt 的两项在子进程里以 offscreen 运行并标 `serial`。

2026-10-31 界面对齐（W2–W9，详见 实施记录（未公开））：`test_frontend_theme_resources.py` 守住六个主题字典的拆分与合并顺序（`Tokens.xaml` 已删除）、Palette 浅色/深色/高对比度键集合一致且与 Qt token 对应、ControlMap 别名目标存在且文字/图标/边线不别名到半透明填充、不透明度分组只列 Palette 填充画刷、`TokenRegistry` 按标记而非文件名找字典；`test_frontend_sources.py` 追加对话框只由主题工厂创建、每个 `Controls/*.xaml` 至少被一个真实页面引用、检查对话框改为带计数与入词表单的 `CheckPanel`、设置两级导航遵循模型与减少动态效果、组件页为紧凑行与懒建立分组等结构断言。宿主新增字段与命令（C-H01–C-H07、D-H1–D-H5、D-H8、D-H9、B-H1）在 `test_speech_domain.py`、`test_online_domain.py`、`test_submission_domain.py`、`test_submission_parity_host.py`、`test_components_domain.py`、`test_parity_settings_api.py` 中有领域用例并同步协议样例（`valid-messages.jsonl` 37 行，C# `BridgeProtocolTests` 断言同一数目）；取消进行中的投稿推荐现在留下 `suggestion.state="cancelled"`，不再是 `None`。C# 新增 `DocumentSelectionTests`、`DocumentLabelsTests`、`TermDraftTableTests`、`IncrementalRowsTests`/`IncrementalRowsRangeTests`、`NoticeCenterTests`、`LogBufferTests`、`StateMapTests`、`SettingsNavModelTests`、`SubmissionReloadEdgeTests`、`SubmissionAutosaveTests`、`SubmissionRowsTests`、`ComponentRowsTests`、`AppearanceSurfaceTests` 等纯逻辑测试，仍以 `Compile Include` 链入前端文件、不依赖 WinUI 类型。这些都是源码结构与纯逻辑检查；DPI、高对比度、读屏、真实键盘走查和真实宿主流程仍需人工验收，截图入口见上文 `visual_fixture.py`。

2026-10-31 当前 Qt 排版对齐收尾：`test_frontend_sources.py` 中翻译页名字清单改为 `MoreRowsButton`、`CheckOverlay`、`CheckDialog`（不再有 `CheckSplit`/`SplitView`），检查测试改为模态对话层且跳转前先关闭；页脚动作测试断言不再有 `NoticesItem`。这些仍是源码结构检查，不能证明布局已与 Qt 一致，800×620、宽窗与浅深主题需人工检查。

WinUI 启动稳定性冒烟（手动，pytest 不收集）：`.\.venv\Scripts\python.exe tests/frontend_bridge/winui_startup_smoke.py --runs 20`，默认对开发 EXE 按 plain/bridge 两种模式各启动 N 次，存活满 `--timeout` 秒视为稳定，提前退出按十六进制退出码（如 `0xC0000374` 堆损坏）计数并以非零码结束；只终止自己启动的子进程树，不读用户配置或组件、不写盘；重建 EXE 期间不要运行。宿主在前端异常退出时把退出码与有界 stderr 尾部写入日志。

### WinUI 业务冒烟（已有实例可保持打开）

```powershell
.\.venv\Scripts\python.exe tests/frontend_bridge/run_smoke.py
# Python 两个 lane 通过后，追加 C# 客户端契约测试：
.\.venv\Scripts\python.exe tests/frontend_bridge/run_smoke.py --csharp
```

默认入口先创建独立 Git 检出，再按 Git 清单覆盖当前已修改及未跟踪的允许文本源码，并保留已删除源码的状态；源码在复制中发生变化时直接停止，不自动重试。它不暂存、提交、推送或改变原工作区，不关闭已有桌面实例。忽略项、用户配置/凭据、组件载荷、venv、状态和构建二进制不会复制，链接/目录联接及文本后缀下的二进制内容会被拒绝。只共享 Git 对象用于版本基线；这不是源码归档或发布流程。

新检出位于 `local_data/temp/winui-smoke/<运行号>/`，用原项目 venv 的绝对解释器运行。每次先普通 lane（固定 `-n 2`），再单进程 `serial`；每阶段 300 秒 watchdog 复用 `tests/run_tests.py` 的自有进程树清理，失败即停，无自动重跑。`--csharp` 在 Python 结束后用原项目 .NET SDK 执行隔离检出的 `build.ps1 -Task Test`；构建及 NuGet/CLI/temp 输出都落在新检出自身的 `local_data/`，不会覆盖正在运行的 WinUI EXE。也可手动在独立检出传入 `build.ps1 -PythonExecutable <原项目venv绝对路径> -DotnetExecutable <SDK绝对路径>`，默认构建参数不变。

日志与 `snapshot.json`、`results.json` 保留在 `local_data/logs/frontend/smoke/<运行号>/`，源码检出一同保留便于复核；以上内容不进入 Git 或源码发布。首次 C# 恢复可能访问 NuGet 包源，但不会访问翻译服务或投稿平台。现有 conftest 的用户文件守卫、QSettings 隔离、组件审计和默认组件页替身全部保留。

| 测试 | 实际覆盖 |
|---|---|
| `test_api_request_smoke.py` | 生产宿主握手、bootstrap、编码帧、真实请求路由/API 事务、连接检查/模型列表、真实 `BatchTranslateWorker` → `Translator` → `LLMClient`；仅 requests 物理传输替身，核对 Chat/Responses、主备鉴权/正文、失败、译文/事件身份、密钥脱敏和 operation_id 去重 |
| `test_core_workflow_smoke.py` | 同一生产服务、真实下载/上传 QThread 队列与领域 handoff；脚本化视频/语音/HTTP/投稿外部端，核对来源与原视频、转录 SRT、真实翻译/导出/时间码/字幕附件、一次性确认、不确定结果待核对、转录失败不交接及关闭释放租约 |
| `test_smoke_entry.py` | 源码快照保留修改/未跟踪/删除，排除用户文件与载荷，阶段顺序/失败短路/watchdog；包含单进程 Git 子进程用例，且不创建提交 |
| C# `BridgeWorkflowSmokeTests.cs` | 真实 `BridgeClient` 的碎片帧、请求/操作身份、API 与翻译事件、投稿确认/失败及断线未知结果不重发；宿主是内存脚本替身 |

上述 Python 业务及 C# 客户端测试不启动真实 WinUI 页面，不能代替跨语言真窗按钮接线、焦点/输入法/视觉、原生长期稳定性、外网服务、真实语音准确率或实际投稿验收；也不替代较广的 `run_checks.py` 或完整 `tests/run_tests.py` 门禁。计划、首次失败及修正后执行结果见 冒烟测试计划与执行记录（未公开）。

已有桌面实例持续写回时，在含全部待验证源码的独立 Git 检出中使用原 venv 的绝对解释器运行该定向入口，不复制用户数据或组件。测试不关闭已有实例，不关闭用户文件和组件访问守卫。这里只验证合成宿主，真实 Qt 业务回归、长任务、输入法、跨屏、第二台电脑部署与原生崩溃定位仍需单独完成；本轮按用户要求不运行全量门禁、不发起中途人工验收。

2026-11-01 投稿字幕回归：`tests/frontend_bridge/test_submission_subtitles.py` 用临时合成文件与同步替身验证初始扫描后才生成的源字幕、译文导出、打包搬迁后的精确路径交接、逐语言保留手动选择、会话恢复、无效文件与语言边界，以及字幕上传数和完整警告数；另守住投稿队列行外层的字幕状态绑定。C# `SubmissionSubtitleStatusTests.cs` 覆盖字幕成功、失败、部分成功（含部分分P失败）、未附带字幕及旧快照的显示规则。字幕失败不把已发布稿件变成失败任务，不触发重投。

2026-11-01 设置即时写入（用户决定交互以 Qt 为准）：`test_frontend_sources.py` 的 `test_settings_are_written_as_they_change_and_have_no_save_buttons` 与 `test_the_remaining_qt_parity_items_of_the_settings_pages` 守住无保存条/保存按钮、各页登记 `PendingSaves` 且关闭窗口先于 `app.request_close` 写完待写项、密钥离开输入框才写且不回显、镜像组/收起按钮/同一行重复阈值/引擎状态行/组件卡图标按钮等 Qt 对齐项（源码结构检查，不证明目视一致）；`test_parity_settings_api.py` 新增三项宿主契约：单个改动合并进完整结构且其余值不变、陈旧修订号被拒后用当前修订号重发成功、被拒值不改任何内容、API 修订冲突与密钥不回显。C# `ComponentRowsTests.cs` 改为断言组件卡的导入/文件夹/详情规则而非“…”菜单。均用内存设置与临时文件，不调用真实 API、组件或下载。

### 2026-10-31 WinUI 排版对齐检查

布局调整覆盖共用页头、导航与设置内容承载、翻译行编辑、语音日志主区、在线两级工作区和投稿窄窗切换。保留既有草稿、停止优先、游标和凭据断言；旧版页面归属的源码断言应按当前 Qt 组织更新。C# 布局边界测试与 WinUI 构建分时执行，Python 定向检查使用项目 venv。人工检查使用内存替身服务，不读取真实配置、账号或组件；编译与源码断言通过不代表真实任务和视觉总体验收。

2026-11-01 翻译范围简化：C# `DocumentSelectionTests` 覆盖未选、部分选择、全选、取消全选、筛选隐藏项与空列表；`PrimaryActionTests` 覆盖自动优先勾选、无勾选回退当前文件、无当前文件仍可使用勾选项，以及开始/继续/导出和空工作区。页面接线检查要求全选常驻文件窗格，范围菜单与手动范围状态已移除。

## Codex / CC Switch 本机提供商

`test_codex_app_server.py` 在 serial lane 用合成 app-server 验证 ChatGPT / API Key / 不要求 OpenAI 登录的认证状态、提供商与接口继承、配置模型与手工模型、模型目录边界、结构化输出、每操作重启及认证环境更新；原有工具/审批拒绝、超时、取消、协议对象校验与清理断言保留。
`test_api_config_persistence.py` 验证旧名称的主备用及提供商表迁移、空模型跟随配置、Qt 重载/拉取不把空模型改成固定模型、WinUI API 服务只暴露新名称；`test_api_connection_check.py` 验证 Codex 检查文案不把本机配置可读误报为远端推理成功。WinUI 桥接与 C# `ProviderRulesTests` 覆盖新名称及旧名称回退。
所有自动测试只使用合成配置、凭据和替身，不读取或更改真实 Codex / CC Switch 配置。人工 Flash 小额合成文本实测属于另外的真实接口验证，不纳入默认测试，不代表其它提供商或模型也已验证。

2026-11-02 投稿表单载入回归：C# `ChildPlacementTests.cs` 用有逻辑归属但无可视父项的合成子项，验证隐藏表单重复刷新不重复挂载推荐状态条，分区/标签/标题之间切换只移动同一状态条并保留其他控件。原生窗口另用内存设置、合成稿件和替身服务复现修复前的“没有检测到已安装的组件”，核对修复后的首次打开、三类建议、无建议稿件、往返选择与编辑自动保存；不读取真实用户配置、组件或凭据，不调用翻译 API 或投稿接口。该定向回归不代表完整视觉和真实任务验收。

2026-11-02 设置即时写入复核：补齐标签组默认选择的即时写入、术语提示词与投稿模板离页重试接线；`test_frontend_sources.py` 守住这些接线，仍属于源码结构检查。C# `PendingSavesTests.cs` 用可控异步写入验证关窗时按页等待，单页失败后继续尝试其余页，避免集中并发提交同一设置修订号；整体仍最多等待 4 秒。测试不访问真实配置或服务。
