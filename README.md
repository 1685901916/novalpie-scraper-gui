# Novelpia 爬虫 GUI

这是一个 Windows 桌面图形工具，用于在用户自行登录后，把 `novalpie.cc` 可访问的书籍内容导出为 `TXT`、`EPUB` 和 `JSON`。

## 功能

- 打开普通浏览器登录页，并从普通浏览器扫描登录 Token
- 使用站点接口校验 Token，避免误用过期或无效 Token
- 优先通过 Novelpia 章节接口读取完整目录，失败时再回退到页面解析
- 浏览器 API 分批抓取正文，持续显示进度
- 支持导出 `TXT`、`EPUB`、`JSON`
- 自动下载详情页封面，并写入 EPUB 封面页
- 尝试把正文插图写入 EPUB，并对重复图片去重；失败图片会重试和补拉
- 支持在 GUI 中选择导出目录

## 运行要求

- Windows
- 已安装 Microsoft Edge
- 源码运行模式需要 Python 3.12+

## 源码运行

```powershell
pip install -r requirements.txt
python gui_scraper.py
```

## Windows 免安装版

免安装版请从 GitHub Releases 下载，不建议直接从源码目录运行打包产物。

解压后：

1. 运行 `启动小说爬虫GUI_v2.bat` 或 `小说爬虫GUI_v2.exe`
2. 输入 Novelpia 书页链接，例如 `https://novalpie.cc/book/6/`
3. 点击“打开普通登录页”，在普通浏览器里完成登录和人机验证
4. 回到 GUI 点击“扫描普通浏览器 Token”
5. 提示 Token 已通过网站校验后，点击“开始爬取”

## 快速模式（推荐，比 GUI 快 10 倍以上）

GUI 逐页渲染，241 章要十几分钟。快速模式直接吃站点接口 + 页面内解密，**241 章 / 68.7 万字实测 33 秒**。

```powershell
# 抓数据（产出 output/novalpie_<bookId>_progress.json）
python scripts\novalpie_api_fast.py --book-id 349951 --workers 6 --show

# 生成 TXT/EPUB（图片会下载并嵌入）
python scripts\novalpie_create_epub.py --book-id 349951 --title "书名"
```

原理、踩过的坑和两个实现（Python 通用版 / 本机 Edge 复用版）见 [scripts/API_FAST.md](scripts/API_FAST.md)。

要点：

- `/api/novels/<id>/chapters` 拿目录，`/api/chapters/<id>/content?session=...` 拿正文，正文加密，用页面里的 `decryptChapterContent()` 解
- 解密模块是懒加载的，必须先打开过阅读页；chunk 文件名带构建 hash，按能力探测而不是写死
- 全书插图数量可以直接看目录接口的 `imageCount`，不用抓完再数
- 封面在 `GET /api/novels/<id>` 的 `photo_url`

## 说明

- 不要提交或分享你自己的 token、cookies
- 本工具要求用户使用自己的账号登录
- 导出文件会写入你选择的输出目录

## 免责声明

本项目仅供学习研究和个人用途参考。

使用者必须使用自己的账号登录，并自行确保使用行为符合目标网站的服务条款、版权规则及所在地法律法规。请勿使用本工具传播未授权内容、绕过付费访问限制，或分享任何私人认证信息，例如 token、cookies。

作者不提供任何内置账号、token 或受版权保护的小说内容，也不对使用者的滥用行为承担责任。
