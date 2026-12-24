# GitHub 发布前准备

本文件记录 2026-09-05 的源码与文档检查结果；尚未创建远程仓库或发布。

## 建议定位

仓库名可用 `maya-codex-bridge`。建议英文简介：

> A local, authenticated MCP bridge for Maya 2027 with allowlisted modeling tools, UV editing, guarded bind-pose repair, and constrained FBX export.

类似项目已经存在，参见中英文 README 的相关项目链接。仍有分享价值，但应突出明确范围和真实工作流，不以“市场空白”或工具数量领先为卖点。

## 发布范围

建议以 `Tools/MayaCodexBridge/` 的内容作为独立仓库根目录。不要上传整个 Maya 工作区、角色模型、任务记录、私人配置或导出资产。

需要保留 `maya/`、`mcp/`、`scripts/install_macos.py`、三份 `scripts/test_*.py`、`skills/`、`.mcp.json`、`.codex-plugin/` 和文档。注意复制时保留点开头的插件配置目录和文件。

当前目录包含 `.DS_Store` 和 `__pycache__`；打包和提交前排除。若制作 ZIP，需要单独核对 ZIP 内容，不能假设 Git 忽略规则会自动生效。

## 发布前尚待处理

- 确定许可证、版权署名与对外维护者名称，然后添加 LICENSE。目前 manifest 使用 `MonkeyNote local tools`，文档整理未擅自改名或替作者选择许可证。
- 决定两个燕尾服专用 MCP 工具及 `scripts/create_tuxedo_asset.py` 是否退出通用发行版；当前只标注历史用途，未删除代码。删除工具前同步处理两端注册与相关测试。
- manifest 的简短描述包含 `unwrap`，当前实际能力是显式 UV 读写；发布时改成 `UV editing`，避免误解为自动展开。
- 当前版本号带本地构建后缀；发布时确定公开版本，并核对 manifest、Maya 插件与服务端版本说明。
- 在干净环境实际执行 README 安装步骤，记录 macOS、Maya、Python、Codex 版本。直接 MCP 注册命令已对照本地 CLI 帮助和官方文档，尚未在新环境执行安装验证。
- 补一段使用自有或可公开资产的演示：只读检查 → 简单网格创建 → UV 或 bind-pose 诊断 → 明确结果。不要把离线测试描述成真实 Maya 验证。

## 已核对

- 英文 README 已修正个人市场依赖、网络表述、现有对象可被写入的边界，并补上测试与故障排查。
- 中文 README 已补齐安装、使用、限制与相关项目说明。
- 三个现有离线测试通过；发现 21 个 MCP 工具。本轮未连接 Maya、未运行资产创建脚本、未更改插件功能。

## 收到问题报告时

请报告版本、调用的工具、最小复现步骤、期望与实际结果、删去敏感信息的错误内容。普通功能问题可以使用公开 Issue；令牌、私人配置、客户资产和未修复漏洞细节不应公开。发布仓库时再设置实际可用的私密漏洞报告渠道，不虚构维护者邮箱。
