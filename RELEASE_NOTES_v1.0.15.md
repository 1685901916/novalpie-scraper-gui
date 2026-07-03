## Novelpia 爬虫 GUI v1.0.15

这版继续加固大量正文图片导出场景。v1.0.14 已经给单张图片加入多次重试，本版再补一层“并发失败后的串行补拉”，用于处理图片 CDN 偶发抖动、短时间限流、并发连接失败等情况。

### 更新内容

- EPUB 图片第一轮并发下载失败后，会在写入 EPUB 前再进行单线程慢速补拉
- 补拉阶段最多尝试 8 次，比普通图片下载更耐心
- 补拉成功后会继续正常写入 EPUB，不再因为第一轮失败直接漏图
- 日志新增 `EPUB 图片补拉`、`EPUB 图片补拉进度`、`EPUB 图片补拉成功`
- README 同步说明图片失败会重试和补拉

### 验证

- `python -m unittest test_gui_session.py`
- `python -m py_compile gui_scraper.py test_gui_session.py scripts\novalpie_utils.py scripts\novalpie_collect_chapters.py scripts\novalpie_scrape_from_json.py scripts\novalpie_create_epub.py`
- 新增测试覆盖“第一轮图片下载失败，补拉成功后仍写入 EPUB”

### 使用建议

如果看到日志里出现 `EPUB 图片补拉`，不是坏事，说明程序已经检测到第一轮下载失败并进入兜底。最终以 `EPUB 图片写入: x/x 处` 为准。
