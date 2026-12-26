# WinUI 前端构建与测试依赖

核对日期：2026-10-25。适用范围为 `frontend/winui/` 的合成原型、通信契约及测试工程。依赖版本入口是 [Directory.Packages.props](../frontend/winui/Directory.Packages.props)，具体还原闭包由各工程的纯文本 `packages.lock.json` 记录。

本仓库不包含这些 NuGet 包的 DLL、工具、图像或压缩包。NuGet 下载、.NET 状态与构建输出均属于不入库的 `local_data/`。下表记录直接依赖及其发布者声明，不能据此把所有传递依赖统一解释为同一种许可。

| 直接依赖 | 版本 | 用途 | 实际 NuGet 包的许可声明与来源 |
| --- | --- | --- | --- |
| Microsoft.WindowsAppSDK | 2.5.1 | WinUI 窗口、控件及 Windows App SDK 运行时依赖入口 | 包附 **Microsoft Software License Terms — Microsoft Windows App SDK**，不是 MIT 许可声明；见[对应版本完整许可](https://www.nuget.org/packages/Microsoft.WindowsAppSDK/2.5.1/License)及[包页](https://www.nuget.org/packages/Microsoft.WindowsAppSDK/2.5.1)。 |
| Microsoft.Windows.SDK.BuildTools | 10.0.26100.1742 | Windows SDK 构建工具 | 包元数据要求接受许可，指向 [Windows SDK 许可](https://aka.ms/WinSDKLicenseURL)；见[对应版本包页](https://www.nuget.org/packages/Microsoft.Windows.SDK.BuildTools/10.0.26100.1742)。不得按 MIT 处理该工具包。 |
| Microsoft.NET.Test.Sdk | 17.11.1 | 测试项目构建与执行 | 包声明 **MIT**；见[对应版本包页](https://www.nuget.org/packages/Microsoft.NET.Test.Sdk/17.11.1)及[发布者源码许可](https://github.com/microsoft/vstest/blob/main/LICENSE)。 |
| xunit | 2.9.2 | 不构造窗口的单元测试 | 包声明 **Apache-2.0**；见[对应版本包页](https://www.nuget.org/packages/xunit/2.9.2)及[对应源码标签许可](https://github.com/xunit/xunit/blob/v2-2.9.2/license.txt)。 |
| xunit.runner.visualstudio | 2.8.2 | xUnit 测试适配器 | 包声明 **Apache-2.0**；见[对应版本包页](https://www.nuget.org/packages/xunit.runner.visualstudio/2.8.2)及[对应源码标签许可](https://github.com/xunit/visualstudio.xunit/blob/2.8.2/License.txt)。 |

## 源码仓库许可与 NuGet 发行包许可的区别

[WindowsAppSDK 源码仓库](https://github.com/microsoft/WindowsAppSDK/blob/main/LICENSE)和 [WinUI 源码仓库](https://github.com/microsoft/microsoft-ui-xaml/blob/main/LICENSE)提供 MIT 许可的源码；这不替代 NuGet 发行包随附的微软许可、其他组件许可及第三方声明。当前项目使用官方发行包，没有把上游源码复制进 `frontend/`。

Microsoft.WindowsAppSDK 2.5.1 是依赖入口包，其组件包包含各自的实际版本和许可文件；精确名称、版本及内容哈希应与前端工程锁文件对应。测试工具的传递依赖同样以测试工程锁文件为准，不把上述五项当作完整软件物料清单。

生成完整运行目录时，应保留实际包附带并要求随分发携带的许可证、第三方声明和其他必要文本。源码同步仍只包含项目源码、锁文件及本说明，不把本机 NuGet 缓存或已安装运行目录复制入 Git。当前说明没有触发二进制发布、源码归档或上传。
