# 第三方依赖与许可

本仓库的自有源码按 [MIT 许可证](LICENSE) 发布。第三方依赖保留各自的许可证，安装时由 npm 或 PyPI 获取。本版本发布源码、锁定清单、测试、脚本及合成示例，依赖安装目录、Python wheel 和已编译前端产物均在发布范围之外。

## 前端

`frontend/package-lock.json` 记录了 236 个解析后的依赖条目，包括开发和各平台的可选依赖。同一个包的多个锁定副本分别计数。

| 许可证 | 条目 | 代表性依赖 |
| --- | ---: | --- |
| MIT | 200 | Vue、Vue Router、qrcode、Vite、Vitest |
| ISC | 23 | yargs-parser、glob |
| BlueOak-1.0.0 | 4 | jackspeak、minipass、package-json-from-dist、path-scurry |
| BSD-2-Clause | 3 | entities |
| Apache-2.0 | 3 | expect-type、jsqr、xml-name-validator |
| BSD-3-Clause | 2 | source-map-js |
| MIT-0 | 1 | `@csstools/color-helpers` |

## 后端

`backend/requirements-lock.txt` 记录了运行与测试所需的 33 个 Python 依赖。下表列出锁定版本的许可证。[SQLite 官方版权说明](https://www.sqlite.org/copyright.html)将 SQLite 本身声明为公有领域软件。

| 许可证 | 依赖 |
| --- | --- |
| MIT | annotated-doc、annotated-types、anyio、argon2-cffi、argon2-cffi-bindings、et_xmlfile、fastapi、h11、iniconfig、openpyxl、pluggy、pydantic、pydantic_core、pytest、typing-inspection |
| MIT-0 | cffi |
| BSD-2-Clause | Pygments |
| BSD-3-Clause | click、colorama、httpcore、httpx、idna、pycparser、starlette、uvicorn |
| ISC | dnspython |
| Apache-2.0 | python-multipart |
| Apache-2.0 或 BSD-2-Clause | packaging |
| Unlicense | email-validator |
| PSF-2.0 | typing_extensions |
| MPL-2.0 | certifi |
| BSD 系列及历史声明 | xlrd、xlwt |

`certifi` 的 MPL-2.0 适用于该依赖中的受许可文件。当前版本由用户独立安装该依赖。本项目的 MIT 源码继续按 MIT 发布。涉及 `certifi` 的再分发或修改时，请保留其许可证、提供受 MPL 约束的源码，并遵守适用条款。[certifi 许可证](https://github.com/certifi/python-certifi/blob/master/LICENSE) · [Mozilla MPL 2.0 常见问题](https://www.mozilla.org/en-US/MPL/2.0/FAQ/)

`xlrd` 用于读取旧版 `.xls`，`xlwt` 用于生成测试用 `.xls`。两者都包含采用早期 BSD 条款的代码，带有额外的广告署名和再分发致谢条件。再分发 `xlwt` 时也请保留 pyExcelerator 前身致谢和随包的 ANTLR 署名声明。[xlrd 许可证](https://github.com/python-excel/xlrd/blob/master/LICENSE) · [xlwt 许可证](https://github.com/python-excel/xlwt/blob/master/LICENSE) · [xlwt 1.3.0 发行说明](https://pypi.org/project/xlwt/1.3.0/)

## 资源及二次分发

项目截图来自应用的本地演示，花名册和提交样例由虚构数据生成。界面使用设备字体与系统回退，页面图标使用 Unicode 字符，分享二维码由 `qrcode` 在本地生成。

若你另外分发编译后的网页、包含依赖的容器或安装包，请以实际随包文件为准，保留对应的许可证、版权和 `NOTICE`。部分许可还要求保留原声明、提供许可链接或履行源码提供义务。[Apache License 2.0](https://www.apache.org/licenses/LICENSE-2.0) · [Blue Oak Model License 1.0.0](https://blueoakcouncil.org/license/1.0.0)
