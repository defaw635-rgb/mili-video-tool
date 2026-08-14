# MIXFLOW 公司内网多人混剪平台

本仓库以 V2 网页版为唯一主版本。Windows 主机运行 FastAPI、ChapterMixer 和 FFmpeg，员工通过局域网浏览器使用。

## 仓库包含

- `app/`：FastAPI 后端、网页模板和静态资源
- `core/`：从 V1 复用的混剪核心
- `scripts/`：数据库初始化、管理员创建、后台服务与更新脚本
- `tests/`：账号隔离、任务并发、目录安全及素材工作台测试

## 不上传到 GitHub

- `runtime/`、`ffmpeg.exe`、`ffprobe.exe`
- `.env`、`server_config.json`
- SQLite 数据库、日志、任务临时目录和缓存

首次部署时，需要从已验证可运行的电脑复制上述运行环境，并按 `部署使用说明.md` 创建管理员和安装开机任务。

## 日常更新

开发电脑：

```text
git add .
git commit -m "说明本次修改"
git push origin main
```

部署电脑：双击 `更新并重启服务.bat`。脚本会拒绝在有运行中混剪任务、存在未提交代码改动或依赖缺失时重启。

