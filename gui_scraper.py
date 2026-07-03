import json
import queue
import base64
import os
import re
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import urlparse

import requests
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

from bs4 import BeautifulSoup
from ebooklib import epub
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

if getattr(sys, 'frozen', False):
    ROOT_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, '_MEIPASS', ROOT_DIR))
else:
    ROOT_DIR = Path(__file__).resolve().parent
    RESOURCE_DIR = ROOT_DIR
DEFAULT_OUTPUT_DIR = ROOT_DIR / 'output'
DEFAULT_OUTPUT_DIR.mkdir(exist_ok=True)
SCRIPTS_DIR = RESOURCE_DIR / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from novalpie_utils import create_driver as create_novalpie_driver
from novalpie_utils import load_auth_token as load_novalpie_auth_token
from novalpie_utils import load_cookies as load_novalpie_cookies
from novalpie_utils import load_local_storage as load_novalpie_local_storage
from novalpie_utils import normalize_text as normalize_novalpie_text

AUTH_TOKEN_FILE = ROOT_DIR / 'novalpie_auth_token.txt'
COOKIE_FILE = ROOT_DIR / 'novalpie_cookies.json'
USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0'
JWT_BYTES_RE = re.compile(rb'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+')
BROWSER_STORAGE_SUFFIXES = {'.log', '.ldb'}
BROWSER_STORAGE_MAX_BYTES = 8 * 1024 * 1024
AUTH_CHECK_PATH = '/api/users/me'
IMAGE_DOWNLOAD_MAX_ATTEMPTS = 5
IMAGE_DOWNLOAD_RECOVERY_ATTEMPTS = 8
IMAGE_DOWNLOAD_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0)
IMAGE_DOWNLOAD_WORKERS = 3
NON_RETRYABLE_IMAGE_STATUS_CODES = {400, 401, 403, 404, 410}

def save_auth_token_value(raw_token: str, path: Path = AUTH_TOKEN_FILE) -> str:
    token = (raw_token or '').strip()
    if not token:
        raise ValueError('Token 为空。请先在普通浏览器登录 novalpie，再复制 auth_token。')
    path.write_text(token, encoding='utf-8')
    return token

def load_valid_auth_token(path: Path = AUTH_TOKEN_FILE) -> str:
    try:
        token = path.read_text(encoding='utf-8').strip() if path.exists() else load_novalpie_auth_token()
    except Exception:
        token = load_novalpie_auth_token()
    if not token or is_auth_token_expired(token):
        return ''
    return token

@dataclass
class BrowserTokenCandidate:
    token: str
    mtime: float
    expires_at: Optional[int]

def auth_token_expires_at(token: str) -> Optional[int]:
    parts = (token or '').strip().split('.')
    if len(parts) < 2:
        return None
    try:
        payload = parts[1] + ('=' * (-len(parts[1]) % 4))
        data = json.loads(base64.urlsafe_b64decode(payload.encode('ascii')))
    except Exception:
        return None
    try:
        return int(data.get('exp'))
    except Exception:
        return None

def is_auth_token_expired(token: str, skew_seconds: int = 60) -> bool:
    expires_at = auth_token_expires_at(token)
    return expires_at is not None and expires_at <= int(time.time()) + skew_seconds

def is_auth_token_accepted_by_site(token: str, base_url: str = 'https://novalpie.cc', timeout: int = 10) -> bool:
    token = (token or '').strip()
    if not token or is_auth_token_expired(token):
        return False
    try:
        response = requests.get(
            base_url.rstrip('/') + AUTH_CHECK_PATH,
            headers={
                'User-Agent': USER_AGENT,
                'Referer': base_url.rstrip('/') + '/',
                'Authorization': f'Bearer {token}',
            },
            timeout=timeout,
        )
        if response.status_code != 200:
            return False
        data = response.json()
        return bool(isinstance(data, dict) and (data.get('success') or data.get('id') or data.get('username')))
    except Exception:
        return False

def load_accepted_auth_token(path: Path = AUTH_TOKEN_FILE, base_url: str = 'https://novalpie.cc') -> str:
    token = load_valid_auth_token(path)
    if token and is_auth_token_accepted_by_site(token, base_url=base_url):
        return token
    return ''

def _default_browser_profile_roots() -> List[Path]:
    local = Path(os.environ.get('LOCALAPPDATA') or '')
    roaming = Path(os.environ.get('APPDATA') or '')
    roots = []
    if str(local):
        roots.extend([
            local / 'Microsoft' / 'Edge' / 'User Data',
            local / 'Google' / 'Chrome' / 'User Data',
            local / 'BraveSoftware' / 'Brave-Browser' / 'User Data',
            local / 'Vivaldi' / 'User Data',
        ])
    if str(roaming):
        roots.extend([
            roaming / 'Opera Software' / 'Opera Stable',
            roaming / 'Opera Software' / 'Opera GX Stable',
        ])
    return roots

def _iter_browser_leveldb_dirs(profile_roots: Optional[List[Path]] = None):
    for root in profile_roots or _default_browser_profile_roots():
        root = Path(root)
        if not root.exists():
            continue
        if root.name.lower() == 'leveldb':
            yield root
            continue
        direct = root / 'Local Storage' / 'leveldb'
        if direct.exists():
            yield direct
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir():
                continue
            leveldb = child / 'Local Storage' / 'leveldb'
            if leveldb.exists():
                yield leveldb

def find_auth_token_in_browser_profiles(profile_roots: Optional[List[Path]] = None, require_accepted: bool = False, base_url: str = 'https://novalpie.cc') -> str:
    candidates: List[BrowserTokenCandidate] = []
    seen = set()
    for leveldb in _iter_browser_leveldb_dirs(profile_roots):
        try:
            files = list(leveldb.iterdir())
        except OSError:
            continue
        for file_path in files:
            if file_path.suffix.lower() not in BROWSER_STORAGE_SUFFIXES:
                continue
            try:
                stat = file_path.stat()
                if stat.st_size > BROWSER_STORAGE_MAX_BYTES:
                    continue
                data = file_path.read_bytes()
            except OSError:
                continue
            lowered = data.lower()
            if b'novalpie.cc' not in lowered or b'auth_token' not in lowered:
                continue
            for match in JWT_BYTES_RE.finditer(data):
                token = match.group(0).decode('ascii', errors='ignore').strip()
                if token in seen:
                    continue
                seen.add(token)
                candidates.append(BrowserTokenCandidate(
                    token=token,
                    mtime=stat.st_mtime,
                    expires_at=auth_token_expires_at(token),
                ))
    if not candidates:
        return ''
    valid = [candidate for candidate in candidates if not is_auth_token_expired(candidate.token)]
    if require_accepted:
        accepted = [candidate for candidate in valid if is_auth_token_accepted_by_site(candidate.token, base_url=base_url)]
        if not accepted:
            return ''
        pool = accepted
    else:
        pool = valid or candidates
    pool.sort(key=lambda candidate: (candidate.expires_at or 0, candidate.mtime), reverse=True)
    return pool[0].token

def import_browser_auth_token(profile_roots: Optional[List[Path]] = None, path: Path = AUTH_TOKEN_FILE, require_accepted: bool = False, base_url: str = 'https://novalpie.cc') -> str:
    token = find_auth_token_in_browser_profiles(profile_roots, require_accepted=require_accepted, base_url=base_url)
    if not token:
        if require_accepted:
            raise ValueError('未在普通浏览器里找到网站承认的 novalpie token。请先在普通浏览器登录成功，再点“扫描普通浏览器 Token”。')
        raise ValueError('未在普通浏览器里找到 novalpie token。请先完成普通浏览器登录。')
    if is_auth_token_expired(token):
        raise ValueError('普通浏览器里的 novalpie token 已过期。请重新登录后再试。')
    if require_accepted and not is_auth_token_accepted_by_site(token, base_url=base_url):
        raise ValueError('找到的 Token 没被网站承认。请在普通浏览器重新登录后再扫描。')
    return save_auth_token_value(token, path)

