"""novalpie.cc 快速抓取（接口 + 解密 + 并发）——不用逐页渲染。

原理（比 GUI 的逐页 Selenium 渲染快 10 倍以上）：
  1. GET /api/novels/<bookId>/chapters            → 章节列表（含 imageCount，无需登录即可读）
  2. 页面里 import('/_nuxt/<hash>.js')            → 拿到 getSessionId / decryptChapterContent / initDecryptor
  3. GET /api/chapters/<id>/content?session=...&show_images=1
     → 正文是加密的（content + iv + tag），用 decryptChapterContent() 解开
  4. 结果写成 progress.json，直接喂给 scripts/novalpie_create_epub.py

用法：
  python scripts/novalpie_api_fast.py --book-id 349951
  python scripts/novalpie_api_fast.py --book-id 349951 --workers 6 --show

输出：
  output/novalpie_<bookId>_progress.json   （completed_ids + chapters_content）

注意：解密必须在本站页面上下文里做（WebCrypto + 站点的 key 接口），所以仍然需要浏览器；
      但正文只走 XHR，不渲染页面，241 章约 30~60 秒。
"""
import argparse
import json
import sys
import time
from pathlib import Path

from selenium.webdriver.support.ui import WebDriverWait

sys.path.insert(0, str(Path(__file__).resolve().parent))
from novalpie_utils import create_driver, load_auth_token, load_cookies, load_local_storage  # noqa: E402

BASE_URL = "https://novalpie.cc"
BASE_DIR = Path(__file__).resolve().parent.parent
OUTPUT_DIR = BASE_DIR / "output"

LIST_SCRIPT = r"""
const bookId = arguments[0];
const done = arguments[arguments.length - 1];
(async () => {
  try {
    const r = await fetch('/api/novels/' + encodeURIComponent(bookId) + '/chapters', { credentials: 'include' });
    const j = await r.json();
    done((j.data || []).map(c => ({ id: c.id, title: c.title, num: c.chapterNumber })));
  } catch (e) { done([]); }
})();
"""

# 一次把「找模块 → 拿 session → 拉列表 → 并发抓正文 → 解密」全做完，结果通过 callback 回传
SCRIPT = r"""
const payload = arguments[0];
const done = arguments[arguments.length - 1];
(async () => {
  try {
    const bookId = String(payload.bookId);
    const base = 'https://novalpie.cc';
    const apiBase = base + '/api';

    // 1) 找带解密能力的 nuxt chunk（hash 会随构建变化，所以按能力探测而不是写死文件名）
    const urls = new Set(
      Array.from(document.querySelectorAll('link[href*="/_nuxt/"], script[src*="/_nuxt/"]'))
        .map(e => e.getAttribute('href') || e.getAttribute('src'))
        .filter(Boolean)
    );
    try {
      performance.getEntriesByType('resource').forEach(r => {
        if (r.name && r.name.indexOf('/_nuxt/') >= 0 && r.name.endsWith('.js')) urls.add(r.name);
      });
    } catch (_) {}
    // 本机构建里解密 chunk 的实际文件名（站点换构建后会变，所以只当兜底候选）
    urls.add('/_nuxt/B0ZzNCml.js');
    const uniqueUrls = Array.from(urls).filter(u => String(u).endsWith('.js') || String(u).indexOf('.js?') > 0);
    let mod = null;
    for (const u of uniqueUrls) {
      try {
        const m = await import(u);
        if (m && m.getSessionId && m.decryptChapterContent) { mod = m; break; }
      } catch (_) { /* 不是这个 chunk */ }
    }
    if (!mod) { done({ ok: false, error: 'decryptor module not found' }); return; }
    if (mod.isDecryptorInitialized && !mod.isDecryptorInitialized()) mod.initDecryptor(apiBase);
    const session = await mod.getSessionId();
    const token = localStorage.getItem('auth_token') || '';

    // 2) 章节列表（由 Python 侧先取好传进来）
    const list = Array.isArray(payload.chapters) ? payload.chapters : [];
    if (!list.length) { done({ ok: false, error: 'empty chapter list' }); return; }

    // 3) 并发抓正文 + 解密
    const CONC = Math.max(1, Math.min(8, Number(payload.workers) || 6));
    const items = [];
    let idx = 0, failed = 0;
    async function one(c) {
      for (let attempt = 0; attempt < 5; attempt++) {
        try {
          const u = apiBase + '/chapters/' + encodeURIComponent(c.id) + '/content'
            + '?session=' + encodeURIComponent(session) + '&show_images=1';
          const r = await fetch(u, {
            credentials: 'include',
            headers: token ? { Authorization: 'Bearer ' + token } : {},
          });
          if (r.status === 429) { await new Promise(x => setTimeout(x, 4000)); continue; }
          const d = await r.json();
          let b = (d && d.data) ? d.data : d;
          if (b && b.encrypted) b = await mod.decryptChapterContent(b);
          items.push({
            id: String(c.id), title: c.title, num: c.num,
            content: (b && (b.content || b.text)) || '',
            images: Array.isArray(b && (b.images || b.image_urls || b.imageList)) ? (b.images || b.image_urls || b.imageList) : [],
          });
          return;
        } catch (e) {
          await new Promise(x => setTimeout(x, 1200));
        }
      }
      failed++;
    }
    async function worker() { while (idx < list.length) { const c = list[idx++]; await one(c); } }
    await Promise.all(Array.from({ length: Math.min(CONC, list.length) }, worker));

    // 4) 书籍元信息（封面等）
    let meta = {};
    try {
      const nr = await fetch(apiBase + '/novels/' + encodeURIComponent(bookId), { credentials: 'include' });
      const nj = await nr.json();
      const nb = (nj && nj.data) ? nj.data : nj;
      meta = { title: nb.title, author: nb.author_name, cover: nb.photo_url, coverTrue: nb.photo_true_url };
    } catch (_) {}

    done({ ok: true, total: list.length, got: items.length, failed, meta, items });
  } catch (err) {
    done({ ok: false, error: String((err && err.message) || err) });
  }
})();
"""


