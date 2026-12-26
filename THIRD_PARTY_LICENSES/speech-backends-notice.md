# 可选语音模型与运行时

以下材料通过用户明确安装操作取得，不随本项目源码分发。运行时锁记录每个 wheel 的来源、版本、摘要和发行包许可信息；完整许可文件保留在安装目录及其发行包中。

| 组件 | 作者／来源 | 许可与说明 |
| --- | --- | --- |
| Qwen3-ASR 0.6B／1.7B、Qwen3 ForcedAligner 0.6B | Alibaba Qwen Team；[QwenLM/Qwen3-ASR](https://github.com/QwenLM/Qwen3-ASR/tree/7c6daf77a2421100f5fb066495372c00129d39ff) | [Apache-2.0](https://github.com/QwenLM/Qwen3-ASR/blob/7c6daf77a2421100f5fb066495372c00129d39ff/LICENSE)；官方推理代码保持原样。最小推理依赖闭包独立安装，未安装演示服务依赖。 |
| Torch、Transformers 及依赖 | 各 wheel 发行包声明的作者与上游 | Qwen 兼容 profile 独立锁定，不以模型许可证替代依赖的许可证；安装保留各包自带的 LICENSE／NOTICE／dist-info。 |
