## Novelpia 爬虫 GUI v1.0.14

这版针对大量正文图片时偶发下载失败的问题做了加固，同时改进 EPUB 封面写入。

### 更新内容

- 正文图片下载失败会自动重试，最多 5 次
- 支持读取服务器 `Retry-After`，遇到临时限流会按提示等待
- 图片下载并发从 4 降到 3，降低大量图片时的偶发失败率
- 封面下载改用图片检测逻辑，不再固定保存为 `.jpg`
- EPUB 会按真实图片格式写入封面，并把封面页加入阅读顺序
- 日志会显示封面是否写入 EPUB，以及图片下载重试流程入口

### 验证

- `python -m unittest test_gui_session.py`
- `python -m py_compile gui_scraper.py test_gui_session.py scripts\novalpie_utils.py scripts\novalpie_collect_chapters.py scripts\novalpie_scrape_from_json.py scripts\novalpie_create_epub.py`
- 新增测试覆盖图片超时/503 后重试成功
- 新增测试覆盖封面按真实扩展名保存并写入 EPUB

### 使用建议

如果一本书正文图片特别多，导出 EPUB 时看到个别图片失败，可以直接重新点一次“开始爬取”；新版会先自动重试，多数临时网络/CDN 抖动会在同一次导出内恢复。
