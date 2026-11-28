# 本机运行配置

`scripts/run_local.py` 在回环地址启动单个 FastAPI 进程，提供同源 API 和已构建的 Vue 前端。先运行 README 中的安装和构建命令，再从仓库根目录启动。查看完整参数可使用 `python scripts/run_local.py --help`。

| 启动参数 | 用途 |
| --- | --- |
| `--data-dir ./data` | SQLite、受管文件和导出使用的数据目录。省略时默认使用仓库根的 `data/`，命令行中的相对路径以当前目录为基准。第一次体验应选空目录。 |
| `--port 8765` | 监听端口，默认 `8000`。 |
| `--allow-registration` | 允许本机创建管理员账号。按默认设置启动时关闭注册，已有管理员可以登录。 |
| `--config config.example.json` | 指定 UTF-8 JSON 配置。可用键为 `data_dir`、`port` 和布尔值 `registration_enabled`。建议将示例复制为 `config.local.json` 再修改。 |

命令行参数优先于配置文件。若想关闭曾在配置文件里启用的注册，将 `registration_enabled` 设为 `false` 并去掉 `--allow-registration` 后重启。管理员会话和 CSRF 校验依赖实际访问的 Origin，同一次体验请使用终端显示的地址和端口。演示请使用 `examples/` 内的虚构样例。

## 数据与权限

- 每位管理员注册后成为自己工作空间的所有者。浏览器使用会话 Cookie，后端通过会话确认管理员与工作空间归属。
- 一次性恢复码应单独保存在本机或密码管理器。重置密码后旧恢复码和会话失效。
- 常规启动使用 SQLite 并在数据根下保存上传、Excel 和导出。应对数据目录授予必要的操作系统访问权限，并将整个目录纳入私有备份。公开发问题时可以提供错误类别和重现步骤，先移除真实文件名、名单、回复令牌和其他身份信息。
- 学生分享链接用于特定项目。学生提交需要与项目快照上的学号和姓名同时匹配。教师界面可关闭提交，并按项目开启或关闭再次提交。

## 依赖版本

| 范围 | 发布工具链与锁文件 |
| --- | --- |
| Python | 建议 3.12 或 3.13。安装 `backend/requirements-lock.txt`，包含 FastAPI 0.141.1、Uvicorn 0.52.4、openpyxl 3.1.5、xlrd 2.0.2、argon2-cffi 25.1.0 和 pytest 9.1.1。TLS 和 DNS 依赖采用 certifi 2026.10.19 与 dnspython 2.9.2。SQLite 由 Python 标准库驱动。 |
| Node.js | 建议 24 LTS，也支持从 22.12 开始的 22.x。进入 `frontend/` 运行 `npm ci`，依 `package-lock.json` 安装 Vue 3.5.42、Vue Router 4.6.4、Vite 7.3.8 和 Vitest 4.1.12。 |

依赖版本以实际锁文件为准。首次构建需要 Node.js。日常运行已经构建好的本机服务只需要 Python 及其依赖。

## 本机运行范围

回环服务适于本机验证，不建议通过端口转发对公网暴露。网络部署须明确 HTTPS、可信请求来源、Cookie、管理员注册、文件上传与数据备份。直接启用新数据目录时请先用合成账号验证流程，再处理实际的数据管理和访问权限。