def resolve_auth_token_for_gui(profile_roots: Optional[List[Path]] = None, path: Path = AUTH_TOKEN_FILE, base_url: str = 'https://novalpie.cc') -> str:
    token = load_accepted_auth_token(path, base_url=base_url)
    if token:
        return token
    return import_browser_auth_token(profile_roots, path, require_accepted=True, base_url=base_url)

@dataclass
class SiteContext:
    base_url: str
    detail_url: str
    novel_id: str

class NovalpieSession:
    def __init__(self, log: Callable[[str], None]):
        self.log = log
        self.driver = None

    def parse_context(self, detail_url: str) -> SiteContext:
        parsed = urlparse(detail_url.strip())
        if not parsed.scheme or not parsed.netloc:
            raise ValueError('请输入完整书页链接，例如 https://novalpie.cc/book/6/')
        if 'novalpie.cc' not in parsed.netloc.lower():
            raise ValueError('当前 GUI 先支持 novalpie.cc')
        match = re.search(r'/book/(\d+)', parsed.path)
        if not match:
            raise ValueError('书页链接格式应为 https://novalpie.cc/book/书籍ID/')
        novel_id = match.group(1)
        base_url = f'{parsed.scheme}://{parsed.netloc}'
        return SiteContext(base_url=base_url, detail_url=f'{base_url}/book/{novel_id}/', novel_id=novel_id)

    def open_browser(self, detail_url: str) -> None:
        context = self.parse_context(detail_url)
        auth_token = resolve_auth_token_for_gui(base_url=context.base_url)
        if not auth_token:
            raise RuntimeError('没有网站承认的 Token。请先点“打开普通登录页”完成登录，再点“扫描普通浏览器 Token”。')
        self.close()
        self.driver = create_novalpie_driver(
            headless=False,
            base_url=context.base_url,
            cookies=load_novalpie_cookies(),
            auth_token=auth_token,
            local_storage=load_novalpie_local_storage(),
        )
        self.driver.get(context.detail_url)
        try:
            time.sleep(1.0)
            current_url = self.driver.current_url or ''
            html = self.driver.page_source[:6000]
            if '/login' in current_url or 'Turnstile' in html or '人机验证失败' in html or '验证失败' in html:
                self.close()
                raise RuntimeError('当前 Token 没被站点接受。请点“打开普通登录页”重新登录，再点“扫描普通浏览器 Token”。')
        except RuntimeError:
            raise
        except Exception:
            pass
        self.log('已打开 novalpie 浏览器。')
        self.log('已使用本地 token 进入书页。不要在自动化窗口里登录。')

    def ensure_browser(self, detail_url: str) -> None:
        if self.driver is None:
            self.open_browser(detail_url)

    def close(self) -> None:
        if self.driver:
            try:
                self.driver.quit()
            except Exception:
                pass
            self.driver = None

    def get_token_from_browser(self) -> str:
        if self.driver is None:
            return ''
        try:
            token = self.driver.execute_script("return localStorage.getItem('auth_token') || '';")
            return (token or '').strip()
        except Exception:
            return ''

    def sync_token_to_file(self) -> str:
        token = self.get_token_from_browser()
        if token:
            save_auth_token_value(token)
            self.log(f'已同步 token 到 {AUTH_TOKEN_FILE}')
        return token

    def save_cookies(self) -> int:
        if self.driver is None:
            return 0
        try:
            cookies = self.driver.get_cookies()
            COOKIE_FILE.write_text(json.dumps(cookies, ensure_ascii=False, indent=2), encoding='utf-8')
            self.log(f'已保存 cookies 到 {COOKIE_FILE}')
            return len(cookies)
        except Exception:
            return 0

    def _is_current_book_page(self, driver, context: SiteContext) -> bool:
        try:
            parsed = urlparse(driver.current_url or '')
        except Exception:
            return False
        expected_host = urlparse(context.base_url).netloc.lower()
        book_path = rf'/book/{re.escape(context.novel_id)}(?:/|$)'
        return parsed.netloc.lower() == expected_host and re.search(book_path, parsed.path) is not None

    def _is_login_page(self, driver) -> bool:
        try:
            return '/login' in (driver.current_url or '')
        except Exception:
            return False

    def _page_shell_loaded(self, html: str) -> bool:
        html = (html or '').strip().lower()
        return '<body' in html or '<main' in html or len(html) > 500

    def _navigate_to_detail_once_if_needed(self, driver, context: SiteContext, already_requested: bool) -> bool:
        if already_requested or self._is_current_book_page(driver, context) or self._is_login_page(driver):
            return already_requested
        try:
            driver.get(context.detail_url)
            return True
        except Exception:
            return already_requested

    def wait_until_ready(self, detail_url: str, progress: Callable[[str], None]) -> SiteContext:
        context = self.parse_context(detail_url)
        self.ensure_browser(detail_url)
        driver = self.driver
        if driver is None:
            raise RuntimeError('浏览器未启动。')
        deadline = time.time() + 120
        detail_requested = self._navigate_to_detail_once_if_needed(driver, context, False)
        while time.time() < deadline:
            chapter_buttons_ready = False
            try:
                WebDriverWait(driver, 5).until(EC.presence_of_element_located((By.CSS_SELECTOR, 'button[data-chapter-id]')))
                chapter_buttons_ready = True
            except TimeoutException:
                pass
            html = driver.page_source[:6000]
            if chapter_buttons_ready:
                progress('已进入书页，章节按钮可见。')
                self.sync_token_to_file()
                self.save_cookies()
                return context
            if '/login' in driver.current_url:
                detail_requested = False
                progress('当前还在登录页。请先在浏览器里登录。')
            elif 'Turnstile' in html or 'Cloudflare' in html or '验证失败' in html:
                progress('命中验证码。请先在浏览器窗口里手动处理。')
            elif self._is_current_book_page(driver, context) and self._page_shell_loaded(html):
                progress('已进入书页，未等到目录按钮，继续尝试目录接口。')
                self.sync_token_to_file()
                self.save_cookies()
                return context
            elif not self._is_current_book_page(driver, context):
                detail_requested = self._navigate_to_detail_once_if_needed(driver, context, detail_requested)
                progress('等待登录完成并跳回书页...')
            else:
                progress('等待书页与目录加载...')
            time.sleep(2)
        raise TimeoutError('等待书页超时。请确认已登录并进入书本详情页。')

