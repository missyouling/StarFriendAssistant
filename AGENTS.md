## Windows 发布

打包时在 `version.py` 更新版本，维护 `更新说明.md` 中「手动发布新版本」及「Windows 发布包清单」，并运行 `package.ps1`。新增运行依赖、素材或随包说明时，同步维护脚本的复制和校验规则。确认脚本输出 `SELF_TEST=OK` 和 `ARCHIVE_CHECK=OK` 后再交付 ZIP。项目的 `data/` 是本机运行数据，发布包排除该目录。
