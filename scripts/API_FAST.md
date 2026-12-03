# 快速模式：接口 + 解密 + 并发（比逐页渲染快 10 倍以上）

GUI 默认走 Selenium 逐页渲染：每章要开页面、等 Nuxt hydration、再从 DOM 里抠正文。
实测 241 章要十几分钟。

快速模式不渲染页面，直接吃站点自己的接口：

| 步骤 | 接口 | 说明 |
|---|---|---|
| 章节列表 | `GET /api/novels/<bookId>/chapters` | 返回 id / chapterNumber / title / wordCount / **imageCount**，不需要 token |
| 正式会话 | 页面内 `getSessionId()` | 由站点 nuxt chunk 提供 |
| 章节正文 | `GET /api/chapters/<id>/content?session=<sid>&show_images=1` | 返回 `content` + `iv` + `tag` + `encrypted: true` |
| 解密 | 页面内 `decryptChapterContent(body)` | WebCrypto，必须在本站页面上下文里跑 |

同一份数据，**241 章 / 68.7 万字 实测 33 秒**跑完（6 并发）。

## 用法

```powershell
# 1) 抓数据（需要先在本机浏览器登录过 novalpie.cc，并用 --show 让 cookie/token 生效）
python scripts\novalpie_api_fast.py --book-id 349951
python scripts\novalpie_api_fast.py --book-id 349951 --workers 6 --show

# 2) 生成电子书（读上一步的 progress.json）
python scripts\novalpie_create_epub.py --book-id 349951 --title "书名"
```

输出：`output/novalpie_<bookId>_progress.json`
结构：`{ book_id, meta{title,author,cover}, completed_ids[], chapters_content[{id,title,content,images,order}] }`
正文里的插图保留为 `<img src="...">` 标签，位置不变，`novalpie_create_epub.py` 会下载并嵌入 EPUB。

## 两个实现

| 文件 | 场景 | 依赖 | 实测状态 |
|---|---|---|---|
| `scripts/grab_via_edge_control.ps1` | 复用**已登录的 Edge**（不开新浏览器、不新 profile） | 本机 edge-control 常驻服务 | ✅ 241 章 / 68.7 万字 / 33 秒 |
| `scripts/novalpie_api_fast.py` | 通用（Windows / macOS / Linux） | selenium + 浏览器 | ⚠️ 实验性，见下方「登录态」 |

### 登录态是硬门槛（踩坑记录）

正文接口 `/api/chapters/<id>/content` **需要完整登录会话**，只有 localStorage 的 `auth_token` 不够：

- 用真实 Edge（带站点 session cookie）→ `200`，正文正常解密
- 用 Selenium 全新 profile + 注入 `auth_token` → **`403 {success:false, message:...}`**，正文拿不到
- 目录接口 `/api/novels/<id>/chapters` 不需要登录，所以「能列出 241 章但正文 403」是正常现象，不是接口变了

所以 Python 版目前只适合「已经能把完整 cookie 喂进去」的场景；本机最省事的是 `grab_via_edge_control.ps1`，
或者先用 GUI 的「扫描普通浏览器 Token + 复制 cookie」走一遍。

两者产出的 JSON 结构一致，都能直接喂 `novalpie_create_epub.py`。

## 实现要点（踩过的坑）

1. **解密 chunk 文件名带构建 hash**（本机是 `/_nuxt/B0ZzNCml.js`），站点重新部署就会变。
   所以探测顺序是：DOM 链接 → `performance.getEntriesByType('resource')` → 已知文件名兜底，
   按「导出的模块里有没有 `getSessionId` + `decryptChapterContent`」判断，而不是写死文件名。
2. **解密模块是懒加载的**：必须先进过一次阅读页（`/book/<id>/<chapterId>`）才会加载，
   只停在详情页会报 `decryptor module not found`。
3. **正文是加密的**：`content` 字段只是密文，`iv` / `tag` 齐全，必须过 `decryptChapterContent`。
   解密后的正文是 HTML 片段，`<img>` 标签里就是插图地址。
4. **并发上限**：站点对同一会话有速率限制，命中 429 要退避重试。6 并发实测稳定；
   GUI 里把它限制在 4，这里默认 6，跑不动就降。
5. **图片**：全书图片数量可以直接看章节列表的 `imageCount` 字段，不用先抓再数。
   例：`349951` 全书 241 章只有 2 章带图（第 1、第 67 章）。
6. **封面在书籍接口里**：`GET /api/novels/<id>` → `photo_url`（`photo_true_url` 是同一张的另一种尺寸），
   不要拿正文第一张图当封面。
