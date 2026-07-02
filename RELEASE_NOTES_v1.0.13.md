## Novelpia 爬虫 GUI v1.0.13

这版重点修复普通登录后仍认证失败、Token 明明存在但爬取不到正文、正文图片导出不稳定的问题，并把 GUI 简化成小白可用流程。

### 更新内容

- 登录流程只保留“打开普通登录页”和“扫描普通浏览器 Token”
- 扫描到的 Token 会请求站点校验，过期或站点不承认的 Token 不再保存使用
- 点击“开始爬取”会自动准备书页会话，不再需要单独开自动化窗口
- 正文 API 改为分批抓取，日志会持续显示每批进度
- 遇到接口限流会等待重试，失败时停止导出，避免生成缺章文件
- EPUB 正文图片改为先下载独立图片并去重，再写入章节
- 图片类型会根据文件头、响应类型和 URL 后缀自动识别
- README 和 GUI 使用说明同步更新为新流程

### 使用方法

1. 解压 Windows 压缩包
2. 运行 `小说爬虫GUI_v2.exe`
3. 输入书页链接
4. 点“打开普通登录页”，在普通浏览器完成登录和人机验证
5. 回到 GUI 点“扫描普通浏览器 Token”
6. 提示 Token 已通过网站校验后，点“开始爬取”

### 验证

- `python -m unittest test_gui_session.py`
- `python -m py_compile gui_scraper.py test_gui_session.py scripts\novalpie_utils.py scripts\novalpie_collect_chapters.py scripts\novalpie_scrape_from_json.py scripts\novalpie_create_epub.py`
- 用现有章节 JSON 重建 EPUB，20 个正文图片全部写入，失败 0 个
- PyInstaller 重新打包并启动新版 exe 做烟测

### 免责声明

本工具要求用户使用自己的账号登录，并且只能在符合目标网站条款、版权规则及适用法律法规的前提下使用。请勿分享 token、cookies 或导出的未授权内容。