class NovalpieScraper:
    def __init__(self, session: NovalpieSession, log: Callable[[str], None]):
        self.session = session
        self.log = log

    def scrape(self, detail_url: str, output_dir: Path, export_txt: bool, export_epub: bool, export_json: bool, workers: int, delay: float, expected_chapters: int, progress: Callable[[str], None]) -> List[Path]:
        context = self.session.wait_until_ready(detail_url, progress)
        driver = self.session.driver
        if driver is None:
            raise RuntimeError('浏览器未初始化。')
        title = self._extract_book_title(driver, context)
        progress(f'书名: {title}')
        page_expected = self._extract_expected_count(driver)
        if page_expected > 0:
            progress(f'页面显示章节数: {page_expected}')
        if expected_chapters <= 0:
            expected_chapters = page_expected
        if expected_chapters > 0:
            progress(f'目标章节数: {expected_chapters}')
        cover_url = self._extract_cover_url(driver)
        if cover_url:
            progress(f'检测到封面地址: {cover_url}')
        chapters = self._collect_chapters(driver, context, expected_chapters, progress)
        if not chapters:
            raise RuntimeError('没有抓到目录。')
        if expected_chapters > 0 and len(chapters) < expected_chapters:
            raise RuntimeError(f'目录不完整，只抓到 {len(chapters)}/{expected_chapters} 章，已停止正文抓取。')
        progress(f'开始抓取正文，共 {len(chapters)} 章，线程数 {workers}')
        contents = self._fetch_all_chapters(context, chapters, workers, delay, progress)
        if not contents:
            raise RuntimeError('没有抓到正文内容。')
        if len(contents) < len(chapters):
            raise RuntimeError(f'正文抓取不完整，只抓到 {len(contents)}/{len(chapters)} 章，已停止导出。')
        image_count = sum(len(chapter.get('images') or []) for chapter in contents)
        progress(f'正文图片检测: {image_count} 处')
        output_dir.mkdir(parents=True, exist_ok=True)
        safe_title = self._safe_filename(title)
        saved_paths = []
        cover_path = None
        if cover_url:
            downloaded_cover = self._download_image_content(cover_url, referer=context.detail_url)
            if downloaded_cover:
                cover_content, _cover_media_type, cover_extension = downloaded_cover
                cover_path = output_dir / f'{safe_title}_cover.{cover_extension}'
                cover_path.write_bytes(cover_content)
                saved_paths.append(cover_path)
                progress(f'封面下载完成: {cover_path.name}')
            else:
                progress('封面下载失败：EPUB 将不写入封面。')
        if export_txt:
            txt_path = output_dir / f'{safe_title}.txt'
            self._save_txt(title, contents, txt_path)
            saved_paths.append(txt_path)
        if export_epub:
            epub_path = output_dir / f'{safe_title}.epub'
            image_stats = self._save_epub(title, contents, epub_path, cover_path, progress=progress)
            if image_stats['expected']:
                progress(
                    f"EPUB 图片写入: {image_stats['linked']}/{image_stats['expected']} 处，"
                    f"独立图片 {image_stats['assets']} 个"
                )
            saved_paths.append(epub_path)
        if export_json:
            json_path = output_dir / f'{safe_title}_chapters.json'
            json_path.write_text(json.dumps({'book_id': context.novel_id, 'title': title, 'chapters': contents}, ensure_ascii=False, indent=2), encoding='utf-8')
            saved_paths.append(json_path)
        return saved_paths

    def _extract_book_title(self, driver, context: SiteContext) -> str:
        for selector in ['h1.text-xl', 'h1', "meta[property='og:title']", 'title']:
            try:
                if selector.startswith('meta'):
                    value = driver.execute_script("const el=document.querySelector(arguments[0]); return el ? (el.content || '') : '';", selector)
                    text = (value or '').strip()
                else:
                    text = (driver.find_element(By.CSS_SELECTOR, selector).text or '').strip()
                if text:
                    return text.replace(' - 书本详情', '').strip()
            except Exception:
                continue
        return f'novalpie_{context.novel_id}'

    def _extract_expected_count(self, driver) -> int:
        try:
            text = driver.find_element(By.TAG_NAME, 'body').text
        except Exception:
            return 0
        for pattern in [r'章节\s*(\d+)\s*章', r'共\s*(\d+)\s*章', r'(\d+)\s*章']:
            match = re.search(pattern, text)
            if match:
                try:
                    value = int(match.group(1))
                    if value > 0:
                        return value
                except Exception:
                    pass
        return 0

    def _find_cover_element(self, driver):
        for selector in ['main .card button img', 'main .card img.w-full', 'main .card img']:
            try:
                elements = driver.find_elements(By.CSS_SELECTOR, selector)
            except Exception:
                continue
            for element in elements:
                try:
                    w = int(element.get_attribute('naturalWidth') or 0)
                    h = int(element.get_attribute('naturalHeight') or 0)
                    if w >= 150 and h >= 200:
                        return element
                except Exception:
                    continue
        return None

    def _extract_cover_url(self, driver) -> str:
        element = self._find_cover_element(driver)
        if element is None:
            return ''
        for attr in ['currentSrc', 'src', 'data-src']:
            try:
                value = driver.execute_script("const el=arguments[0]; const attr=arguments[1]; if (attr==='currentSrc') return el.currentSrc || ''; return el.getAttribute(attr) || '';", element, attr)
            except Exception:
                value = ''
            value = (value or '').strip()
            if value and not value.startswith('blob:') and not value.startswith('data:'):
                return value
        return ''

    def _click_catalog_tab(self, driver) -> None:
        for element in driver.find_elements(By.TAG_NAME, 'button'):
            text = (element.text or '').strip()
            if text.startswith('目录') or '目录' in text:
                try:
                    driver.execute_script('arguments[0].click();', element)
                    return
                except Exception:
                    continue

    def _click_expand_button(self, driver) -> None:
        script = """
        const nodes = Array.from(document.querySelectorAll('button, a, span, div'));
        for (const node of nodes) {
            const text = (node.textContent || '').trim();
            if (text === '更多' || text === 'More' || text.includes('展开')) {
                node.click();
                return true;
            }
        }
        return false;
        """
        try:
            driver.execute_script(script)
        except Exception:
            pass

    def _scroll_catalog(self, driver, strong: bool) -> None:
        step = 1500 if strong else 800
        script = """
        const step = arguments[0];
        const scroller = document.querySelector('.vue-recycle-scroller');
        if (scroller) {
            scroller.scrollTop += step;
            scroller.dispatchEvent(new Event('scroll', { bubbles: true }));
            scroller.dispatchEvent(new WheelEvent('wheel', { deltaY: step, bubbles: true }));
            return true;
        }
        const buttons = document.querySelectorAll('button[data-chapter-id]');
        if (buttons.length) buttons[buttons.length - 1].scrollIntoView({ block: 'end' });
        window.scrollBy(0, step);
        return false;
        """
        try:
            driver.execute_script(script, step)
            if strong:
                driver.execute_script('window.scrollBy(0, -120);')
        except Exception:
            pass

    def _extract_chapter_title_from_button(self, button, fallback_index: int) -> str:
        try:
            title = (button.find_element(By.CSS_SELECTOR, '.font-medium').text or '').strip()
            if title:
                return title
        except Exception:
            pass
        for line in [(x or '').strip() for x in (button.text or '').splitlines()]:
            if line and not line.startswith('第'):
                return line
        return f'第{fallback_index}章'

    def _clean_chapter_title(self, title: str) -> str:
        title = (title or '').strip()
        if not title:
            return ''
        title = re.sub(r'^\d+\.\s*', '', title).strip()
        title = re.sub(r'^第\s*\d+\s*章\s*', '', title).strip()
        return title

    def _format_chapter_title(self, chapter_number: int, title: str) -> str:
        cleaned = self._clean_chapter_title(title)
        if cleaned == '序章':
            return cleaned
        if chapter_number > 0:
            return f'第{chapter_number}章 {cleaned or "未命名章节"}'.strip()
        return cleaned or '未命名章节'

    def _build_request_headers(self) -> Dict[str, str]:
        headers = {'User-Agent': USER_AGENT, 'Referer': 'https://novalpie.cc/'}
        token = load_novalpie_auth_token().strip()
        if token:
            headers['Authorization'] = f'Bearer {token}'
        return headers

    def _normalize_api_chapters(self, raw, context: SiteContext) -> List[Dict[str, str]]:
        items = []
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, dict):
            if isinstance(raw.get('data'), list):
                items = raw['data']
            elif raw.get('success'):
                numeric_keys = [key for key in raw.keys() if str(key).isdigit()]
                if numeric_keys:
                    items = [raw[key] for key in sorted(numeric_keys, key=lambda value: int(value))]
        chapters = []
        for fallback_order, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                continue
            chapter_id = str(item.get('id') or '').strip()
            if not chapter_id:
                continue
            chapter_number = item.get('chapterNumber') or item.get('chapter_number') or fallback_order
            title = (item.get('title') or '').strip()
            try:
                chapter_number = int(chapter_number)
            except Exception:
                chapter_number = fallback_order
            try:
                order = max(0, int(chapter_number) - 1)
            except Exception:
                order = fallback_order - 1
            chapters.append(
                {
                    'id': chapter_id,
                    'title': self._format_chapter_title(chapter_number, title),
                    'raw_title': title,
                    'chapter_number': chapter_number,
                    'order': order,
                    'url': f'{context.base_url}/book/{context.novel_id}/{chapter_id}',
                }
            )
        chapters.sort(key=lambda item: (item['order'], int(item['id'])))
        return chapters

    def _collect_chapters_via_browser_fetch(self, context: SiteContext) -> List[Dict[str, str]]:
        driver = self.session.driver
        if driver is None:
            return []
        try:
            result = driver.execute_async_script(
                """
                const url = arguments[0];
                const done = arguments[arguments.length - 1];
                fetch(url, { credentials: 'include' })
                  .then(async (resp) => {
                    const text = await resp.text();
                    done({ ok: resp.ok, text });
                  })
                  .catch((error) => done({ ok: false, text: String(error || '') }));
                """,
                f'{context.base_url}/api/novels/{context.novel_id}/chapters',
            )
            if not result or not result.get('ok'):
                return []
            return self._normalize_api_chapters(json.loads(result.get('text') or '[]'), context)
        except Exception:
            return []

    def _collect_chapters_via_api(self, context: SiteContext, progress: Callable[[str], None]) -> List[Dict[str, str]]:
        url = f'{context.base_url}/api/novels/{context.novel_id}/chapters'
        last_error = ''
        for attempt in range(1, 4):
            try:
                response = requests.get(
                    url,
                    headers=self._build_request_headers(),
                    cookies=load_novalpie_cookies(),
                    timeout=25,
                )
                response.raise_for_status()
                chapters = self._normalize_api_chapters(response.json(), context)
                if chapters:
                    return chapters
                last_error = '接口返回为空'
            except Exception as exc:
                last_error = str(exc)
                progress(f'目录接口尝试 {attempt}/3 失败: {last_error}')
                time.sleep(1.2 * attempt)
        browser_chapters = self._collect_chapters_via_browser_fetch(context)
        if browser_chapters:
            return browser_chapters
        if last_error:
            progress(f'目录接口最终失败，改用页面滚动兜底: {last_error}')
        return []

    def _collect_chapters(self, driver, context: SiteContext, expected_chapters: int, progress: Callable[[str], None]) -> List[Dict[str, str]]:
        api_chapters = self._collect_chapters_via_api(context, progress)
        if api_chapters:
            if expected_chapters > 0:
                progress(f'目录接口返回: {len(api_chapters)}/{expected_chapters} 章')
            else:
                progress(f'目录接口返回: {len(api_chapters)} 章')
            if expected_chapters <= 0 or len(api_chapters) >= expected_chapters:
                return api_chapters
            progress('目录接口数量不足，回退到页面滚动补抓。')

        driver.get(context.detail_url)
        time.sleep(1.5)
        self._click_catalog_tab(driver)
        time.sleep(1)
        self._click_expand_button(driver)
        time.sleep(1)
        all_chapters = {}
        last_count = 0
        no_change = 0
        order = 0
        max_stale = 120 if expected_chapters > 0 else 40
        for index in range(1000):
            buttons = driver.find_elements(By.CSS_SELECTOR, 'button[data-chapter-id]')
            for button in buttons:
                chapter_id = (button.get_attribute('data-chapter-id') or '').strip()
                if not chapter_id or chapter_id in all_chapters:
                    continue
                all_chapters[chapter_id] = {
                    'id': chapter_id,
                    'title': self._extract_chapter_title_from_button(button, order + 1),
                    'order': order,
                    'url': f'{context.base_url}/book/{context.novel_id}/{chapter_id}',
                }
                order += 1
            count = len(all_chapters)
            if index % 10 == 0:
                if expected_chapters > 0:
                    progress(f'收集目录: {count}/{expected_chapters} 章')
                else:
                    progress(f'收集目录: {count} 章')
            if expected_chapters > 0 and count >= expected_chapters:
                break
            if count == last_count:
                no_change += 1
            else:
                no_change = 0
                last_count = count
            if no_change >= max_stale:
                break
            self._scroll_catalog(driver, strong=(expected_chapters > 0 and count < expected_chapters and no_change > 20))
            time.sleep(0.2)
        chapters = list(all_chapters.values())
        chapters.sort(key=lambda item: item['order'])
        if expected_chapters > 0:
            progress(f'目录收集完成: {len(chapters)}/{expected_chapters} 章')
        else:
            progress(f'目录收集完成: {len(chapters)} 章')
        return chapters

    def _normalize_browser_api_chapter(self, context: SiteContext, item: Dict[str, object]) -> Optional[Dict[str, object]]:
        api_result = item.get('apiResult')
        if api_result is None and item.get('content'):
            api_result = item
        if api_result is None:
            return None

        title = str(item.get('title') or '未命名章节')
        raw_title = str(item.get('raw_title') or '')
        content = ''
        images = []

        if isinstance(api_result, str):
            content = api_result
        elif isinstance(api_result, dict):
            title = str(api_result.get('title') or api_result.get('chapterTitle') or title)
            raw_title = str(api_result.get('raw_title') or api_result.get('rawTitle') or raw_title)
            value = api_result.get('content') or api_result.get('text') or api_result.get('body') or api_result.get('html') or ''
            if isinstance(value, list):
                content = '\n'.join(str(part) for part in value if part is not None)
            else:
                content = str(value or '')
            raw_images = api_result.get('images') or api_result.get('imageUrls') or api_result.get('image_urls') or []
            if isinstance(raw_images, list):
                for image_index, image in enumerate(raw_images, start=1):
                    if isinstance(image, dict):
                        image_url = str(image.get('url') or image.get('src') or image.get('imageUrl') or '').strip()
                    else:
                        image_url = str(image or '').strip()
                    if not image_url or image_url.startswith('blob:') or image_url.startswith('data:'):
                        continue
                    if image_url.startswith('//'):
                        image_url = 'https:' + image_url
                    elif image_url.startswith('/'):
                        image_url = context.base_url + image_url
                    placeholder = f"[IMAGE_{item.get('id')}_{image_index}]"
                    images.append({'url': image_url, 'placeholder': placeholder})

        if '<' in content and '>' in content:
            soup = BeautifulSoup(content, 'lxml')
            for br in soup.find_all('br'):
                br.replace_with('\n')
            for image_index, node in enumerate(soup.select('img'), start=len(images) + 1):
                image_url = ''
                for attr in ['src', 'data-src', 'data-original']:
                    value = (node.get(attr) or '').strip()
                    if value:
                        image_url = value
                        break
                if image_url and not image_url.startswith(('blob:', 'data:')):
                    if image_url.startswith('//'):
                        image_url = 'https:' + image_url
                    elif image_url.startswith('/'):
                        image_url = context.base_url + image_url
                    placeholder = f"[IMAGE_{item.get('id')}_{image_index}]"
                    images.append({'url': image_url, 'placeholder': placeholder})
                    node.replace_with(f'\n{placeholder}\n')
            content = soup.get_text()

        content = normalize_novalpie_text(content)
        if not content:
            return None

        return {
            'id': str(item.get('id') or ''),
            'title': title,
            'raw_title': raw_title,
            'chapter_number': item.get('chapter_number') or item.get('chapterNumber') or 0,
            'content': content,
            'images': images,
            'order': int(item.get('order') or 0),
            'url': str(item.get('url') or f"{context.base_url}/book/{context.novel_id}/{item.get('id') or ''}"),
        }

    def _fetch_all_chapters_via_browser_api(self, context: SiteContext, chapters: List[Dict[str, str]], workers: int, delay: float, progress: Callable[[str], None]) -> List[Dict[str, object]]:
        driver = self.session.driver
        if driver is None:
            return []
        try:
            requested_delay_ms = int(max(0.0, float(delay or 0.0)) * 1000)
        except Exception:
            requested_delay_ms = 0
        base_delay_ms = max(120, min(5000, requested_delay_ms))
        jitter_ms = max(500, min(5000, int(base_delay_ms * 1.5)))
        concurrency = max(1, min(4, int(workers or 1)))
        base_payload = {
            'apiBase': f'{context.base_url}/api',
            'authToken': load_novalpie_auth_token(),
            'concurrency': concurrency,
            'showImages': True,
            'baseDelayMs': base_delay_ms,
            'jitterMs': jitter_ms,
            'requestTimeoutMs': 45000,
            'retryBackoffMs': [15000, 30000, 60000, 90000],
        }
        browser_api_script = """
            const payload = arguments[0];
            const done = arguments[arguments.length - 1];
            (async () => {
              try {
                const apiBase = String(payload.apiBase || '').replace(/\\/+$/, '');
                const chapters = Array.isArray(payload.chapters) ? payload.chapters : [];
                const token = String(payload.authToken || localStorage.getItem('auth_token') || '');
                if (token) localStorage.setItem('auth_token', token);
                const mod = await import('/_nuxt/B0ZzNCml.js');
                if (!mod.isDecryptorInitialized()) mod.initDecryptor(apiBase);
                const session = await mod.getSessionId();
                const concurrency = Math.max(1, Math.min(4, Number(payload.concurrency || 4)));
                const baseDelayMs = Math.max(0, Number(payload.baseDelayMs || 0));
                const jitterMs = Math.max(0, Number(payload.jitterMs || 0));
                const requestTimeoutMs = Math.max(10000, Number(payload.requestTimeoutMs || 45000));
                const retryBackoffMs = Array.isArray(payload.retryBackoffMs) && payload.retryBackoffMs.length
                  ? payload.retryBackoffMs.map((value) => Math.max(1000, Number(value || 0)))
                  : [15000, 30000, 60000, 90000];
                const results = new Array(chapters.length);
                let cursor = 0;
                let nextRequestAt = 0;
                let rateLimitUntil = 0;
                const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
                const randomWait = (maxMs) => maxMs > 0 ? Math.floor(Math.random() * (maxMs + 1)) : 0;

                async function waitForRequestSlot() {
                  const now = Date.now();
                  const scheduledAt = Math.max(now, nextRequestAt, rateLimitUntil) + randomWait(jitterMs);
                  nextRequestAt = scheduledAt + baseDelayMs;
                  const waitMs = scheduledAt - now;
                  if (waitMs > 0) await sleep(waitMs);
                  const rateWaitMs = rateLimitUntil - Date.now();
                  if (rateWaitMs > 0) await sleep(rateWaitMs);
                }

                async function fetchWithTimeout(url, options) {
                  const controller = new AbortController();
                  const timeout = setTimeout(() => controller.abort(), requestTimeoutMs);
                  try {
                    return await fetch(url, { ...options, signal: controller.signal });
                  } finally {
                    clearTimeout(timeout);
                  }
                }

                async function fetchOne(chapter) {
                  let lastError = null;
                  for (let attempt = 0; attempt < 5; attempt++) {
                    const url = new URL(apiBase + '/chapters/' + encodeURIComponent(chapter.id) + '/content');
                    url.searchParams.set('session', session);
                    url.searchParams.set('show_images', payload.showImages ? '1' : '0');
                    const headers = { 'Content-Type': 'application/json' };
                    if (token) headers.Authorization = 'Bearer ' + token;
                    try {
                      await waitForRequestSlot();
                      const resp = await fetchWithTimeout(url.toString(), { method: 'GET', credentials: 'include', headers });
                      const text = await resp.text();
                      let data = {};
                      try { data = text ? JSON.parse(text) : {}; } catch (_) { data = { content: text }; }
                      if (resp.status === 429 && attempt < 4) {
                        const retryAfter = Number(resp.headers.get('Retry-After') || 0);
                        const waitMs = retryAfter > 0 ? retryAfter * 1000 : (retryBackoffMs[attempt] || retryBackoffMs[retryBackoffMs.length - 1]);
                        rateLimitUntil = Math.max(rateLimitUntil, Date.now() + waitMs + randomWait(jitterMs));
                        await sleep(Math.max(0, rateLimitUntil - Date.now()));
                        continue;
                      }
                      if (!resp.ok) {
                        const message = (data && (data.message || data.error)) || text.slice(0, 160) || ('HTTP ' + resp.status);
                        return { ...chapter, apiError: { status: resp.status, message } };
                      }
                      let body = data && typeof data === 'object' && 'data' in data && data.data ? data.data : data;
                      if (body && body.encrypted) body = await mod.decryptChapterContent(body);
                      return { ...chapter, apiResult: body };
                    } catch (error) {
                      lastError = String((error && error.message) || error);
                      if (attempt < 4) {
                        const waitMs = [5000, 10000, 20000, 40000][attempt] + randomWait(jitterMs);
                        await sleep(waitMs);
                      }
                    }
                  }
                  return { ...chapter, apiError: { status: 0, message: lastError || 'unknown fetch error' } };
                }

                async function worker() {
                  while (cursor < chapters.length) {
                    const index = cursor++;
                    results[index] = await fetchOne(chapters[index]);
                  }
                }

                await Promise.all(Array.from({ length: Math.min(concurrency, chapters.length) }, worker));
                done({ ok: true, chapters: results });
              } catch (error) {
                done({ ok: false, error: String((error && error.message) || error) });
              }
            })();
        """

        def describe_failures(failed_items: List[Dict[str, object]]) -> str:
            status_counts = {}
            messages = []
            for item in failed_items:
                error = item.get('apiError') or {}
                status = error.get('status', 'unknown')
                status_counts[status] = status_counts.get(status, 0) + 1
                message = str(error.get('message') or '').strip()
                if message and message not in messages:
                    messages.append(message)
            summary = ', '.join(f'{key}: {value}' for key, value in status_counts.items())
            detail = messages[0] if messages else '接口返回失败'
            return f'{summary}：{detail}'

        try:
            try:
                driver.set_script_timeout(300)
            except Exception:
                pass
            batch_size = max(4, concurrency * 3)
            total = len(chapters)
            raw_chapters = []
            progress(
                f"使用浏览器 API 分批抓正文，并发 {concurrency}，每批 {batch_size} 章，"
                f"请求间隔 {base_delay_ms / 1000:.2f}s + 随机抖动；每批都会更新进度。"
            )
            for start in range(0, total, batch_size):
                batch = chapters[start:start + batch_size]
                end = start + len(batch)
                payload = dict(base_payload)
                payload['chapters'] = batch
                progress(f'快速正文 {start + 1}-{end}/{total}: 正在请求...')
                result = driver.execute_async_script(browser_api_script, payload)
                if not result or not result.get('ok'):
                    progress(f"浏览器 API 第 {start + 1}-{end} 章失败，回退页面抓取: {(result or {}).get('error', 'unknown')}")
                    return []
                failed = [item for item in (result.get('chapters') or []) if isinstance(item, dict) and item.get('apiError')]
                if failed:
                    raise RuntimeError(
                        f'浏览器 API 快速抓取失败 {len(failed)}/{len(batch)} 章'
                        f'（全书 {start + 1}-{end}/{total}，{describe_failures(failed)}）。'
                        '请降低并发/稍后重试；已停止，避免切回慢速浏览器逐章等待。'
                    )
                raw_chapters.extend(result.get('chapters') or [])
                progress(f'快速正文进度: {min(end, total)}/{total}')
        except RuntimeError:
            raise
        except Exception as exc:
            progress(f'浏览器 API 快速抓取不可用，回退页面抓取: {exc}')
            return []
        results = []
        for item in raw_chapters:
            normalized = self._normalize_browser_api_chapter(context, item)
            if normalized:
                results.append(normalized)
        results.sort(key=lambda item: item['order'])
        if len(results) != len(chapters):
            progress(f'浏览器 API 快速抓取不完整 {len(results)}/{len(chapters)}，回退页面抓取。')
            return []
        progress(f'浏览器 API 快速抓取完成: {len(results)} 章')
        return results

    def _fetch_all_chapters(self, context: SiteContext, chapters: List[Dict[str, str]], workers: int, delay: float, progress: Callable[[str], None]) -> List[Dict[str, str]]:
        fast_results = self._fetch_all_chapters_via_browser_api(context, chapters, workers, delay, progress)
        if fast_results:
            return fast_results
        fallback_workers = max(1, min(6, int(workers or 1)))
        if fallback_workers != workers:
            progress(f'Selenium 兜底抓取限制为 {fallback_workers} 个浏览器，避免系统过载。')
        return self._fetch_all_chapters_with_selenium(context, chapters, fallback_workers, delay, progress)

    def _fetch_all_chapters_with_selenium(self, context: SiteContext, chapters: List[Dict[str, str]], workers: int, delay: float, progress: Callable[[str], None]) -> List[Dict[str, str]]:
        cookies = load_novalpie_cookies()
        auth_token = load_novalpie_auth_token()
        local_storage = load_novalpie_local_storage()
        results = []
        total = len(chapters)
        thread_local = threading.local()
        drivers = []
        drivers_lock = threading.Lock()

        def get_driver():
            driver = getattr(thread_local, 'driver', None)
            if driver is None:
                driver = create_novalpie_driver(headless=True, base_url=context.base_url, cookies=cookies, auth_token=auth_token, local_storage=local_storage)
                thread_local.driver = driver
                with drivers_lock:
                    drivers.append(driver)
            return driver

        def fetch_one(chapter: Dict[str, str]) -> Optional[Dict[str, str]]:
            driver = get_driver()
            try:
                driver.get(chapter['url'])
                WebDriverWait(driver, 20).until(EC.presence_of_element_located((By.CSS_SELECTOR, 'div.chapter-item')))
                if delay > 0:
                    time.sleep(delay)
                soup = BeautifulSoup(driver.page_source, 'lxml')
                chapter_div = soup.select_one(f"div.chapter-item[data-chapter-id='{chapter['id']}']") or soup.select_one('div.chapter-item')
                if chapter_div is None:
                    return None
                for selector in ['div.chapter-comments', 'div.chapter-navigation-toolbar', 'div.chapter-separator']:
                    for node in chapter_div.select(selector):
                        node.decompose()
                for heading in chapter_div.find_all(['h1', 'h2', 'h3']):
                    heading.decompose()
                for br in chapter_div.find_all('br'):
                    br.replace_with('\n')
                images = []
                for image_index, node in enumerate(chapter_div.select('img.chapter-image, img'), start=1):
                    image_url = ''
                    for attr in ['src', 'data-src', 'data-original']:
                        value = (node.get(attr) or '').strip()
                        if value:
                            image_url = value
                            break
                    if not image_url or image_url.startswith('blob:') or image_url.startswith('data:'):
                        continue
                    if image_url.startswith('//'):
                        image_url = 'https:' + image_url
                    elif image_url.startswith('/'):
                        image_url = context.base_url + image_url
                    placeholder = f"[IMAGE_{chapter['id']}_{image_index}]"
                    images.append({'url': image_url, 'placeholder': placeholder})
                    node.replace_with(f'\n{placeholder}\n')
                title = self._format_chapter_title(
                    int(chapter.get('chapter_number') or 0),
                    chapter.get('raw_title') or chapter_div.get('data-chapter-title') or chapter['title'],
                )
                content = normalize_novalpie_text(chapter_div.get_text())
                return {
                    'id': chapter['id'],
                    'title': title,
                    'raw_title': chapter.get('raw_title') or chapter_div.get('data-chapter-title') or '',
                    'chapter_number': chapter.get('chapter_number') or 0,
                    'content': content,
                    'images': images,
                    'order': chapter['order'],
                    'url': chapter['url'],
                }
            except Exception:
                return None

        try:
            with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
                future_map = {executor.submit(fetch_one, chapter): chapter for chapter in chapters}
                done = 0
                for future in as_completed(future_map):
                    chapter = future_map[future]
                    done += 1
                    item = future.result()
                    if item:
                        results.append(item)
                        progress(f"抓正文 {done}/{total}: {chapter['title']}")
                    else:
                        progress(f"抓正文失败 {done}/{total}: {chapter['title']}")
        finally:
            for driver in drivers:
                try:
                    driver.quit()
                except Exception:
                    pass
        results.sort(key=lambda item: item['order'])
        return results

    def _save_txt(self, book_title: str, chapters: List[Dict[str, str]], output_path: Path) -> None:
        with output_path.open('w', encoding='utf-8') as handle:
            handle.write(f'{book_title}\n\n')
            for chapter in chapters:
                handle.write(f"{chapter['title']}\n")
                handle.write('=' * 50 + '\n')
                plain = re.sub(r'\[IMAGE_[^\]]+\]', '', chapter['content'])
                handle.write(f'{plain}\n\n')

    def _save_epub(self, book_title: str, chapters: List[Dict[str, str]], output_path: Path, cover_path: Optional[Path], progress: Optional[Callable[[str], None]] = None) -> Dict[str, int]:
        book = epub.EpubBook()
        book.set_identifier(self._safe_filename(book_title))
        book.set_title(book_title)
        book.set_language('zh')
        book.add_author('novalpie')
        cover_added = False
        if cover_path and cover_path.exists():
            try:
                book.set_cover(cover_path.name, cover_path.read_bytes())
                cover_added = True
                if progress:
                    progress('EPUB 封面写入: 已写入')
            except Exception as exc:
                if progress:
                    progress(f'EPUB 封面写入失败: {exc}')
        unique_images = []
        seen_image_urls = set()
        for chapter in chapters:
            for image in chapter.get('images', []):
                image_url = image.get('url', '')
                if not image_url or image_url in seen_image_urls:
                    continue
                seen_image_urls.add(image_url)
                unique_images.append((image_url, chapter.get('url', '')))
        epub_chapters = []
        spine = ['cover', 'nav'] if cover_added else ['nav']
        image_items: Dict[str, str] = {}
        expected_images = sum(len(chapter.get('images') or []) for chapter in chapters)
        linked_images = 0
        failed_image_urls = set()
        failed_image_refs = []
        if unique_images:
            if progress:
                progress(f'EPUB 图片下载: {len(unique_images)} 个独立图片，失败会自动重试')
            download_workers = min(IMAGE_DOWNLOAD_WORKERS, len(unique_images))
            with ThreadPoolExecutor(max_workers=download_workers) as executor:
                future_map = {
                    executor.submit(self._download_image_content, image_url, referer): (index, image_url, referer)
                    for index, (image_url, referer) in enumerate(unique_images, start=1)
                }
                done_images = 0
                for future in as_completed(future_map):
                    index, image_url, referer = future_map[future]
                    done_images += 1
                    try:
                        downloaded = future.result()
                    except Exception:
                        downloaded = None
                    if downloaded:
                        content, media_type, extension = downloaded
                        image_name = f'img_{index:04d}.{extension}'
                        image_item = epub.EpubItem(
                            uid=image_name,
                            file_name=f'images/{image_name}',
                            media_type=media_type,
                            content=content,
                        )
                        book.add_item(image_item)
                        image_items[image_url] = image_item.file_name
                    else:
                        failed_image_refs.append((index, image_url, referer))
                    if progress:
                        progress(f'EPUB 图片进度: {done_images}/{len(unique_images)}')
            if failed_image_refs:
                if progress:
                    progress(f'EPUB 图片补拉: {len(failed_image_refs)} 个失败图片，改用单线程慢速重试')
                recovered = 0
                for done_recovery, (index, image_url, referer) in enumerate(failed_image_refs, start=1):
                    downloaded = self._download_image_content(
                        image_url,
                        referer,
                        max_attempts=IMAGE_DOWNLOAD_RECOVERY_ATTEMPTS,
                    )
                    if downloaded:
                        content, media_type, extension = downloaded
                        image_name = f'img_{index:04d}.{extension}'
                        image_item = epub.EpubItem(
                            uid=image_name,
                            file_name=f'images/{image_name}',
                            media_type=media_type,
                            content=content,
                        )
                        book.add_item(image_item)
                        image_items[image_url] = image_item.file_name
                        recovered += 1
                    else:
                        failed_image_urls.add(image_url)
                    if progress:
                        progress(f'EPUB 图片补拉进度: {done_recovery}/{len(failed_image_refs)}')
                if recovered and progress:
                    progress(f'EPUB 图片补拉成功: {recovered}/{len(failed_image_refs)} 个')
        for chapter_index, chapter in enumerate(chapters, start=1):
            item = epub.EpubHtml(title=chapter['title'], file_name=f'chapter_{chapter_index:04d}.xhtml', lang='zh')
            image_map = {}
            for image_index, image in enumerate(chapter.get('images', []), start=1):
                image_url = image.get('url', '')
                placeholder = image.get('placeholder', '')
                if not image_url or not placeholder:
                    continue
                if image_url in image_items:
                    image_map[placeholder] = image_items[image_url]
                    linked_images += 1
            content_html = f"<h1>{escape(chapter['title'])}</h1>"
            for line in chapter['content'].split('\n'):
                text = line.strip()
                if not text:
                    continue
                if text in image_map:
                    content_html += f'<p><img src="{escape(image_map[text])}" alt="{escape(chapter["title"])} image"/></p>'
                else:
                    content_html += f'<p>{escape(text)}</p>'
            item.content = content_html
            book.add_item(item)
            epub_chapters.append(item)
            spine.append(item)
        book.toc = epub_chapters
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav())
        book.spine = spine
        epub.write_epub(str(output_path), book, {})
        failed_images = expected_images - linked_images
        if failed_images and progress:
            progress(f'EPUB 图片下载失败: {failed_images}/{expected_images} 处，已在 JSON 中保留原图链接。')
            for url in list(failed_image_urls)[:5]:
                progress(f'图片失败: {url}')
        return {'expected': expected_images, 'linked': linked_images, 'assets': len(image_items), 'failed': failed_images}

    def _download_image_content(self, url: str, referer: str, max_attempts: int = IMAGE_DOWNLOAD_MAX_ATTEMPTS) -> Optional[tuple[bytes, str, str]]:
        attempts = max(1, int(max_attempts or 1))
        for attempt in range(attempts):
            response = None
            try:
                token = load_novalpie_auth_token().strip()
                headers = {'User-Agent': USER_AGENT, 'Referer': referer}
                if token:
                    headers['Authorization'] = f'Bearer {token}'
                response = requests.get(url, headers=headers, cookies=load_novalpie_cookies(), timeout=45)
                if response.ok and response.content:
                    media_type, extension = self._detect_image_type(response.content, response.headers.get('content-type', ''), url)
                    return response.content, media_type, extension
                status_code = getattr(response, 'status_code', 0) or 0
                if status_code in NON_RETRYABLE_IMAGE_STATUS_CODES:
                    return None
            except Exception:
                response = None
            if attempt < attempts - 1:
                time.sleep(self._image_retry_delay(attempt, response))
        return None

    def _image_retry_delay(self, attempt: int, response=None) -> float:
        retry_after = ''
        try:
            retry_after = response.headers.get('Retry-After', '') if response is not None else ''
        except Exception:
            retry_after = ''
        try:
            if retry_after:
                return min(30.0, max(0.5, float(retry_after)))
        except Exception:
            pass
        return IMAGE_DOWNLOAD_RETRY_DELAYS[min(attempt, len(IMAGE_DOWNLOAD_RETRY_DELAYS) - 1)]

    def _detect_image_type(self, content: bytes, content_type: str = '', url: str = '') -> tuple[str, str]:
        head = content[:16]
        if head.startswith(b'\xff\xd8\xff'):
            return 'image/jpeg', 'jpg'
        if head.startswith(b'\x89PNG\r\n\x1a\n'):
            return 'image/png', 'png'
        if head.startswith(b'GIF87a') or head.startswith(b'GIF89a'):
            return 'image/gif', 'gif'
        if head.startswith(b'RIFF') and content[8:12] == b'WEBP':
            return 'image/webp', 'webp'
        content_type = (content_type or '').split(';', 1)[0].strip().lower()
        content_type_map = {
            'image/jpeg': ('image/jpeg', 'jpg'),
            'image/jpg': ('image/jpeg', 'jpg'),
            'image/png': ('image/png', 'png'),
            'image/gif': ('image/gif', 'gif'),
            'image/webp': ('image/webp', 'webp'),
        }
        if content_type in content_type_map:
            return content_type_map[content_type]
        suffix = Path(urlparse(url).path).suffix.lower().lstrip('.')
        suffix_map = {
            'jpg': ('image/jpeg', 'jpg'),
            'jpeg': ('image/jpeg', 'jpg'),
            'png': ('image/png', 'png'),
            'gif': ('image/gif', 'gif'),
            'webp': ('image/webp', 'webp'),
        }
        return suffix_map.get(suffix, ('image/jpeg', 'jpg'))

    def _download_binary(self, url: str, output_path: Path, referer: str) -> bool:
        try:
            response = requests.get(url, headers={'User-Agent': USER_AGENT, 'Referer': referer}, cookies=load_novalpie_cookies(), timeout=30)
            if response.ok and response.content:
                output_path.write_bytes(response.content)
                return True
        except Exception:
            return False
        return False

    def _safe_filename(self, value: str) -> str:
        return (re.sub(r'[\\/:*?"<>|]+', '_', value).strip() or 'novalpie_novel')[:120]

class ScraperApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title('小说爬虫 GUI')
        self.root.geometry('1020x780')
        self.log_queue = queue.Queue()
        self.worker = None
        self.url_var = tk.StringVar(value='https://novalpie.cc/book/6/')
        self.output_dir_var = tk.StringVar(value=str(DEFAULT_OUTPUT_DIR))
        self.expected_chapters_var = tk.IntVar(value=0)
        self.status_var = tk.StringVar(value='本地 Token 待网站校验' if load_valid_auth_token() else '等待开始')
        self.token_var = tk.StringVar(value=self._short_token(load_novalpie_auth_token()))
        self.auth_hint_var = tk.StringVar(value=self._auth_hint_text())
        self.workers_var = tk.IntVar(value=4)
        self.delay_var = tk.DoubleVar(value=0.15)
        self.export_txt_var = tk.BooleanVar(value=True)
        self.export_epub_var = tk.BooleanVar(value=True)
        self.export_json_var = tk.BooleanVar(value=True)
        self.session = NovalpieSession(self._enqueue_log)
        self.scraper = NovalpieScraper(self.session, self._enqueue_log)
        self._build_ui()
        self.root.protocol('WM_DELETE_WINDOW', self._on_close)
        self.root.after(200, self._flush_logs)

    def _build_ui(self):
        frame = ttk.Frame(self.root, padding=16)
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text='书页链接').pack(anchor=tk.W)
        ttk.Entry(frame, textvariable=self.url_var).pack(fill=tk.X, pady=(6, 10))
        row = ttk.Frame(frame)
        row.pack(fill=tk.X, pady=(0, 10))
        ttk.Label(row, text='预期章节数').pack(side=tk.LEFT)
        ttk.Spinbox(row, from_=0, to=5000, textvariable=self.expected_chapters_var, width=8).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(row, text='0 表示自动读取页面章节数；不完整就停止，不再抓正文。', foreground='#666').pack(side=tk.LEFT, padx=(12, 0))
        ttk.Label(frame, text='导出目录').pack(anchor=tk.W)
        out_row = ttk.Frame(frame)
        out_row.pack(fill=tk.X, pady=(6, 10))
        ttk.Entry(out_row, textvariable=self.output_dir_var).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(out_row, text='选择目录', command=self._choose_output_dir).pack(side=tk.LEFT, padx=(8, 0))
        auth_row = ttk.LabelFrame(frame, text='普通认证')
        auth_row.pack(fill=tk.X, pady=(0, 10))
        ttk.Button(auth_row, text='打开普通登录页', command=self._open_normal_login_browser).pack(side=tk.LEFT, padx=(8, 0), pady=8)
        ttk.Button(auth_row, text='扫描普通浏览器 Token', command=self._scan_browser_token).pack(side=tk.LEFT, padx=(8, 0), pady=8)
        ttk.Label(auth_row, textvariable=self.auth_hint_var, foreground='#0b6b3a').pack(side=tk.LEFT, padx=(12, 0), pady=8)
        option_row = ttk.Frame(frame)
        option_row.pack(fill=tk.X, pady=(0, 10))
        ttk.Checkbutton(option_row, text='TXT', variable=self.export_txt_var).pack(side=tk.LEFT)
        ttk.Checkbutton(option_row, text='EPUB', variable=self.export_epub_var).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Checkbutton(option_row, text='JSON', variable=self.export_json_var).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(option_row, text='并发线程(建议4)').pack(side=tk.LEFT, padx=(20, 4))
        ttk.Spinbox(option_row, from_=1, to=6, textvariable=self.workers_var, width=5).pack(side=tk.LEFT)
        ttk.Label(option_row, text='请求间隔(秒)').pack(side=tk.LEFT, padx=(16, 4))
        ttk.Spinbox(option_row, from_=0.0, to=2.0, increment=0.05, textvariable=self.delay_var, width=6).pack(side=tk.LEFT)
        ttk.Label(frame, text='说明: 目录必须完整才会开始正文抓取。封面取详情页真实地址，正文图片尽量写入 EPUB。', foreground='#555').pack(anchor=tk.W, pady=(0, 12))
        button_row = ttk.Frame(frame)
        button_row.pack(fill=tk.X, pady=(0, 12))
        self.start_button = ttk.Button(button_row, text='开始爬取', command=self._start_scrape)
        self.start_button.pack(side=tk.LEFT)
        ttk.Button(button_row, text='打开导出目录', command=self._open_output_dir).pack(side=tk.LEFT)
        ttk.Button(button_row, text='关闭浏览器', command=self._close_browser).pack(side=tk.LEFT, padx=8)
        ttk.Label(frame, textvariable=self.status_var).pack(anchor=tk.W, pady=(0, 8))
        self.log_box = scrolledtext.ScrolledText(frame, wrap=tk.WORD, height=32)
        self.log_box.pack(fill=tk.BOTH, expand=True)
        self.log_box.configure(state=tk.DISABLED)

    def _choose_output_dir(self):
        selected = filedialog.askdirectory(initialdir=self.output_dir_var.get() or str(DEFAULT_OUTPUT_DIR))
        if selected:
            self.output_dir_var.set(selected)

    def _open_output_dir(self):
        path = Path(self.output_dir_var.get().strip() or str(DEFAULT_OUTPUT_DIR))
        path.mkdir(parents=True, exist_ok=True)
        import os
        os.startfile(str(path))

    def _open_browser(self):
        try:
            self.session.open_browser(self.url_var.get().strip())
            self.status_var.set('浏览器已打开')
            self._refresh_token_display()
        except Exception as exc:
            messagebox.showerror('打开失败', str(exc))

    def _open_normal_login_browser(self):
        try:
            context = self.session.parse_context(self.url_var.get().strip())
            webbrowser.open(f'{context.base_url}/login')
            self.status_var.set('已打开普通浏览器登录页')
            if load_accepted_auth_token(base_url=context.base_url):
                self.auth_hint_var.set('普通登录页已打开；当前 Token 已通过网站校验。')
                self._enqueue_log('已打开普通浏览器登录页。当前 Token 已通过网站校验。')
            else:
                self.auth_hint_var.set('请在普通浏览器完成验证；登录成功后点“扫描普通浏览器 Token”。')
                self._enqueue_log('已打开普通浏览器登录页。不要在自动化窗口登录；登录成功后点“扫描普通浏览器 Token”。')
        except Exception as exc:
            messagebox.showerror('打开失败', str(exc))

    def _scan_browser_token(self):
        try:
            context = self.session.parse_context(self.url_var.get().strip())
            token = resolve_auth_token_for_gui(base_url=context.base_url)
            self._refresh_token_display(token)
            self.status_var.set('Token 已通过网站校验')
            self.auth_hint_var.set('Token 已通过网站校验：现在直接点“开始爬取”。')
            self._enqueue_log('Token 已通过网站校验并保存。现在可以直接点“开始爬取”。')
        except Exception as exc:
            messagebox.showwarning('扫描失败', str(exc))

    def _refresh_token_display(self, token=None):
        current = token if token is not None else load_novalpie_auth_token()
        self.token_var.set(self._short_token(current))
        if hasattr(self, 'auth_hint_var'):
            self.auth_hint_var.set(self._auth_hint_text(current))

    def _auth_hint_text(self, token: Optional[str] = None) -> str:
        current = (token if token is not None else load_valid_auth_token()) or ''
        if current and not is_auth_token_expired(current):
            return '本地有 Token；点“扫描普通浏览器 Token”后，网站校验通过才算可用。'
        return '先打开普通登录页登录，再扫描普通浏览器 Token。'

    def _short_token(self, token: str) -> str:
        token = (token or '').strip()
        if not token:
            return '未找到'
        suffix = ' (已过期)' if is_auth_token_expired(token, skew_seconds=0) else ''
        if len(token) <= 20:
            return token + suffix
        return f'{token[:16]}...{token[-8:]}' + suffix

    def _set_busy(self, busy: bool):
        state = tk.DISABLED if busy else tk.NORMAL
        self.start_button.configure(state=state)

    def _start_scrape(self):
        if self.worker and self.worker.is_alive():
            messagebox.showinfo('运行中', '当前已有任务在执行。')
            return
        if not (self.export_txt_var.get() or self.export_epub_var.get() or self.export_json_var.get()):
            messagebox.showerror('错误', '至少选择一种导出格式。')
            return
        self._set_busy(True)
        self.status_var.set('正在爬取')
        self._enqueue_log('开始爬取：将自动准备书页会话。')
        self.worker = threading.Thread(target=self._run_scrape, daemon=True)
        self.worker.start()

    def _run_scrape(self):
        try:
            paths = self.scraper.scrape(
                detail_url=self.url_var.get().strip(),
                output_dir=Path(self.output_dir_var.get().strip() or str(DEFAULT_OUTPUT_DIR)),
                export_txt=self.export_txt_var.get(),
                export_epub=self.export_epub_var.get(),
                export_json=self.export_json_var.get(),
                workers=max(1, int(self.workers_var.get())),
                delay=max(0.0, float(self.delay_var.get())),
                expected_chapters=max(0, int(self.expected_chapters_var.get())),
                progress=self._enqueue_log,
            )
            self._enqueue_log('导出完成:')
            for path in paths:
                self._enqueue_log(str(path))
            self.root.after(0, lambda: self.status_var.set('已完成'))
            self.root.after(0, lambda: self._refresh_token_display())
            self.root.after(0, lambda: messagebox.showinfo('完成', '导出完成，请看日志中的文件路径。'))
        except Exception as exc:
            self._enqueue_log(f'任务失败: {exc}')
            self.root.after(0, lambda: self.status_var.set('失败'))
            self.root.after(0, lambda: messagebox.showerror('任务失败', str(exc)))
        finally:
            self.root.after(0, lambda: self._set_busy(False))

    def _close_browser(self):
        self.session.close()
        self.status_var.set('浏览器已关闭')
        self._enqueue_log('浏览器已关闭')

    def _enqueue_log(self, message: str):
        self.log_queue.put(f"[{time.strftime('%H:%M:%S')}] {message}")

    def _flush_logs(self):
        while True:
            try:
                item = self.log_queue.get_nowait()
            except queue.Empty:
                break
            self.log_box.configure(state=tk.NORMAL)
            self.log_box.insert(tk.END, item + '\n')
            self.log_box.see(tk.END)
            self.log_box.configure(state=tk.DISABLED)
        self.root.after(200, self._flush_logs)

    def _on_close(self):
        self.session.close()
        self.root.destroy()

def main():
    root = tk.Tk()
    style = ttk.Style(root)
    if 'vista' in style.theme_names():
        style.theme_use('vista')
    ScraperApp(root)
    root.mainloop()

if __name__ == '__main__':
    main()