def fetch_book(book_id: str, workers: int = 6, headless: bool = True) -> dict:
    driver = create_driver(
        headless=headless,
        base_url=BASE_URL,
        cookies=load_cookies(),
        auth_token=load_auth_token(),
        local_storage=load_local_storage(),
    )
    try:
        driver.set_script_timeout(900)   # 整本一次跑完，别被 30s 默认值掐断
        driver.get(f"{BASE_URL}/book/{book_id}/")
        WebDriverWait(driver, 25).until(lambda d: d.execute_script("return document.readyState") == "complete")
        time.sleep(1.5)

        # 第一段：先拿章节列表（这样才知道第一章 id）
        chapters = driver.execute_async_script(LIST_SCRIPT, book_id)
        if not chapters:
            return {"ok": False, "error": "empty chapter list"}

        # 第二段：打开第一章，触发阅读器懒加载（解密 chunk 此时才会进 performance）
        driver.get(f"{BASE_URL}/book/{book_id}/{chapters[0]['id']}")
        WebDriverWait(driver, 25).until(lambda d: d.execute_script("return document.readyState") == "complete")
        time.sleep(2.5)

        # 分批跑：单次 async 脚本太久会撞上 driver 的命令超时（默认 120s）
        try:
            driver.command_executor.set_timeout(900)
        except Exception:
            pass

        items, failed, total = [], 0, len(chapters)
        batch_size = 40
        for start in range(0, total, batch_size):
            chunk = chapters[start:start + batch_size]
            res = driver.execute_async_script(SCRIPT, {"bookId": book_id, "workers": workers, "chapters": chunk})
            if not res or not res.get("ok"):
                return {"ok": False, "error": (res or {}).get("error") or "batch failed", "items": items}
            items.extend(res.get("items") or [])
            failed += int(res.get("failed") or 0)
            print(f"  [{min(start + batch_size, total)}/{total}] +{len(res.get('items') or [])} 章", flush=True)
            meta = res.get("meta") or {}

        result = {"ok": True, "total": total, "got": len(items), "failed": failed, "meta": meta, "items": items}
    finally:
        driver.quit()
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--book-id", required=True)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--show", action="store_true", help="显示浏览器窗口")
    args = ap.parse_args()

    t0 = time.time()
    res = fetch_book(args.book_id, args.workers, headless=not args.show)
    if not res or not res.get("ok"):
        print(f"失败: {res.get('error') if res else 'no result'}")
        sys.exit(1)

    items = sorted(res["items"], key=lambda x: x.get("num") or 0)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUTPUT_DIR / f"novalpie_{args.book_id}_progress.json"
    payload = {
        "book_id": args.book_id,
        "meta": res.get("meta") or {},
        "completed_ids": [str(i["id"]) for i in items],
        "chapters_content": [
            {"id": str(i["id"]), "title": i.get("title") or "", "content": i.get("content") or "",
             "images": i.get("images") or [], "order": i.get("num") or 0}
            for i in items
        ],
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    chars = sum(len(i.get("content") or "") for i in items)
    print(f"章节 {len(items)}/{res['total']}  失败 {res.get('failed', 0)}  正文 {chars} 字")
    print(f"耗时 {time.time() - t0:.1f}s → {out}")
    print("下一步生成电子书：python scripts/novalpie_create_epub.py --book-id "
          f"{args.book_id} --title \"{(res.get('meta') or {}).get('title', args.book_id)}\"")


if __name__ == "__main__":
    main()
