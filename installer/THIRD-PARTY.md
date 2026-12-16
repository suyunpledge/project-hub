# Project Hub Windows 离线组件

安装目录中 `runtime/versions.json` 记录各归档版本、原始下载链接和 SHA-256。构建只使用清单中指定的文件。各组件保留独立的上游许可证。

- [CPython 3.14.10](https://www.python.org/downloads/release/python-31410/) 的 Windows x64 嵌入版，许可见 `LICENSE.txt`。省略隔离路径配置文件，Hub 启动时单独使用隔离参数。
- [Git for Windows / MinGit 2.56.1.windows.2](https://github.com/git-for-windows/git/releases/tag/v2.56.1.windows.2) 原样解包，许可见 `git/LICENSE.txt` 和各组件的 licenses 子目录。[Git 源码](https://github.com/git-for-windows/git/tree/v2.56.1.windows.2) 和 [发行构建脚本](https://github.com/git-for-windows/build-extra)。附带组件版本见 `git/etc/package-versions.txt`。
- [Node.js 24.22.3](https://nodejs.org/dist/v24.22.3/) 及随附 npm、npx，许可见 `node/LICENSE`、`node/node_modules/npm/LICENSE` 及各依赖目录。
- [TypeScript 5.9.3](https://github.com/microsoft/TypeScript/releases/tag/v5.9.3) 及 Windows 启动脚本，许可见 `typescript/LICENSE.txt` 和 `typescript/ThirdPartyNoticeText.txt`。
