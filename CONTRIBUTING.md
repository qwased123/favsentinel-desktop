# 参与开发

请先阅读[安全反馈指南](SECURITY.md)。复现问题请使用虚构数据和独立临时目录，避免接触个人配置和真实备份。涉及外部服务的测试请模拟网络响应。

在 Linux 或 Windows 上使用 Python 3.10 或更新版本，从仓库根目录执行：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[desktop]' ruff
.venv/bin/python -m ruff check src tests packaging
QT_QPA_PLATFORM=offscreen .venv/bin/python -m unittest discover -s tests -v
```

下载功能需要额外安装 `.[download]`。打包步骤见 [README](README.md#桌面分发) 及 CI 工作流（[Linux](.github/workflows/desktop.yml) / [Windows](.github/workflows/windows.yml)）。

提交前请检查暂存差异和新增文件，确认没有个人数据。有 Gitleaks 8.30.1 时可以运行 `gitleaks git --staged --redact`。请为行为变化补充测试，说明验证环境、结果和未覆盖场景。涉及目录认领、迁移或下载时，请验证已有文件和只读目录保持不变。
